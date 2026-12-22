# Two-card test: card 1 READ-ONLY, card 2 writes in _dualsd_test only.
# Interleaves card 1 reads with card 2 writes/reads and checks both by sha256.
import os, time, hashlib, binascii, random
from system.scheduler import scheduler

drv = [a for a in scheduler.apps if type(a).__name__ == "DualSDApp"][0]
import vfs
print("start: mode", drv.mode, "mounts", drv.mounts, "seen", drv.seen, "msg", drv.msg)
HOT = True  # cards already mounted by hot insert (card 1 read-only via dualsd_debug)
if not HOT:
    drv.opts[2] = False
FORMAT2 = False  # spare card 2 only
if FORMAT2:
    drv.start()
    vfs.VfsFat.mkfs(drv.cards[2])
    print("card 2 formatted")
if HOT:
    if set(drv.mounts) != {1, 2}:
        raise SystemExit("need both cards mounted")
    p1, p2 = drv.mounts[1], drv.mounts[2]
    try:
        open(p1 + "/_ro_check", "w")
        raise SystemExit("card 1 is NOT read-only: stopping")
    except OSError:
        pass
else:
    drv.mount(2)
    drv.mount(1)
    # card 1 read-only for this test
    p1, p2 = drv.mounts[1], drv.mounts[2]
    vfs.umount(p1)
    vfs.mount(drv.cards[1], p1, readonly=True)
print("mounted: mode", drv.mode, drv.mounts, "card 1 read-only")

def hx(hh):
    return binascii.hexlify(hh.digest()).decode()[:16]

def find_files(root, want=3):
    out, todo = [], [root]
    while todo and len(out) < want:
        d = todo.pop(0)
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for n in names:
            p = d + "/" + n
            try:
                st = os.stat(p)
            except OSError:
                continue
            if st[0] & 0x4000:
                if not n.startswith("System Volume"):
                    todo.append(p)
            elif st[6] > 20000 and len(out) < want:
                out.append((p, st[6]))
    return out

s1 = os.statvfs(p1)
print("card 1:", len(os.listdir(p1)), "entries,", s1[0] * s1[2] >> 20, "MB")
files1 = find_files(p1)
print("card 1 test files:", files1)

def hash_file(p, maxb=200000):
    hh, n = hashlib.sha256(), 0
    with open(p, "rb") as f:
        while n < maxb:
            d = f.read(4096)
            if not d:
                break
            hh.update(d); n += len(d)
    return hx(hh)

ref1 = {p: hash_file(p) for p, _ in files1}  # solo reads, few switches

d2 = p2 + "/_dualsd_test"
try:
    os.mkdir(d2)
except OSError:
    pass
random.seed(3)
block = bytes(random.getrandbits(8) for _ in range(4096))
want2 = {}
t = time.ticks_ms()
fails = 0
for i, (p, size) in enumerate(files1 * 2):
    # card 1 read chunk, card 2 write chunk, alternating
    out = d2 + "/w%d.bin" % i
    h1, h2 = hashlib.sha256(), hashlib.sha256()
    n = 0
    with open(p, "rb") as fa, open(out, "wb") as fb:
        while n < 200000:
            a = fa.read(4096)
            if not a:
                break
            h1.update(a); n += len(a)
            chunk = block[i:] + block[:i]
            fb.write(chunk); h2.update(chunk)
    want2[out] = hx(h2)
    ok = hx(h1) == ref1[p]
    fails += not ok
    print("  pass", i, "card1", "ok" if ok else "WRONG", "| wrote", out.split("/")[-1])
print("interleaved: %d ms" % time.ticks_diff(time.ticks_ms(), t))

bad2 = 0
for f, w in want2.items():  # read card 2 files interleaved with card 1
    hh = hashlib.sha256()
    with open(f, "rb") as fb, open(files1[0][0], "rb") as fa:
        while True:
            d = fb.read(4096)
            if not d:
                break
            hh.update(d)
            fa.read(512)
    bad2 += hx(hh) != w
print("card 2 files bad:", bad2)

bad1 = sum(hash_file(p) != w for p, w in ref1.items())
print("card 1 rehash bad:", bad1)
for f in want2:
    os.remove(f)
os.rmdir(d2)
print("cleaned; card 2 entries", len(os.listdir(p2)), "| card 1 entries", len(os.listdir(p1)))
print("LS5 retries", drv.retries)
print("RESULT", "PASS" if not (fails or bad2 or bad1) else "FAIL")
