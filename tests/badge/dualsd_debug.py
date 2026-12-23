# NOT USED BY THE CURRENT DRIVER: its hook was removed after commit 869d4de to make room.
# Test hook for the Dual SD driver: copy to the badge root as /dualsd_debug.py.
# Logs inserts, starts and mounts to /dualsd_debug.log, and mounts card 1 READ-ONLY.
# Delete /dualsd_debug.py from the badge to switch it off.
import sys, time, vfs

LOG = "/dualsd_debug.log"


def log(*a):
    try:
        with open(LOG, "a") as f:
            f.write("%d %s\n" % (time.ticks_ms(), " ".join(str(x) for x in a)))
    except Exception:
        pass


class _Vfs:
    # the driver's vfs with card 1 mounted read-only
    def __getattr__(self, k):
        return getattr(vfs, k)

    def mount(self, dev, path, readonly=False):
        ro = readonly or path.endswith("_1")
        log("mount", path, "readonly" if ro else "rw", type(dev).__name__)
        return vfs.mount(dev, path, readonly=ro)


def state(a):
    c = a.config
    return "mode=%s mounts=%s cards=%s cur=%s dirty=%s retries=%s ls5=%s hs1=%s" % (
        a.mode, a.mounts, {n: getattr(d, "blocks", "sd") for n, d in a.cards.items()},
        a.cur, a.dirty, a.retries, c.ls_pin[4].value(), c.pin[0].value())


def hook(a):
    sys.modules[type(a).__module__].vfs = _Vfs()
    log("---- hook, port", a.config.port, "opts", a.opts)

    def wrap(name):
        orig = getattr(a, name)

        def f(*args):
            log(">", name, args, state(a))
            try:
                r = orig(*args)
            except Exception as e:
                log("!", name, "raised", repr(e), state(a))
                raise
            log("<", name, state(a))
            return r
        setattr(a, name, f)
    for name in ("cards_changed", "start", "stop", "mount", "umount"):
        wrap(name)
