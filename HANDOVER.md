# Handover: Dual SD driver (23 December 2026)

Alternative app/driver for [Dan Nixon's Dual SD Hexpansion](https://github.com/DanNixon/microsd-hexpansion).
Dan designed the board and wrote its original firmware. See the [README](README.md) for
behaviour, the three bus traps and test results.

## State

- Badge tests passed on 2026-12-22, one card and two (README, "Install" onwards).
- One earlier two-card test damaged the spare card's FAT. The cause was never proven;
  later tests passed.
- Later changes (the card details display) have no badge result recorded here.
- [tildagon-sd-driver](https://github.com/Corteil/tildagon-sd-driver) is meant to replace
  this app, but is untested on a badge. Put new features there.

## Take care

- Test writes on a spare card only.
- `ls_pin[0]` is card detect on this board: never drive it.
- `app.mpy` must be at most 5,560 bytes (`tools/build.py`).
