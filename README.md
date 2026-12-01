# ugreen-headphone-control

Control **UGREEN HiTune Max5c** and **UGREEN Studio Pro** headphones from Linux & Windows: noise
cancelling, EQ, game mode, spatial sound, wind noise reduction, Hi-Res audio (LDAC), audio sharing,
ANC- and volume-button actions, voice prompts and Dual Link. No phone app needed.

Two programs:

- **`ugreen.py`**: command-line tool and protocol library (Python standard library only)
- **`ugreen_qt.py`**: Qt (PySide6) control panel with a system tray icon

The protocol was reverse-engineered from Bluetooth captures of the official UGREEN app.
This project is not affiliated with or endorsed by UGREEN.

<table align="center">
  <tr>
    <td align="center"><img src="assets/qt-control-panel-linux.png" alt="The Qt control panel on Linux (KDE Plasma): noise control, equaliser, features, ANC button actions, voice prompts and Dual Link devices" width="420"></td>
    <td align="center"><img src="assets/qt-control-panel-windows.png" alt="The same Qt control panel on Windows 11" width="330"></td>
  </tr>
  <tr>
    <td align="center">Linux (KDE Plasma)</td>
    <td align="center">Windows 11</td>
  </tr>
</table>

## Platforms

| Platform | Status |
|----------|--------|
| Linux (BlueZ) | Tested (Fedora, KDE Plasma) |
| Windows 11 | Tested with the HiTune Max5c: CLI, headphone auto-detection and the Qt app. Changing settings from inside the Qt app and live updates are not yet tested on Windows. Windows 10 is untested. |
| macOS | Not supported. Python has no classic-Bluetooth sockets on macOS. |

## Requirements

- Python 3.9+
- Headphones paired and connected to the PC
- Linux: BlueZ (`bluetoothctl`)
- For the Qt app: PySide6 (`sudo dnf install python3-pyside6`, `sudo apt install python3-pyside6.qtwidgets`,
  or `pip install PySide6`)

## Install

### Linux

```sh
git clone https://github.com/andrewandneil/ugreen-headphone-control.git
cd ugreen-headphone-control
ln -s "$PWD/ugreen.py" ~/.local/bin/ugreen
ln -s "$PWD/ugreen_qt.py" ~/.local/bin/ugreen-qt
cp ugreen-qt.desktop ~/.local/share/applications/   # app-menu launcher (optional)
```

### Windows

1. Install Python from [python.org](https://www.python.org/downloads/), then run `py -m pip install PySide6`.
2. Pair the headphones in *Settings → Bluetooth & devices*.
3. Download or clone this repository, open a terminal in its folder, and run:

```bat
py ugreen.py status
pythonw ugreen_qt.py
```

`pythonw` starts the Qt app without a console window. To start it at login, put a shortcut to
`pythonw.exe ugreen_qt.py --hidden` in your Startup folder (`Win+R`, then `shell:startup`).

### Choosing the headphones

The headphones are found automatically by looking for a paired device whose name starts with
"UGREEN". On Linux that uses `bluetoothctl`; on Windows it reads the list of paired devices from
the registry. To choose one yourself, use `--addr XX:XX:XX:XX:XX:XX` or set `UGREEN_ADDR`.

## Command line

```
ugreen status                                   # every setting at once
ugreen battery
ugreen anc off|ambient|gentle|general|ultra
ugreen eq classic|jazz|electronic|popular|classical|rock|bass|treble
ugreen game [on|off]                            # no argument: toggle
ugreen spatial [on|off]
ugreen wind [on|off]                            # wind noise reduction (Studio Pro)
ugreen share [on|off]                           # audio sharing with a second Studio Pro
ugreen duallink on|off                          # off disconnects the other device
ugreen hires on|off                             # Hi-Res audio / LDAC (turns Dual Link off)
ugreen button single|double|hold none|anc|game|spatial
ugreen vol-hold up|down none|next|previous      # Vol+/Vol- press and hold (Studio Pro)
ugreen voice english|chinese|tones
ugreen prompt-volume 1-15
ugreen devices                                  # devices connected via Dual Link
ugreen raw <cmd> [hex data]                     # send any command, e.g. `ugreen raw 04 00`
```

Example:

```
$ ugreen status
model:      UGREEN HiTune Max5c
battery:    90%
anc:        ultra
eq:         classic
game:       off
spatial:    off
dual link:  on
hi-res:     off
voice:      english
prompts:    volume 9/15
btn single: anc
btn double: none
btn hold:   game
```

## Qt app

```sh
ugreen-qt            # open the window
ugreen-qt --hidden   # start in the system tray (e.g. for autostart)
```

The window title shows the model name the headphones report over Bluetooth. Controls a model
doesn't have, such as the Studio Pro's wind noise reduction, audio sharing and volume-button
actions on the Max5c, are hidden.

The app shows every setting and updates straight away when you change something with the
headphone buttons or the phone app. The tray icon shows battery and ANC mode on hover. Its
right-click menu switches noise control, game mode and spatial sound. Closing the window
hides it to the tray. Quit from the tray menu.

The headphones accept only one control connection from a given PC, so close the Qt app
before using the CLI. The CLI tells you if the channel is busy.

## Notes and limitations

- **Dual Link off with two Android devices.** If two devices both have a classic-Bluetooth
  control session open (for example, this tool plus the official app on an Android phone),
  turning Dual Link off makes the headphones drop *both* devices, which then reconnect.
  This happens with the official app too, so it's a firmware issue. The iPhone app uses
  Bluetooth Low Energy and isn't affected.
- **Hi-Res audio and Dual Link are mutually exclusive.** Turning Hi-Res on switches Dual Link
  off (the other device is dropped), and the headphones ignore Dual Link on while Hi-Res is
  on. Changing Hi-Res makes the headphones reconnect. With PipeWire and `libldac` installed,
  the PC then uses LDAC at 96 kHz automatically.
- **Audio sharing** lets a second pair of Studio Pro headphones play the same audio. Turning it
  on from the phone app made the headphones drop their other connections, and Dual Link was off
  afterwards.
- Turning Dual Link off works by disconnecting the other device, the same way the official
  app does it, so it needs a second device to be connected.
- Tested with the HiTune Max5c and the Studio Pro, which use the same protocol. The Studio Pro
  adds wind noise reduction, audio sharing and press-and-hold actions for the volume buttons. Other UGREEN models built on the same Jieli chipset may work too,
  but the command values could differ.
- The model name comes from the Bluetooth device name. Both models report the same Bluetooth
  device ID (Jieli `05D6:000A`), so that can't tell them apart. The Studio Pro controls are shown
  when the status reply is long enough to include them, not based on the name.

## Protocol

Commands go over RFCOMM channel 1 (the headphones' Serial Port profile).

```
request:  aa bb cc <cmd> <len> <data…> <crc lo> <crc hi>
          crc = CRC-16/MODBUS (poly 0xA001, init 0xFFFF) over <cmd> <len> <data…>
reply:    dd ee ff <cmd> 01 <len> <data…> <2-byte checksum>
notice:   85 86 87 <3 bytes>
```

The headphones send replies to *every* connected device, and also push them unprompted when
a setting changes. A few changes are announced with a short *notice* frame instead. So far
only audio sharing does this: `85 86 87 02 0b <state>`.

| Cmd | Purpose | Data |
|-----|---------|------|
| `01` | device info | `00` (query). Max5c replies `00 05 07 00 00 00`, Studio Pro `00 02 05 00 00 00` (not decoded). |
| `04` | status | `00` (query), see the status layout below |
| `05` | EQ preset | `00` classic, `01` jazz, `02` electronic, `03` popular, `04` classical, `05` rock, `06` bass, `07` treble |
| `06` | Dual Link | on: `01`. Off: `00 <index> <address>` of the device to disconnect, using its index and address from `0d`. A bare `00` drops every link. |
| `08` | game mode | `00` / `01` |
| `09` | noise control | `a0` off, `a1` ultra, `b1` general, `c1` gentle, `a2` ambient |
| `0a` | ANC button actions | 8 bytes: `<single> <double> 00 <hold> 00 00 00 00`. Actions: `00` none, `08` ANC on/off/ambient, `07` game mode, `0b` spatial audio |
| `0b` | Hi-Res audio (LDAC) | `00` off / `01` on. Not a query: `0b 00` turns it off. The headphones reconnect after a change. |
| `0c` | voice prompts | `00` English, `01` Chinese, `02` tones only |
| `0d` | connected devices | `00` (query). One reply per device: `<total> <index> <name…> <address>`. The requester is always index 1. |
| `0f` | connection state | `00` (query). Reply is `01 02` with Dual Link off, `01 02 02 02` with it on (not fully decoded). |
| `11` | prompt volume | `01`–`0f` |
| `12` | spatial sound | `00` / `01` |
| `14` | Vol+ press-and-hold action | `00` none, `04` next track, `05` previous track (Studio Pro) |
| `15` | Vol− press-and-hold action | same values as `14` (Studio Pro) |
| `16` | audio sharing | `00` / `01` (Studio Pro). No reply: answered with the notice `85 86 87 02 0b <state>`, and nothing at all if the state doesn't change. |
| `17` | wind noise reduction | `00` / `01` (Studio Pro) |

Addresses are sent as 6 bytes in reverse order. For example, `AA:BB:CC:DD:EE:FF` is sent as `ff ee dd cc bb aa`.

Status reply (`04`) layout. The Max5c sends 22 bytes, the Studio Pro 30:

| Byte | Meaning |
|------|---------|
| 0 | battery % |
| 3 | noise control (`09` values) |
| 4 | EQ preset |
| 5 | Dual Link on/off |
| 6 | game mode |
| 7 | Hi-Res audio |
| 8–15 | ANC button actions (`0a` data) |
| 16 | voice prompts |
| 19 | prompt volume |
| 20 | spatial sound |
| 22 | Vol+ hold action (30-byte reply only) |
| 23 | Vol− hold action (30-byte reply only) |
| 24 | audio sharing (30-byte reply only) |
| 25 | wind noise reduction (30-byte reply only) |

## How it was reverse-engineered

The traffic was captured on Android with *Developer options → Bluetooth HCI snoop log* set to
**Enabled** (not "Filtered", which truncates the data) and pulled with `adb bugreport`. Each
setting was changed in the app one at a time. The capture showed the request format and which
bytes changed, and the checksum was identified by testing CRC-16 variants against the captured
frames. The meaning of each byte was then confirmed live from Linux by changing a setting and
comparing the status reply before and after.

## License

MIT
