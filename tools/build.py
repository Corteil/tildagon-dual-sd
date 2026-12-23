#!/usr/bin/env python3
"""Compile app/app.py to app/app.mpy, small enough for the hexpansion's EEPROM.

    tools/build.py          build (needs mpy-cross, or its path in MPYCROSS)
    tools/build.py --test   run tests/test_app.py on the shortened source too

Long names used only inside the driver are shortened, line numbers are left out (-O3) and
so is the path of this folder. app/app.py itself is not changed.
"""
import os
import re
import subprocess
import sys
import tempfile
from string import ascii_letters as LETTERS

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
ROOM = 5560  # 11 blocks of 512 B, less the 72 B of links LittleFS keeps in them
# Not here: names the badge or other apps use (mount, mounts, stop, deinit, refresh, sd,
# sd_slot, background_task, update, draw, readblocks, writeblocks, ioctl ...).
NAMES = ("cards_changed", "foregrounded", "cut_power", "start_spi", "mount_all", "spi_card",
         "inserted", "settle", "drop_sd", "retries", "SDSC_BLOCKS", "SCRATCH",
         "DEFAULTS", "labels", "leave", "wake", "armed", "SD_FREQ", "APPDIR", "NAMES",
         "notification", "select", "dirty", "sdmmc", "opts", "seen", "msg", "det", "KEYS")


def shorten(text):
    for i, name in enumerate(NAMES):
        text = re.sub(r"\b%s\b" % name, "q" + LETTERS[i], text)
    return text


def read(name):
    with open(os.path.join(HERE, name)) as f:
        return f.read()


def main():
    src = read("app/app.py")
    if re.search(r"\bq[a-zA-Z]\b", src):
        sys.exit("app.py already uses a name like qa: the short names would clash")
    for name in NAMES:
        if not re.search(r"\b%s\b" % name, src):
            sys.exit("%s is no longer in app.py: take it out of NAMES" % name)
    with tempfile.TemporaryDirectory() as d:
        os.makedirs(d + "/app")
        os.makedirs(d + "/tests")
        with open(d + "/app/app.py", "w") as f:
            f.write(shorten(src))
        if "--test" in sys.argv:
            with open(d + "/tests/test_app.py", "w") as f:
                f.write(shorten(read("tests/test_app.py")))
            sys.exit(subprocess.call([sys.executable, d + "/tests/test_app.py"]))
        out = os.path.abspath(os.path.join(HERE, "app/app.mpy"))
        subprocess.check_call([os.environ.get("MPYCROSS", "mpy-cross"), "-O3", "-s", "app.py",
                               d + "/app/app.py", "-o", out])
    size = os.path.getsize(out)
    print("app/app.mpy: %d of %d bytes" % (size, ROOM))
    if size > ROOM:
        sys.exit("too big for the EEPROM")


if __name__ == "__main__":
    main()
