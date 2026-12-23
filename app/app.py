# For Dan Nixon's Dual SD Hexpansion (https://github.com/DanNixon/microsd-hexpansion); Dan designed
# the board and wrote its original firmware.
# Modelled on Nathan Dumont's SD Hexpansion app (https://github.com/hairymnstr/sdhexpansion),
# licensed under CERN-OHL-P v2 (see LICENSE.txt).
# Modified by Brian Corteil, December 2026: adapted for the dual microSD hexpansion, with both card slots, card detect and SD 1-bit mode.
#
# Dual uSD hexpansion driver: both card slots, mounted at /sdcard_1 and /sdcard_2.
#
# Board (Dan Nixon's microsd-hexpansion): MOSI HS2, SCK HS3, MISO HS4, CS slot 1 HS1,
# CS slot 2 LS5, card detect LS1 / LS4 (0 = card in). No card power switch, so the
# whole port's power is cut to get a card out of SPI mode.
#
# Two cards share one SPI bus (SPI2). The native SDCard driver sets its own CS pin
# (HS1) by software for every command, so card 2 is reached by making HS1 an input
# (the pull-up keeps card 1 off) and pulling LS5 low. A single card can instead use
# SD 1-bit mode at 40 MHz on the SD/MMC host, which leaves SPI2 free.
import app
import os
import settings
import sys
import time
import vfs
import system.hexpansion.app as manager
from machine import Pin, SDCard
from system.hexpansion.config import HexpansionConfig
from system.eventbus import eventbus
from system.hexpansion.events import HexpansionAppLauncherAddEvent
from system.launcher.app import AppDirAddedNotificationEvent, AppDirRemovedNotificationEvent
from system.scheduler.events import RequestForegroundPushEvent
from app_components import Menu, Notification, clear_background
from async_helpers import sleep_ms

APPDIR = "/sdcard_apps"
KEYS = ("dualsd_auto", "dualsd_quiet", "dualsd_fast")
NAMES = ("Auto mount: ", "Quiet start: ")
DEFAULTS = (True, False, True)
SD_FREQ = 40_000_000
SDSC_BLOCKS = 4194304  # 2 GB: old byte-addressed cards are this size or smaller
SCRATCH = bytearray(512)


def sdmmc():
    # Shared with the SD hexpansion driver: SD/MMC slots in use, and card objects kept
    # open. Closing (or garbage-collecting) any SD/MMC SDCard stops the whole host,
    # cutting off the other slot, so the host is only closed when the last user goes.
    import sys
    r = sys.modules.get("_sdmmc")
    if r is None:
        r = sys.modules["_sdmmc"] = {"used": {}, "keep": []}
    return r


class Card:
    # block device for one slot; switches the shared bus to this card on each use
    def __init__(self, drv, n, blocks):
        self.drv, self.n, self.blocks = drv, n, blocks

    def readblocks(self, b, buf):
        self.drv.select(self.n)
        self.drv.sd.readblocks(b, buf)

    def writeblocks(self, b, buf):
        self.drv.select(self.n)
        self.drv.dirty = True
        self.drv.sd.writeblocks(b, buf)

    def ioctl(self, op, arg):
        if op == 4:
            return self.blocks
        if op == 5:
            return 512
        if op == 3 and self.drv.cards.get(self.n) is self:  # sync: let the last write finish
            self.drv.select(self.n)
            self.drv.settle()
        return 0  # init/deinit: the shared driver is started and stopped by the app


class DualSDApp(app.App):
    def __init__(self, config=None):
        self.config = c = config or HexpansionConfig(2)
        self.opts = [bool(settings.get(k, d)) for k, d in zip(KEYS, DEFAULTS)]
        self.det = (c.ls_pin[0], c.ls_pin[3])
        for p in self.det:
            p.init(p.IN)
        c.ls_pin[4].init(c.ls_pin[4].OUT)
        c.ls_pin[4].value(1)
        self.sd = self.sd_slot = self.cur = None
        self.dirty = False
        self.retries = 0  # LS5 writes that had to be repeated
        self.mode = ""
        self.cards = {}  # slot -> Card or SDCard, while started
        self.mounts = {}  # slot -> mount path
        self.seen = [None, None, None]
        self.armed = 0
        self.msg = None
        self.notification = None
        self.foregrounded = False
        self.menu = Menu(self, self.labels(), select_handler=self.select_handler,
                         back_handler=self.leave)
        eventbus.emit(HexpansionAppLauncherAddEvent(c.port, "Dual SD"))
        super().__init__()

    # ---- the bus ----
    def inserted(self, n):
        return self.det[n - 1].value() == 0

    def cs(self, n):
        # select slot n (0 = none); HS1 as an input lets its pull-up hold card 1 off
        # Card 1 off first, then LS5, read back (an expander write can fail without an
        # error, which left card 2 listening to card 1's commands), then card 1 on.
        c = self.config
        c.pin[0].init(Pin.IN, Pin.PULL_UP)
        want = 0 if n == 2 else 1
        for _ in range(5):
            c.ls_pin[4].value(want)
            if c.ls_pin[4].value() == want:
                break
            self.retries += 1
        else:
            raise OSError("card 2 CS stuck")
        if n == 1:
            c.pin[0].init(Pin.OUT, value=1)

    def settle(self):
        # a read waits until the card has finished a write; switching before then hung it
        if self.dirty:
            self.sd.readblocks(0, SCRATCH)
            self.dirty = False

    def select(self, n):
        if self.cur == n or self.mode != "SPI":
            return
        self.settle()
        self.cs(n)
        self.cur = n
        self.sd.readblocks(0, SCRATCH)  # the first read after a switch can be wrong

    def wake(self):
        # CMD0 to both slots with both CS low: every card goes into SPI mode, so none
        # stays in SD mode answering on the shared lines while the other is set up
        c = self.config
        mosi, sck = c.pin[1], c.pin[2]
        mosi.init(Pin.OUT, value=1)
        sck.init(Pin.OUT, value=0)
        c.pin[0].init(Pin.OUT, value=1)
        c.ls_pin[4].value(1)

        def send(data):
            for byte in data:
                for i in range(7, -1, -1):
                    mosi.value((byte >> i) & 1)
                    sck.value(1)
                    sck.value(0)
        send(b"\xff" * 10)
        c.pin[0].value(0)
        c.ls_pin[4].value(0)
        send(b"\x40\x00\x00\x00\x00\x95" + b"\xff" * 16)
        c.pin[0].value(1)
        c.ls_pin[4].value(1)
        send(b"\xff")
        mosi.init(Pin.IN)
        sck.init(Pin.IN)

    def cut_power(self):
        # The port's detect line, low while a hexpansion is in, switches its power: drive
        # it high for a moment. The hexpansion manager watches the same line and would
        # restart this app, so its interrupts are off meanwhile.
        c = self.config
        ls = c.ls_pin[4]
        for p in c.pin:
            p.init(Pin.IN)
        ls.init(ls.IN)
        p = manager.HexpansionManagerApp.hexpansion_pins[c.port - 1]
        p.irq(handler=None)
        try:
            p.init(p.OUT, value=1)
            time.sleep_ms(200)
        finally:
            p.init(p.IN)
        time.sleep_ms(200)
        p.value()  # the expander now has "plugged in" as the last level
        p.irq(handler=manager.Hexpansion_inserted, trigger=p.IRQ_FALLING)
        p.irq(handler=manager.Hexpansion_removed, trigger=p.IRQ_RISING)
        c.pin[0].init(Pin.IN, Pin.PULL_UP)
        ls.init(ls.OUT, value=1)

    def spi_card(self, n):
        c = self.config
        sd = SDCard(slot=3, sck=c.pin[2], mosi=c.pin[1], miso=c.pin[3], cs=c.pin[0])
        self.cs(n)  # after SDCard(): it takes HS1 as its CS pin
        try:
            info = sd.info()
        except:  # noqa: E722 (raised again)
            sd.deinit()
            raise
        return sd, info[0] // info[1]

    def start(self):
        # (re)start the bus for the cards that are in; mounted cards stay mounted
        keep = list(self.mounts)
        self.stop()
        c = self.config
        here = [n for n in (1, 2) if self.inserted(n)]
        if not here:
            raise OSError("no card")
        if len(here) == 1 and self.opts[2]:
            n = here[0]
            used = sdmmc()["used"]
            slot = 0 if 1 in used else 1
            if slot not in used:  # both slots taken: use SPI
                self.cut_power()
                self.sd = SDCard(slot=slot, width=1, sck=c.pin[2], cmd=c.pin[1],
                                 data=(c.pin[3],), freq=SD_FREQ)
                used[slot] = self
                self.sd_slot = slot
                try:
                    self.sd.info()
                    self.cards[n] = self.sd
                    self.mode = "SD 1-bit"
                except Exception:
                    self.drop_sd()
        if not self.cards:
            self.start_spi(here)
        for n in keep:
            if n in self.cards:
                self.mount(n)

    def start_spi(self, here):
        self.wake()
        size = {}
        for n in here:
            sd, size[n] = self.spi_card(n)
            sd.deinit()
        if len(here) == 2 and min(size.values()) <= SDSC_BLOCKS < max(size.values()):
            small = min(here, key=size.get)  # old and new cards address blocks differently
            self.msg = "Card %d: old 2 GB type, use it alone" % small
            here.remove(small)
        big = max(here, key=size.get)  # the driver checks blocks against its last card
        self.sd = self.spi_card(big)[0]
        self.cur, self.mode = big, "SPI"  # sd_slot is None since stop()
        for n in here:
            self.cards[n] = Card(self, n, size[n])

    def stop(self):
        for n in list(self.mounts):
            self.umount(n)
        if self.sd:
            try:
                self.settle()
            except Exception:
                pass
            self.drop_sd()
        self.cur = None
        self.dirty = False
        self.cards = {}
        self.mode = ""
        self.cs(0)

    deinit = stop  # the badge calls it when the hexpansion is unplugged; SD Card Test too

    def drop_sd(self):
        sd, slot, self.sd, self.sd_slot = self.sd, self.sd_slot, None, None
        if slot is None:
            sd.deinit()  # SPI: closes only this card's SPI bus
            return
        r = sdmmc()
        r["used"].pop(slot, None)
        r["keep"].append(sd)  # closing it now would stop the other slot too
        if not r["used"]:
            for k in r["keep"]:
                k.deinit()
            del r["keep"][:]

    # ---- mounting ----
    def mount(self, n):
        if n in self.mounts:
            return
        if n not in self.cards:
            self.start()
        if n not in self.cards:
            raise OSError("card %d not usable" % n)
        if n in self.mounts:
            return
        path = "/sdcard_%d" % n
        if path[1:] in os.listdir("/"):
            path = "/sdcard_%d_%d" % (self.config.port, n)
        vfs.mount(self.cards[n], path)
        sys.path.append(path)
        eventbus.emit(AppDirAddedNotificationEvent(path + APPDIR))
        self.mounts[n] = path

    def umount(self, n):
        path = self.mounts.pop(n, None)
        if path:
            try:
                vfs.umount(path)
            except Exception:
                pass
            if path in sys.path:
                sys.path.remove(path)
            eventbus.emit(AppDirRemovedNotificationEvent(path + APPDIR))

    def mount_all(self):
        for n in (1, 2):
            if self.inserted(n) and (n in self.cards or not self.cards):
                self.mount(n)

    def remove(self, n):
        self.umount(n)
        if not self.mounts:
            self.stop()  # nothing mounted: free the bus for the HDMI mirror or a camera

    def format(self, n):
        self.umount(n)
        if n not in self.cards:
            self.start()
        vfs.VfsFat.mkfs(self.cards[n])
        self.mount(n)

    # ---- card detect, every half second, foreground or not ----
    async def background_task(self):
        while True:
            now = [None, self.inserted(1), self.inserted(2)]
            if now != self.seen:
                await sleep_ms(300)  # let the card seat, then look again
                now = [None, self.inserted(1), self.inserted(2)]
                self.cards_changed(now)
            await sleep_ms(500)

    def cards_changed(self, now):
        added = False
        for n in (1, 2):
            if self.seen[n] and not now[n]:  # taken out: forget it, don't wait on it
                if self.cards.pop(n, None) is not None and (self.cur == n or self.mode != "SPI"):
                    self.cur, self.dirty = None, False
                self.umount(n)
                if not self.cards and self.sd:
                    self.stop()
            if now[n] and not self.seen[n]:
                added = True
        self.seen = now
        if added and (self.opts[0] or self.mounts):
            # a new card needs the bus started again (start() keeps what was mounted)
            try:
                self.start()
                if self.opts[0]:
                    self.mount_all()
            except Exception as e:
                self.msg = "Mount failed: %s" % e
        self.refresh()

    # ---- menu ----
    def labels(self):
        out = []
        for n in (1, 2):
            if n in self.mounts:
                out.append("Card %d: Remove" % n)
            elif self.det[n - 1].value() == 0:
                out.append("Card %d: Mount" % n)
            else:
                out.append("Card %d: empty" % n)
        out += ["Format card 1", "Format card 2"]
        out += [name + ("On" if v else "Off") for name, v in zip(NAMES, self.opts)]
        out.append("Mode: SD 1-bit" if self.opts[2] else "Mode: SPI")
        return out

    def refresh(self):
        self.menu.menu_items[:] = self.labels()

    def leave(self):
        self.armed = 0  # Format needs both presses again
        self.minimise()

    def select_handler(self, item, idx):
        armed, self.armed = self.armed, 0
        try:
            if idx < 2:
                n = idx + 1
                if n in self.mounts:
                    self.remove(n)
                    item = "Card %d removed: safe to take out" % n
                elif self.inserted(n):
                    self.mount(n)
                    item = "%s mounted (%s)" % (self.mounts[n], self.mode)
                else:
                    item = "No card in slot %d" % n
            elif idx < 4:
                n = idx - 1
                if not self.inserted(n):
                    item = "No card in slot %d" % n
                elif armed != n:
                    self.armed = n
                    item = "Select again to ERASE card %d" % n
                else:
                    self.format(n)
                    item = "Card %d formatted" % n
            else:
                k = idx - 4
                self.opts[k] = not self.opts[k]
                settings.set(KEYS[k], self.opts[k])
                settings.save()
                item = self.labels()[idx]
                if k == 2 and self.mounts:
                    self.start()  # mounted cards change over now
        except Exception as e:
            item = "%s failed: %s" % (item, e)
        self.refresh()
        self.notification = Notification(item)

    # ---- screen ----
    def draw(self, ctx):
        clear_background(ctx)
        self.menu.draw(ctx)
        # each mounted card's size and free space, in a strip over the menu lines that scroll
        # up there (statvfs doesn't read the card: the free space count is in memory)
        if self.mounts:
            ctx.save()
            ctx.rectangle(-120, -120, 240, 44).clip()
            clear_background(ctx)
            ctx.font_size = 12
            ctx.rgb(1, 1, 1)
            for n, path in self.mounts.items():
                try:
                    s = os.statvfs(path)
                except OSError:
                    continue  # e.g. pulled out while mounted
                ctx.move_to(0, 14 * n - 112).text("%d: %.1f GB, %.1f free" % (
                    n, s[1] * s[2] / 1e9, s[1] * s[3] / 1e9))
            ctx.restore()
        if self.notification:
            self.notification.draw(ctx)

    def update(self, delta):
        if self.msg:
            self.notification = Notification(self.msg)
            self.msg = None
            eventbus.emit(RequestForegroundPushEvent(self))
            self.foregrounded = True
        if not self.foregrounded:
            if not self.opts[1]:
                eventbus.emit(RequestForegroundPushEvent(self))
            self.foregrounded = True
        self.menu.update(delta)
        if self.notification:
            self.notification.update(delta)


__app_export__ = DualSDApp
