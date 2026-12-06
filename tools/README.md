# Air75 V2 tools

## Web UI

<https://dmytro-yevs.github.io/nuphy-air75v2-qmk/> (source: `webui/index.html`). Chrome or Edge, keyboard on a cable.
Keymap, Mac/Win switch link, device names, lighting, macros, backup/restore. English and Ukrainian.

## `air75v2_flash.py` — flashing on Windows

```
python tools/air75v2_flash.py nuphy_air75_v2_ansi_via.bin --wait
```

Then put the keyboard in the bootloader: **Fn+P** with the VIA keymap, or, if it has no working
firmware, unplug it, hold the small button under the **Caps Lock** keycap and plug it back in.

The tool reads what is already in flash, erases and writes only the pages that differ, reads
everything back and compares it with the file, and only then starts the firmware. If it stops
(exit code 3), replug with the Caps Lock button and run the same command again: it resumes.

Needs Python 3.8+ and the WinUSB driver for `0483:DF11` (QMK Toolbox → Tools → Install Drivers).
On macOS and Linux use `dfu-util -a 0 -d 0483:df11 -s 0x08000000:leave -D firmware.bin`.

Make a backup in the web UI before flashing: new firmware resets the keymap and macros.

### Why not dfu-util on Windows

On a Windows 11 PC with an Intel 700-series xHCI controller the STM32F072 ROM bootloader
kept reporting `dfuDNBUSY` after an erase or write command. It carried the command out only
on some `DFU_GETSTATUS` polls: 3 to 1744 polls per 2 KB page were measured. dfu-util 0.11
could sit on one page for minutes, and stopping it left the bootloader stuck until the
keyboard was replugged. ST's forum reports the same F072 DFU behaviour on Windows, with
a USB 2.0 hub as a workaround. This tool polls at random intervals, retries refused
requests and never needs the hub.

`test_air75v2_flash.py` runs the tool against a simulated bootloader with that behaviour
(blank chip, old firmware, resume after an interrupted page, a bootloader that never
finishes, verify-only).
