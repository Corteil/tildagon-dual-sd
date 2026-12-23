# Dual SD driver for the Tildagon

An EEPROM driver app for the dual micro SD card hexpansion
([DanNixon/microsd-hexpansion](https://github.com/DanNixon/microsd-hexpansion), sold by
The Machine Shop). The board's original driver only mounts slot 1. This one uses both slots.
It works like Nathan's SD hexpansion driver: same menu style, settings and app folder.

## What it does

- Mounts **slot 1 at `/sdcard_1`** and **slot 2 at `/sdcard_2`**. If one of those names is
  already used, it mounts at `/sdcard_<port>_<slot>` instead. Gallery, Screengrab, TildaBASIC
  and File Explorer already look for `/sdcard*`.
- **Card detect**: it mounts a card when you put it in (with Auto mount on) and unmounts it
  when you take it out.
- **Apps on the card**: Tildagon apps in a `sdcard_apps` folder show up in the launcher, the
  same as with Nathan's driver.
- **SD 1-bit mode**: when only one slot has a card, that card runs in SD 1-bit mode at 40 MHz,
  about twice as fast as SPI for reads (measured with tildagon-sd-max). This also leaves the
  SPI2 bus free for the HDMI mirror or a camera hexpansion.
- **Two cards**: both share the SPI bus, and the driver switches between them for each read
  or write.

## Menu

| Item | What it does |
|------|--------------|
| Card 1: Mount / Remove | Mounts the card, or unmounts it so it is safe to take out. When no card is mounted, the SPI bus is released. "empty" means there is no card in the slot. |
| Card 2: Mount / Remove | The same for slot 2. The top of the screen shows the size and free space of each mounted card, one line each. The message after mounting shows the mode in use. |
| Format card 1 / 2 | Erases the card and formats it as FAT. Select it twice: the first press only warns you. |
| Auto mount | On (default): cards are mounted at start-up and when put in. Saved as `dualsd_auto`. |
| Quiet start | On: the app doesn't pop up at start-up. It stays in the launcher as "Dual SD". Saved as `dualsd_quiet`. |
| Mode | SD 1-bit (default) or SPI, for a card on its own. A mounted card changes over straight away. Two cards always use SPI, whatever this says. Saved as `dualsd_fast`. |

## Things to know

- The board has no power switch for the cards, and a card that has been in SPI mode stays in it
  until its power goes. So before starting SD 1-bit mode, the driver cuts the whole port's power for
  0.2 seconds with the badge's own switch. After using two cards,
  choose Remove and then Mount: no need to take the card out. If a card still won't start in
  SD 1-bit mode, the driver uses SPI.
- When the second card goes in, the driver restarts the bus in SPI mode. Cards that were
  mounted stay mounted.
- An old SD card (2 GB or smaller, "SDSC") addresses blocks differently from SDHC/SDXC
  cards. Next to a bigger card it is left unmounted, with a message. On its own it works.
- Next to an SD hexpansion (Nathan's board, Corteil/sdhexpansion with the same change) both
  can run in SD 1-bit mode: they share a record of the two SD/MMC slots
  (`sys.modules['_sdmmc']`). Closing any SD/MMC card object stops the whole SD/MMC host in
  this firmware, so a released one is kept open until the last board lets go. Tested
  2026-12-22: slots 0 and 1, interleaved reads and writes, Remove + Mount on each board
  while the other is read: PASS.
- SPI mode needs SPI2. While the HDMI mirror is attached, only SD 1-bit mode (one card) works.
- Apps on the second card are in a folder that is also called `sdcard_apps`. The first card's
  folder comes first on the import path, so apps on the second card may not start from the
  launcher. Files work normally. Nathan's driver has the same limit.

## How the two cards share the bus

The SPI driver (`machine.SDCard`, ESP-IDF sdspi) sets its CS pin (HS1, card 1) in software
for every command. For card 2, the app makes HS1 an input with a pull-up, which keeps card 1
deselected, and pulls card 2's CS (LS5, on the I2C expander) low. Tests on this board
(2026-11-30) found three traps, and the driver handles each one:

- the first read after a switch can return the other card's data, so one throwaway read
  follows every switch;
- switching away from a card that is still finishing a write hung that card, so after a
  write the driver reads once from the same card (which waits until it is ready) before
  switching;
- the driver checks block numbers against the last card it set up, so the bigger card is
  set up last.

Before the bus starts, the app sends CMD0 to both slots at once with both CS lines low. That
puts every card in SPI mode, so no card in SD mode is answering on the shared lines while the
other card is being set up.

## Install

The EEPROM is a 24C64 (8 KB). Its file area holds about 6 KB, so the app goes on as
`app.mpy` (about 5.4 KB; at most 5560 bytes fit). `tools/build.py` compiles it, with the driver's
private names shortened; `tools/build.py --test` runs the tests on that form.

```
tools/install.sh 1          # hexpansion in port 1; needs mpremote and mpy-cross
```

The script backs up the files on the EEPROM to `backups/`, swaps them for `app.mpy`, checks
the copy by sha256, and puts the backup back if anything fails. The EEPROM header (vendor
id, serial number) is not changed. Reset the badge afterwards.

## Tests

```
python3 tests/test_app.py
```

The test runs the app on the host against fake badge modules and a fake two-card bus that
copies the traps above. `tests/badge/write_test.py` runs on the badge (`badge dev run`):
it writes, reads back and removes files in `_dualsd_test` on the first mounted card.

Badge results (dev badge, port 1, 256 MB card in slot 2, 2026-12-22): SD 1-bit and SPI
both PASS, 5 files 100 B to 300 KB checked by sha256, also after Remove + Mount. 300 KB
write/read: SD 1-bit 0.98 s / 1.14 s, SPI 1.28 s / 1.55 s.

Two cards (16 GB SanDisk in slot 1 read-only, spare in slot 2), 2026-12-22:
- first file test (cards mounted by hot insert, before the LS5 read-back): FAIL, one wrong
  card 1 read and card 2's FAT damaged; card 1 checked afterwards on a PC (fsck, all 235
  files byte-equal): unharmed.
- after the LS5 read-back + switch order change: raw block test (400 mixed ops, 1-32
  blocks, card 2 writes) PASS twice, 0 LS5 retries; file test PASS 3 times.
- hot insert again (spare mounted, card 1 put in, Auto mount on, logged by
  `tests/badge/dualsd_debug.py`): restart and mounts as designed, 0 LS5 retries; file test
  PASS.
- the cause of the first failure is not proven. Since then: 1 hot-insert + 3 file tests +
  2 raw tests, all PASS.

`tests/badge/dualsd_debug.py` was a logger for those tests. It needs a hook that was taken out
of the driver to make room (last there in commit 869d4de).

Badge tests: `write_test.py` (one card), `raw_test.py` (block level, card 1 read only),
`two_card_test.py` (files; card 1 remounted read-only, `FORMAT2` formats card 2).

## Licence and changes

This is an alternative app/driver for [Dan Nixon's Dual SD Hexpansion](https://github.com/DanNixon/microsd-hexpansion). Dan designed the board and wrote its original firmware. The app is modelled on [Nathan Dumont's SD Hexpansion](https://github.com/hairymnstr/sdhexpansion) app. It is licensed under the CERN Open Hardware Licence Version 2 - Permissive (see [LICENSE.txt](LICENSE.txt)).

Modified by Brian Corteil, December 2026: adapted for the dual microSD hexpansion, with both card slots, card detect and SD 1-bit mode.
