"""Host test for app/app.py with fake badge modules and a fake two-card SPI bus.

The fake bus copies what was seen on the real board (2026-11-30):
- the first read after switching cards returns wrong data (old card still on MISO);
- a command to the other card while one is still busy after a write hangs it;
- both CS lines low at once (outside the CMD0 wake) is an error;
- the driver bound-checks block numbers against the last card it set up;
- a card that has been in SPI mode can't go to SD mode until its power goes (taken out, or
  the port's power cut).
Run: python3 tests/test_app.py
"""
import asyncio
import os
import sys
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "app", "app.py")


class Bus:
    def __init__(self):
        self.reset()

    def reset(self):
        self.slots = {1: None, 2: None}  # slot -> HWCard
        self.hs1_mode, self.hs1_val, self.cs2 = "in", 1, 1
        self.last_card = None
        self.switch_dirty = False
        self.errors = []
        self.spi_owner = None
        self.mmc_slots = set()
        self.mmc_host = False  # one SD/MMC host for both slots: any deinit stops it
        sys.modules.pop("_sdmmc", None)
        self.drop_ls5 = 0
        self.cuts = 0

    def cs_low(self):
        # which cards are selected while the driver drives HS1 low for a command
        out = []
        if self.hs1_mode == "out":
            out.append(1)
        if self.cs2 == 0:
            out.append(2)
        return [n for n in out if self.slots[n]]


BUS = Bus()


class HWCard:
    def __init__(self, blocks, fresh=True):
        self.blocks = blocks
        self.data = {}
        self.mode = None  # None (fresh), "SD" or "SPI"
        self.busy = False
        self.hung = False
        self.no_sd = False  # never starts in SD mode


class Pin:
    IN, OUT, PULL_UP = "in", "out", "pu"

    def __init__(self, gpio):
        self.gpio = gpio
        self.mode, self.val = "in", 1

    def init(self, mode=None, pull=None, value=None):
        self.mode = mode
        if value is not None:
            self.val = value
        if self.gpio == 39:
            BUS.hs1_mode = mode
            if value is not None:
                BUS.hs1_val = value

    def value(self, v=None):
        if v is None:
            return self.val
        self.val = v
        if self.gpio == 39:
            BUS.hs1_val = v


class EPin:
    IN, OUT = "in", "out"

    def __init__(self, name):
        self.name, self.mode, self.val = name, "in", 1

    def init(self, mode, value=None):
        self.mode = mode
        if value is not None:
            self.value(value)

    def value(self, v=None):
        if v is None:
            if self.name.endswith("LS_A"):
                return 0 if BUS.slots[1] else 1
            if self.name.endswith("LS_D"):
                return 0 if BUS.slots[2] else 1
            if self.name.endswith("LS_E"):
                return BUS.cs2
            return self.val
        self.val = v
        if self.name.endswith("LS_E"):
            if BUS.drop_ls5:  # an I2C write that silently didn't happen
                BUS.drop_ls5 -= 1
                return
            BUS.cs2 = v


class DetectPin:  # a port's detect line: driven high, it cuts the port's power
    IN, OUT, IRQ_RISING, IRQ_FALLING = "in", "out", 1, 2

    def __init__(self):
        self.irqs = {1: "removed", 2: "inserted"}

    def irq(self, handler=None, trigger=3):
        for t in (1, 2):
            if trigger & t:
                self.irqs[t] = handler

    def init(self, mode, value=None):
        if mode == "out":
            assert value == 1 and BUS.spi_owner is None
            if any(self.irqs.values()):
                BUS.errors.append("the hexpansion manager saw the power cut")
            BUS.cuts += 1
            for card in BUS.slots.values():
                if card:
                    card.mode, card.hung = None, False

    def value(self):
        return 0


class SDCard:
    def __init__(self, slot, width=1, sck=None, mosi=None, miso=None, cs=None, cmd=None, data=None, freq=None):
        self.slot = slot
        if slot == 3:
            if BUS.spi_owner:
                raise OSError(-259, "ESP_ERR_INVALID_STATE")
            BUS.spi_owner = self
            cs.init(Pin.OUT, value=1)  # the IDF driver claims its CS pin
        else:
            BUS.mmc_host = True
            BUS.mmc_slots.add(slot)
        self.card = None  # in SD mode: the one card; in SPI: the last card set up
        self.ok = True

    def _target(self, init=False):
        if self.slot != 3:
            if not BUS.mmc_host:
                BUS.errors.append("SD/MMC host was stopped")
                raise OSError(116)
            cards = [c for c in BUS.slots.values() if c]
            assert len(cards) == 1, "SD mode with two cards"
            return cards[0]
        sel = BUS.cs_low()
        if len(sel) != 1:
            BUS.errors.append("selected %s" % sel)
            raise OSError(5)
        n = sel[0]
        card = BUS.slots[n]
        other = BUS.slots[3 - n]
        if other and other.busy:
            other.hung = True
            BUS.errors.append("card %d still busy when card %d used" % (3 - n, n))
            raise OSError(5)
        if card.hung:
            raise OSError(116)
        if BUS.last_card is not n:
            BUS.switch_dirty = True
        BUS.last_card = n
        return card

    def info(self):
        card = self._target()
        if self.slot == 3:
            if card.mode == "SD" and False:
                pass
            card.mode = "SPI"
        else:
            if card.mode == "SPI" or card.no_sd:
                raise OSError(116, "card stuck in SPI mode")
            card.mode = "SD"
        self.card = card
        BUS.switch_dirty = False
        return (card.blocks * 512, 512)

    def readblocks(self, b, buf):
        if self.card is None:  # the real driver sets the card up on first use
            self.info()
        card = self._target()
        if b + len(buf) // 512 > self.card.blocks:
            raise OSError(22, "out of range for the last card set up")
        card.busy = False
        wrong = BUS.switch_dirty
        BUS.switch_dirty = False
        for i in range(len(buf) // 512):
            blk = card.data.get(b + i, bytes(512))
            if wrong:
                blk = b"\xee" * 512
            buf[i * 512:(i + 1) * 512] = blk

    def writeblocks(self, b, buf):
        card = self._target()
        if BUS.switch_dirty:
            BUS.errors.append("write straight after a switch")
        for i in range(len(buf) // 512):
            card.data[b + i] = bytes(buf[i * 512:(i + 1) * 512])
        card.busy = True

    def deinit(self):
        if self.slot == 3:
            BUS.spi_owner = None
        else:
            BUS.mmc_slots.discard(self.slot)
            BUS.mmc_host = False


def install_fakes():
    m = types.ModuleType("machine")
    m.Pin, m.SDCard = Pin, SDCard
    sys.modules["machine"] = m

    st = types.ModuleType("settings")
    st.store = {}
    st.get = lambda k, d=None: st.store.get(k, d)
    st.set = lambda k, v: st.store.__setitem__(k, v)
    st.save = lambda: None
    sys.modules["settings"] = st

    v = types.ModuleType("vfs")
    v.mounts = {}

    def mount(dev, path):
        assert path not in v.mounts
        b = bytearray(512)
        dev.readblocks(0, b)
        assert bytes(b) != b"\xee" * 512, "mount read wrong data"
        v.mounts[path] = dev

    def umount(path):
        dev = v.mounts.pop(path)
        if hasattr(dev, "ioctl"):
            dev.ioctl(3, 0)

    class VfsFat:
        @staticmethod
        def mkfs(dev):
            dev.writeblocks(0, bytearray(b"\x55" * 512))
    v.mount, v.umount, v.VfsFat = mount, umount, VfsFat
    sys.modules["vfs"] = v

    real_listdir = os.listdir
    fos = types.ModuleType("os")
    fos.listdir = lambda p="/": [k[1:] for k in v.mounts] if p == "/" else real_listdir(p)
    fos.statvfs = lambda p: (32768, 32768, 485000, 467000)
    sys.modules["os_fake"] = fos

    a = types.ModuleType("app")

    class App:
        def __init__(self):
            pass

        def minimise(self):
            pass
    a.App = App
    sys.modules["app"] = a

    def mod(name, **kw):
        x = types.ModuleType(name)
        x.__dict__.update(kw)
        sys.modules[name] = x

    class Cfg:
        def __init__(self, port):
            self.port = port
            self.pin = [Pin(g) for g in (39, 40, 41, 42)]
            self.ls_pin = [EPin("%d_LS_%s" % (port, c)) for c in "ABCDE"]

    class Ev:
        def __init__(self, *a):
            self.a = a
    events = []
    mod("system")
    mod("system.hexpansion")
    mod("system.hexpansion.config", HexpansionConfig=Cfg)
    mod("system.hexpansion.app", Hexpansion_inserted="inserted", Hexpansion_removed="removed",
        HexpansionManagerApp=types.SimpleNamespace(hexpansion_pins=[DetectPin() for _ in range(6)]))
    sys.modules["system"].hexpansion = sys.modules["system.hexpansion"]
    sys.modules["system.hexpansion"].app = sys.modules["system.hexpansion.app"]
    time.sleep_ms = lambda ms: None
    mod("system.eventbus", eventbus=types.SimpleNamespace(emit=events.append))
    mod("system.hexpansion.events", HexpansionAppLauncherAddEvent=Ev)
    mod("system.launcher")
    mod("system.launcher.app", AppDirAddedNotificationEvent=Ev, AppDirRemovedNotificationEvent=Ev)
    mod("system.scheduler", scheduler=types.SimpleNamespace(apps=[]))
    mod("system.scheduler.events", RequestForegroundPushEvent=Ev)

    class Menu:
        def __init__(self, app, items, select_handler=None, back_handler=None):
            self.menu_items, self.back_handler, self.position = items, back_handler, 0

        def draw(self, ctx):
            pass
    mod("app_components", Menu=Menu, Notification=lambda m: m, clear_background=lambda c: None)

    async def sleep_ms(ms):
        await asyncio.sleep(0)
    mod("async_helpers", sleep_ms=sleep_ms)
    return v


VFS = install_fakes()
src = open(SRC).read().replace("import os\n", "import os_fake as os\n")
ns = {"__name__": "dualsd"}
exec(compile(src, SRC, "exec"), ns)
DualSDApp = ns["DualSDApp"]
Card = ns["Card"]


def fresh(c1=None, c2=None, fast=True, auto=True):
    BUS.reset()
    VFS.mounts.clear()
    sys.modules["settings"].store = {"dualsd_fast": fast, "dualsd_auto": auto}
    BUS.slots[1], BUS.slots[2] = c1, c2
    a = DualSDApp(sys.modules["system.hexpansion.config"].HexpansionConfig(1))
    return a


def tick(a):
    now = [None, a.inserted(1), a.inserted(2)]
    if now != a.seen:
        a.cards_changed(now)


def rw(dev, blk, payload):
    dev.writeblocks(blk, bytearray(payload * 512))


def rd(dev, blk):
    b = bytearray(512)
    dev.readblocks(blk, b)
    return bytes(b)


GB = 2 * 1024 * 1024  # blocks per GB
results = []


def check(name, cond):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name)


# 1: one card, fast mode -> SD 1-bit, SPI2 free
a = fresh(HWCard(16 * GB))
tick(a)
check("one card mounts at /sdcard_1 in SD 1-bit", a.mounts == {1: "/sdcard_1"} and a.mode == "SD 1-bit")
check("SPI2 left free in SD mode", BUS.spi_owner is None)

# 2: two cards -> SPI, interleaved reads and writes stay correct
a = fresh(HWCard(8 * GB), HWCard(32 * GB))
tick(a)
check("two cards mount /sdcard_1 + /sdcard_2 in SPI", a.mounts == {1: "/sdcard_1", 2: "/sdcard_2"} and a.mode == "SPI")
d1, d2 = VFS.mounts["/sdcard_1"], VFS.mounts["/sdcard_2"]
ok = True
for i in range(50):
    rw(d1, 100 + i, b"A")
    rw(d2, 100 + i, b"B")
    ok &= rd(d1, 100 + i) == b"A" * 512 and rd(d2, 100 + i) == b"B" * 512
check("interleaved write/read on both cards correct", ok and not BUS.errors)
check("card 1 data only on card 1", BUS.slots[1].data[120] == b"A" * 512 and BUS.slots[2].data[120] == b"B" * 512)

# 3: the smaller card is set up first so the bigger one is the driver's last card
a = fresh(HWCard(32 * GB), HWCard(8 * GB))
tick(a)
rd(VFS.mounts["/sdcard_1"], 30 * GB)
check("high block on the bigger card 1 readable", not BUS.errors)

# 4: card pulled out mid-write: other card goes on working
a = fresh(HWCard(8 * GB), HWCard(16 * GB))
tick(a)
rw(VFS.mounts["/sdcard_2"], 5, b"C")
BUS.slots[2] = None
tick(a)
check("pulled card unmounted, card 1 still mounted", a.mounts == {1: "/sdcard_1"})
r = rd(VFS.mounts["/sdcard_1"], 7)
check("card 1 readable after card 2 pulled while busy", r == bytes(512) and not BUS.errors)

# 5: card added while one is in SD mode -> both to SPI
a = fresh(HWCard(16 * GB))
tick(a)
BUS.slots[2] = HWCard(8 * GB)
tick(a)
check("second card in: both mounted in SPI", a.mode == "SPI" and set(a.mounts) == {1, 2} and not BUS.errors)

# 6: after two cards in SPI, Remove + Mount puts card 1 alone back in fast mode
BUS.slots[2] = None
tick(a)
a.select_handler("Card 1: Remove", 0)
a.select_handler("Card 1: Mount", 0)
check("after two cards, Remove + Mount: fast mode", a.mode == "SD 1-bit" and a.mounts == {1: "/sdcard_1"})
c = BUS.slots[1]
BUS.slots[1] = None
tick(a)
c.mode = None  # taken out = power off
BUS.slots[1] = c
tick(a)
check("re-inserted card goes back to SD 1-bit", a.mode == "SD 1-bit" and 1 in a.mounts)

# 7: Remove both -> SPI2 freed
a = fresh(HWCard(8 * GB), HWCard(8 * GB))
tick(a)
a.select_handler("", 0)
check("removing one keeps the other", a.mounts == {2: "/sdcard_2"} and BUS.spi_owner is not None)
a.select_handler("", 1)
check("removing both frees SPI2", not a.mounts and BUS.spi_owner is None)

# 8: format needs two presses, and only touches its own card
a = fresh(HWCard(8 * GB), HWCard(8 * GB))
tick(a)
a.select_handler("Format card 2", 3)
check("first Format press only arms", 0 not in BUS.slots[2].data or BUS.slots[2].data[0] != b"\x55" * 512)
a.select_handler("Format card 2", 3)
check("second press formats card 2 only", BUS.slots[2].data.get(0) == b"\x55" * 512 and BUS.slots[1].data.get(0) != b"\x55" * 512)
check("card 2 mounted again after format", 2 in a.mounts and not BUS.errors)

# 9: SPI bus busy (HDMI mirror) gives a message, no crash
a = fresh(HWCard(8 * GB), HWCard(8 * GB))
BUS.spi_owner = object()
tick(a)
check("busy SPI2 -> message, nothing mounted", not a.mounts and a.msg and "Mount failed" in a.msg)

# 10: auto mount off -> nothing mounted until asked
a = fresh(HWCard(8 * GB), auto=False)
tick(a)
check("auto mount off: not mounted", not a.mounts)
a.select_handler("", 0)
check("Mount from the menu works", a.mounts == {1: "/sdcard_1"})

# 11: old 2 GB card with a big card: big one only
a = fresh(HWCard(GB), HWCard(16 * GB))
tick(a)
check("2 GB + 16 GB: only the big one mounted, message", a.mounts == {2: "/sdcard_2"} and "old 2 GB" in (a.msg or ""))

# 12: badge reset with a card still in SPI mode: the power cut gets it out; a card that
# won't start in SD mode at all falls back to SPI
a = fresh(HWCard(8 * GB))
BUS.slots[1].mode = "SPI"
tick(a)
check("card left in SPI by a reset: fast mode", a.mode == "SD 1-bit" and a.mounts == {1: "/sdcard_1"})
a = fresh(HWCard(8 * GB))
BUS.slots[1].no_sd = True
tick(a)
check("card that can't do SD mode: mounted in SPI", a.mode == "SPI" and a.mounts == {1: "/sdcard_1"} and not BUS.mmc_slots)

# 13: another SD hexpansion already has SD/MMC slot 1 -> we take slot 0; our Remove
# doesn't stop the host under it; with both slots taken we use SPI
a = fresh(HWCard(8 * GB))
other = object()
reg = ns["sdmmc"]()
reg["used"][1] = other
BUS.mmc_host = True
tick(a)
check("other board on slot 1: we take slot 0", a.mode == "SD 1-bit" and a.sd_slot == 0 and reg["used"].get(0) is a)
a.select_handler("", 0)
check("our Remove keeps the host up for the other board", BUS.mmc_host and 0 not in reg["used"] and reg["used"].get(1) is other)
del reg["used"][1]
a.select_handler("", 0)
a.select_handler("", 0)
check("last user gone -> host closed", not BUS.mmc_host and not reg["keep"] and not reg["used"])
a = fresh(HWCard(8 * GB))
reg = ns["sdmmc"]()
reg["used"][0] = reg["used"][1] = object()
tick(a)
check("both SD/MMC slots taken -> SPI", a.mode == "SPI" and 1 in a.mounts)

# 14: LS5 write lost: read back and retried, no wrong data
a = fresh(HWCard(8 * GB), HWCard(16 * GB))
tick(a)
d1, d2 = VFS.mounts["/sdcard_1"], VFS.mounts["/sdcard_2"]
ok = True
for i in range(20):
    BUS.drop_ls5 = 1
    rw(d2, 300 + i, b"D")
    BUS.drop_ls5 = 1
    ok &= rd(d1, 300 + i) == bytes(512) and rd(d2, 300 + i) == b"D" * 512
check("lost LS5 writes retried, data right", ok and not BUS.errors and a.retries > 0 and 300 not in BUS.slots[1].data)

# 15: labels
a = fresh(HWCard(8 * GB))
tick(a)
check("labels", a.labels()[:3] == ["Card 1: Remove", "Card 2: empty", "Format card 1"])

# 17: Fast mode turned on after SPI: Remove + Mount is enough, no need to take the card out
a = fresh(HWCard(8 * GB), fast=False)
tick(a)
was = a.mode
a.remove(1)
a.opts[2] = True
a.mount(1)
pins = sys.modules["system.hexpansion.app"].HexpansionManagerApp.hexpansion_pins
check("SPI to fast mode with Remove + Mount", was == "SPI" and a.mode == "SD 1-bit"
      and BUS.cuts == 1 and not BUS.errors and BUS.cs2 == 1)
check("plug and unplug still noticed after a power cut",
      all(p.irqs == {1: "removed", 2: "inserted"} for p in pins))

# 18: Format needs two presses in a row; leaving the app or another choice cancels the first
a = fresh(HWCard(8 * GB))
tick(a)
rw(VFS.mounts["/sdcard_1"], 0, b"D")
kept = lambda: BUS.slots[1].data[0] == b"D" * 512
steps = []
for between in (a.menu.back_handler, lambda: a.select_handler("", 4)):
    a.select_handler("Format card 1", 2)
    between()
    a.select_handler("Format card 1", 2)
    steps.append(kept() and "ERASE" in a.notification)
    between()
a.select_handler("Format card 1", 2)
a.select_handler("Format card 1", 2)
check("Format: first press cancelled by leaving or another choice", all(steps))
check("Format: two presses in a row erase", not kept() and a.notification == "Card 1 formatted")

# 19: the Mode line: shown as on the SD Hexpansion, a mounted card changes over at once
a = fresh(HWCard(8 * GB))
tick(a)
seen = [(a.menu.menu_items[6], a.mode, list(a.mounts))]
for _ in range(2):
    a.select_handler(a.menu.menu_items[6], 6)
    seen.append((a.menu.menu_items[6], a.mode, list(a.mounts)))
    ok = a.notification == a.menu.menu_items[6]
check("Mode line switches a mounted card", ok and not BUS.errors and seen == [
    ("Mode: SD 1-bit", "SD 1-bit", [1]), ("Mode: SPI", "SPI", [1]), ("Mode: SD 1-bit", "SD 1-bit", [1])])
a.remove(1)
a.select_handler("", 6)
check("Mode with no card mounted: saved, nothing started", a.sd is None and a.menu.menu_items[6] == "Mode: SPI"
      and sys.modules["settings"].store["dualsd_fast"] is False)
a = fresh(HWCard(8 * GB), HWCard(16 * GB))
tick(a)
a.select_handler("", 6)
a.select_handler("", 6)
check("Mode with two cards: both stay mounted, in SPI", a.mode == "SPI" and set(a.mounts) == {1, 2} and not BUS.errors)

# 20: the card's size and free space in the mount message
a = fresh(HWCard(8 * GB))
a.select_handler("Card 1: Mount", 0)
check("mount message with size and free space",
      a.notification == "/sdcard_1 mounted (SD 1-bit) 15.9 GB, 15.3 free")

# 21: size and free space above the menu, for the card on the chosen line
class Ctx(list):
    def move_to(self, x, y):
        return self

    def rgb(self, *a):
        return self
    rectangle = rgb

    def clip(self):
        pass
    save = restore = clip

    def text(self, t):
        self.append(t)


a = fresh(HWCard(8 * GB))
a.select_handler("Card 1: Mount", 0)
a.notification = None
shown = []
for a.menu.position in range(7):
    c = Ctx()
    a.draw(c)
    shown.append(list(c))
fos, good = sys.modules["os_fake"], sys.modules["os_fake"].statvfs


def bad(p):
    raise OSError(5)


fos.statvfs, a.menu.position, c = bad, 0, Ctx()
a.draw(c)
fos.statvfs = good
check("card gone: no details, no crash", "".join(c) == "")
d = ["15.9 GB, 15.3 free"]
check("card details for card 1's lines", shown == [d, [], d, [], [], [], []])

# 16: deinit() (unplugged, or SD Card Test wants the card), then mounted again
for cards, mode in (((HWCard(8 * GB),), "SD 1-bit"), ((HWCard(8 * GB), HWCard(16 * GB)), "SPI")):
    a = fresh(*cards)
    tick(a)
    was = list(a.mounts)
    started = a.mode == mode and len(was) == len(cards)
    a.deinit()
    gone = not a.mounts and a.sd is None and not VFS.mounts and not ns["sdmmc"]()["used"]
    a.deinit()  # twice does no harm
    for n in was:
        a.mount(n)
    check("deinit lets go of the cards (%s)" % mode, started and gone and list(a.mounts) == was)

bad = [n for n, ok in results if not ok]
print("%d/%d passed" % (len(results) - len(bad), len(results)))
sys.exit(1 if bad else 0)
