# Raw two-card test: no file systems. Card 1 is ONLY READ. Card 2 gets raw writes in
# a test area (blocks 1,000,000+). Counts wrong reads and LS5 retries.
import time, random
from system.scheduler import scheduler

drv = [a for a in scheduler.apps if type(a).__name__ == "DualSDApp"][0]
print("before: mode", drv.mode, "mounts", drv.mounts, "seen", drv.seen)
assert not drv.mounts, "unmount first"
drv.opts[2] = False
drv.start()
print("started: mode", drv.mode, "cards", {n: c.blocks for n, c in drv.cards.items()}, "retries", drv.retries)
c1, c2 = drv.cards[1], drv.cards[2]
assert type(c1).__name__ == "Card"
c1.writeblocks = None  # card 1 read-only: any write attempt would crash the test

random.seed(11)
B1 = [random.randrange(0, min(c1.blocks, 2000000)) for _ in range(40)]
B2 = [1000000 + i for i in range(40)]

NB = [1]
def rd(c, b, nb=None):
    buf = bytearray(512 * (nb or NB[0]))
    c.readblocks(b, buf)
    return bytes(buf)

def pat(seed, nb):
    return bytes([(seed * 13 + k) & 255 for k in range(512 * nb)])

ref1 = {b: rd(c1, b) for b in B1}  # card 1 reference, grouped reads
again = sum(rd(c1, b) != ref1[b] for b in B1)
print("card 1 reference reads repeat-check wrong:", again)

ref2 = {}
for i, b in enumerate(B2):  # card 2 test pattern
    data = bytes([(i * 7 + k) & 255 for k in range(512)])
    buf = bytearray(data)
    drv.cards[2].drv.select(2)
    c2.drv.sd  # noqa
    type(c2).writeblocks(c2, b, buf)
    ref2[b] = data
w1 = w2 = errs = 0
t = time.ticks_ms()
r0 = drv.retries
R1 = {}
for b in B1[:10]:
    R1[b] = rd(c1, b, 32)  # 16 KB reference runs on card 1
R2 = {}
for j in range(10):
    b = 1100000 + j * 64
    R2[b] = pat(j, 32)
    type(c2).writeblocks(c2, b, bytearray(R2[b]))
for it in range(400):
    op = random.randrange(3)
    nb = random.choice((1, 2, 4, 8, 16, 32))
    try:
        if op == 0:
            b = random.choice(list(R2))
            data = pat(it, nb)
            type(c2).writeblocks(c2, b, bytearray(data))
            R2[b] = data + R2[b][len(data):]
        elif op == 1:
            b = random.choice(list(R1))
            if rd(c1, b, nb) != R1[b][:512 * nb]:
                w1 += 1
        else:
            b = random.choice(list(R2))
            if rd(c2, b, nb) != R2[b][:512 * nb]:
                w2 += 1
    except Exception as e:
        errs += 1
        print("  op", op, "ERR", repr(e))
        if errs > 5:
            break
print("400 mixed ops in %d ms" % time.ticks_diff(time.ticks_ms(), t))
print("card 1 wrong reads:", w1, "| card 2 wrong reads:", w2, "| errors:", errs, "| LS5 retries:", drv.retries - r0)
final1 = sum(rd(c1, b) != ref1[b] for b in B1) + sum(rd(c1, b, 32) != v for b, v in R1.items())
final2 = sum(rd(c2, b) != ref2[b] for b in B2) + sum(rd(c2, b, 32) != v for b, v in R2.items())
print("final check: card 1 wrong", final1, "| card 2 wrong", final2)
drv.stop()
print("RESULT", "PASS" if not (again or w1 or w2 or errs or final1 or final2) else "FAIL")
