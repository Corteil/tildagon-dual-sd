#!/bin/bash
# Put the Dual SD driver on the hexpansion's EEPROM (the hexpansion must be in PORT).
#   tools/install.sh [PORT] [DEVICE]      default port 1, /dev/ttyACM0
# Built with tools/build.py.
# Keeps the EEPROM header (vendor id, serial). Backs up what is there first, swaps
# app.py for app.mpy, checks the copy by sha256, and puts the backup back on failure.
set -euo pipefail
PORT=${1:-1}
DEV=${2:-/dev/ttyACM0}
HERE=$(cd "$(dirname "$0")/.." && pwd)
MPY=$HERE/app/app.mpy
MPYCROSS=${MPYCROSS:-mpy-cross}
D=/hexpansion_$PORT
BK=$HERE/backups/eeprom-port$PORT-$(date +%Y%m%d-%H%M%S)
mp() { mpremote connect "$DEV" resume "$@"; }

MPYCROSS=$MPYCROSS "$HERE/tools/build.py"
WANT=$(sha256sum "$MPY" | cut -d' ' -f1)
SIZE=$(stat -c %s "$MPY")

mkdir -p "$BK"
FILES=$(mp exec "import os; print(' '.join(os.listdir('$D')))" | tail -1 | tr -d '\r')
for f in $FILES; do mp cp ":$D/$f" "$BK/$f" >/dev/null; done
echo "backup of $D ($FILES) in $BK"

# free space if the old files go (LittleFS blocks of 512 B, keep 2 spare)
mp exec "
import os
def cap(n):  # bytes a file of n blocks holds: block i starts with links to earlier blocks
    c = 0
    for i in range(n):
        c += 512
        while i:
            c -= 4
            if i & 1: break
            i >>= 1
    return c
def blocks(size):
    n = 1
    while cap(n) < size: n += 1
    return n
st = os.statvfs('$D'); used = sum(blocks(os.stat('$D/' + f)[6]) for f in os.listdir('$D'))
room = cap(st[3] + used - 2)
print('room', room, 'need', $SIZE)
if room < $SIZE: raise SystemExit('not enough room on the EEPROM')
"
mp exec "
import os
for f in os.listdir('$D'):
    os.remove('$D/' + f)
"
if mp cp "$MPY" ":$D/app.mpy" >/dev/null &&
   GOT=$(mp exec "
import hashlib, binascii
print(binascii.hexlify(hashlib.sha256(open('$D/app.mpy','rb').read()).digest()).decode())" | tail -1 | tr -d '\r') &&
   [ "$GOT" = "$WANT" ]; then
    echo "installed $D/app.mpy ($SIZE B, sha256 $WANT)"
else
    echo "copy failed: putting the backup back" >&2
    mp exec "
import os
for f in os.listdir('$D'):
    os.remove('$D/' + f)
" || true
    for f in $FILES; do mp cp "$BK/$f" ":$D/$f" >/dev/null; done
    exit 1
fi
echo "reset the badge (or re-plug the hexpansion) to start the new driver"
