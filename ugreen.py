#!/usr/bin/env python3
"""Control UGREEN headphones (HiTune Max5c, Studio Pro) from Linux & Windows over RFCOMM.

Protocol reverse-engineered from Android HCI snoop logs of the UGREEN app:
  request:  aa bb cc <cmd> <len> <data...> <crc16 lo> <crc16 hi>
            crc = CRC-16/MODBUS over <cmd> <len> <data...>
  reply:    dd ee ff <cmd> 01 <len> <data...> <crc16, 2 bytes>
  notice:   85 86 87 <3 bytes>   (e.g. 02 0b <state> after an audio sharing change)
The headphones also push reply-format frames to every connected device
whenever a setting changes.
"""
import argparse
import os
import select
import re
import socket
import subprocess
import sys
import time

NAME_PREFIX = "UGREEN"
CHANNEL = 1
REPLY_HEADER = b"\xdd\xee\xff"
NOTICE_HEADER = b"\x85\x86\x87"   # short notification frames: header + 3 bytes
NOTICE = 0x85                       # pseudo command number for notices in poll()/read_reply()

CMD_INFO = 0x01
CMD_STATUS = 0x04
CMD_EQ = 0x05
CMD_DUALLINK = 0x06    # on:  01
                       # off: 00 <index> <addr rev>  -- index/addr of the OTHER device (from cmd 0d),
                       #      which gets disconnected. A bare 00 makes the headset drop every link.
CMD_GAME = 0x08
CMD_ANC = 0x09
CMD_BUTTONS = 0x0A     # 8 bytes: single, double, ?, hold, 00 00 00 00
CMD_HIRES = 0x0B       # Hi-Res audio (LDAC): 00 off / 01 on. NOT a query: 0b 00 turns it off.
                       # Headset reconnects after a change; on forces Dual Link off.
CMD_VOICE = 0x0C
CMD_DEVICES = 0x0D
CMD_PROMPT_VOLUME = 0x11
CMD_SPATIAL = 0x12
CMD_VOL_UP_HOLD = 0x14   # Vol+ press-and-hold action (VOL_ACTIONS; Studio Pro)
CMD_VOL_DOWN_HOLD = 0x15 # Vol- press-and-hold action
CMD_SHARING = 0x16      # audio sharing 00/01 (Studio Pro); answered by a notice, not a reply
CMD_WIND = 0x17         # wind noise reduction 00/01 (Studio Pro; not on the Max5c)

ANC = {"off": 0xA0, "ultra": 0xA1, "general": 0xB1, "gentle": 0xC1, "ambient": 0xA2}
EQ = {"classic": 0x00, "jazz": 0x01, "electronic": 0x02, "popular": 0x03,
      "classical": 0x04, "rock": 0x05, "bass": 0x06, "treble": 0x07}
VOICE = {"english": 0x00, "chinese": 0x01, "tones": 0x02}   # tones = beeps instead of spoken prompts
BUTTON_ACTIONS = {"none": 0x00, "anc": 0x08, "game": 0x07, "spatial": 0x0B}
VOL_ACTIONS = {"none": 0x00, "next": 0x04, "previous": 0x05}
VOL_BUTTONS = {"up": CMD_VOL_UP_HOLD, "down": CMD_VOL_DOWN_HOLD}
BUTTON_SLOTS = {"single": 0, "double": 1, "hold": 3}   # offsets inside the 0a payload
TOGGLES = {"game": CMD_GAME, "spatial": CMD_SPATIAL, "wind": CMD_WIND}

# Status reply (cmd 04) layout, all confirmed by changing the setting and diffing:
#   0 battery %   3 ANC   4 EQ   5 dual link   6 game   7 hi-res
#   8..15 button payload   16 voice prompt   19 prompt volume   20 spatial
# Only in the longer 30-byte reply (e.g. Studio Pro):
#   22 Vol+ hold action   23 Vol- hold action   24 audio sharing   25 wind noise reduction
ST_BATTERY, ST_ANC, ST_EQ, ST_DUALLINK, ST_GAME, ST_HIRES = 0, 3, 4, 5, 6, 7
ST_BUTTONS, ST_VOICE, ST_PROMPT_VOLUME, ST_SPATIAL = 8, 16, 19, 20
ST_VOL_HOLD = {"up": 22, "down": 23}
ST_SHARING, ST_WIND = 24, 25


def crc16_modbus(data: bytes) -> int:
    c = 0xFFFF
    for b in data:
        c ^= b
        for _ in range(8):
            c = (c >> 1) ^ 0xA001 if c & 1 else c >> 1
    return c


def frame(cmd: int, data=0) -> bytes:
    if isinstance(data, int):
        data = bytes([data])
    body = bytes([cmd, len(data)]) + bytes(data)
    return b"\xaa\xbb\xcc" + body + crc16_modbus(body).to_bytes(2, "little")


BUSY_ERRNOS = {16, 10048}   # EBUSY on Linux, WSAEADDRINUSE on Windows

WIN_BT_DEVICES = r"SYSTEM\CurrentControlSet\Services\BTHPORT\Parameters\Devices"


def find_device() -> tuple:
    """(address, name) of a paired UGREEN device."""
    if sys.platform == "win32":
        return _find_device_windows()
    return _find_device_bluez()


def find_addr() -> str:
    """Bluetooth address of a paired UGREEN device."""
    return find_device()[0]


def device_name(addr: str) -> str:
    """Name the headphones report over Bluetooth (e.g. "UGREEN Studio Pro"), or "" if unknown."""
    try:
        if sys.platform == "win32":
            import winreg
            key = WIN_BT_DEVICES + "\\" + addr.replace(":", "").lower()
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as k:
                return _decode_win_name(winreg.QueryValueEx(k, "Name")[0])
        out = subprocess.run(["bluetoothctl", "info", addr], capture_output=True,
                             text=True, timeout=5).stdout
        m = re.search(r"^\s*Name: (.+)$", _strip_ansi(out), re.M)
        return m.group(1).strip() if m else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)   # newer bluetoothctl colours some lines


def _decode_win_name(raw) -> str:
    if isinstance(raw, bytes):
        return raw.split(b"\0", 1)[0].decode("utf-8", "replace")
    return str(raw)


def _find_device_windows() -> tuple:
    """Read paired devices from the registry: one subkey per device, named by its
    address (12 hex digits), with the device name in a binary "Name" value."""
    import winreg
    try:
        devices = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, WIN_BT_DEVICES)
    except OSError as e:
        raise UgreenError(f"Could not read paired Bluetooth devices from the registry: {e}\n"
                          "Pass --addr or set UGREEN_ADDR.") from e
    with devices:
        i = 0
        while True:
            try:
                sub = winreg.EnumKey(devices, i)
            except OSError:
                break
            i += 1
            if not re.fullmatch(r"[0-9a-fA-F]{12}", sub):
                continue
            try:
                with winreg.OpenKey(devices, sub) as k:
                    name = _decode_win_name(winreg.QueryValueEx(k, "Name")[0])
            except OSError:
                continue
            if name.upper().startswith(NAME_PREFIX):
                return ":".join(sub[j:j + 2] for j in range(0, 12, 2)).upper(), name
    raise UgreenError("No paired UGREEN headphones found. Pair them in Windows Bluetooth "
                      "settings first, or pass --addr / set UGREEN_ADDR.")


def _find_device_bluez() -> tuple:
    """Bluetooth address of a paired UGREEN device (a connected one if possible)."""
    found = []
    for which in ("Connected", "Paired"):
        try:
            out = subprocess.run(["bluetoothctl", "devices", which], capture_output=True,
                                 text=True, timeout=5).stdout
        except (OSError, subprocess.TimeoutExpired) as e:
            raise UgreenError(f"Could not run bluetoothctl: {e}") from e
        found = re.findall(rf"^\s*Device ([0-9A-F:]{{17}}) ({NAME_PREFIX}.*?)\s*$",
                           _strip_ansi(out), re.M | re.I)
        if found:
            return found[0]
    raise UgreenError("No paired UGREEN headphones found. Pair them first, "
                      "or pass --addr / set UGREEN_ADDR.")


def name_of(table, value):
    return next((k for k, v in table.items() if v == value), f"0x{value:02x}")


class UgreenError(Exception):
    pass


class Headphones:
    def __init__(self, addr: str = None, timeout: float = 3.0):
        if addr:
            name = device_name(addr)
        else:
            addr, name = find_device()
        self.addr = addr
        self.name = name or "UGREEN headphones"
        self.sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
        self.sock.settimeout(timeout)
        try:
            self.sock.connect((addr, CHANNEL))
        except OSError as e:
            self.sock.close()
            if e.errno in BUSY_ERRNOS or getattr(e, "winerror", None) in BUSY_ERRNOS:
                raise UgreenError("Control channel is busy: another program (probably the UGREEN "
                                  "Qt app) is connected. Quit it from the tray first.") from e
            raise UgreenError(f"Could not open control channel to {addr}: {e}\n"
                              "Are the headphones connected to this PC?") from e
        self.buf = b""
        self.timeout = timeout
        self.pushed = []   # frames received that weren't the reply we were waiting for

    def close(self):
        self.sock.close()

    def fileno(self):
        return self.sock.fileno()

    def _frames(self):
        """Yield (cmd, data) for every complete frame in the buffer. Notices are
        yielded as (NOTICE, <3 bytes>)."""
        while True:
            found = [i for i in (self.buf.find(REPLY_HEADER), self.buf.find(NOTICE_HEADER)) if i >= 0]
            if not found:
                self.buf = self.buf[-2:]
                return
            self.buf = self.buf[min(found):]
            if len(self.buf) < 6:
                return
            if self.buf.startswith(NOTICE_HEADER):
                data, self.buf = self.buf[3:6], self.buf[6:]
                yield NOTICE, data
                continue
            total = 6 + self.buf[5] + 2
            if len(self.buf) < total:
                return
            cmd, data = self.buf[3], self.buf[6:total - 2]
            self.buf = self.buf[total:]
            yield cmd, data

    def _recv(self, wait: float) -> bool:
        r, _, _ = select.select([self.sock], [], [], max(0.0, wait))
        if not r:
            return False
        try:
            chunk = self.sock.recv(1024)
        except OSError as e:
            raise UgreenError(f"Connection lost: {e}") from e
        if not chunk:
            raise UgreenError("Connection closed by headphones")
        self.buf += chunk
        return True

    def request(self, cmd: int, data=0) -> bytes:
        try:
            self.sock.sendall(frame(cmd, data))
        except OSError as e:
            raise UgreenError(f"Connection lost: {e}") from e
        return self.read_reply(cmd)

    def read_reply(self, cmd: int) -> bytes:
        deadline = time.monotonic() + self.timeout
        while True:
            for c, data in self._frames():
                if c == cmd:
                    return data
                self.pushed.append((c, data))
            if time.monotonic() >= deadline:
                raise UgreenError(f"No reply to command 0x{cmd:02x}")
            self._recv(deadline - time.monotonic())

    def poll(self) -> list:
        """Non-blocking: return [(cmd, data)] pushed by the headphones since last call."""
        while self._recv(0):
            pass
        self.pushed.extend(self._frames())
        out, self.pushed = self.pushed, []
        return out

    def status(self) -> dict:
        s = self.request(CMD_STATUS)
        b = s[ST_BUTTONS:ST_BUTTONS + 8]
        return {
            "battery": s[ST_BATTERY],
            "anc": name_of(ANC, s[ST_ANC]),
            "eq": name_of(EQ, s[ST_EQ]),
            "game": bool(s[ST_GAME]),
            "spatial": bool(s[ST_SPATIAL]),
            "wind": bool(s[ST_WIND]) if len(s) > ST_WIND else None,   # None: not supported
            "sharing": bool(s[ST_SHARING]) if len(s) > ST_SHARING else None,
            "duallink": bool(s[ST_DUALLINK]),
            "hires": bool(s[ST_HIRES]),
            "voice": name_of(VOICE, s[ST_VOICE]),
            "prompt_volume": s[ST_PROMPT_VOLUME],
            "buttons": {slot: name_of(BUTTON_ACTIONS, b[i]) for slot, i in BUTTON_SLOTS.items()},
            "buttons_raw": bytes(b),
            "vol_hold": ({k: name_of(VOL_ACTIONS, s[i]) for k, i in ST_VOL_HOLD.items()}
                         if len(s) > max(ST_VOL_HOLD.values()) else None),
            "raw": s,
            "model": self.name,
        }

    def set_button(self, slot: str, action: str, current: bytes = None) -> None:
        payload = bytearray(current if current is not None else self.status()["buttons_raw"])
        payload[BUTTON_SLOTS[slot]] = BUTTON_ACTIONS[action]
        self.request(CMD_BUTTONS, bytes(payload))

    def devices(self) -> list:
        """[(index, name, address)] for each connected device; index 1 is always us."""
        self.poll()   # discard stale pushed frames so they don't mix with the reply
        d = self.request(CMD_DEVICES)
        entries = {d[1]: d}
        while len(entries) < d[0]:
            e = self.read_reply(CMD_DEVICES)
            entries[e[1]] = e
        out = []
        for i, e in sorted(entries.items()):
            mac = ":".join(f"{x:02X}" for x in reversed(e[-6:]))
            out.append((i, e[2:-6].decode("utf-8", "replace"), mac))
        return out

    def duallink_on(self) -> None:
        if self.status()["hires"]:
            raise UgreenError("Hi-Res audio is on, and the headphones ignore Dual Link while it is. "
                              "Turn Hi-Res off first (`ugreen hires off`).")
        self.request(CMD_DUALLINK, 1)

    def set_hires(self, on: bool) -> None:
        """Change Hi-Res audio. The headphones reconnect afterwards, so this closes the channel."""
        self.request(CMD_HIRES, 1 if on else 0)
        self.close()

    def set_sharing(self, on: bool) -> None:
        """Audio sharing (two Studio Pro headphones playing from one phone). The headphones
        answer with a notice instead of a reply, and send nothing if already in that state."""
        try:
            self.sock.sendall(frame(CMD_SHARING, 1 if on else 0))
        except OSError as e:
            raise UgreenError(f"Connection lost: {e}") from e
        try:
            self.read_reply(NOTICE)
        except UgreenError:
            pass   # no notice: it was already on/off

    def duallink_off(self) -> str:
        """Turn Dual Link off by disconnecting the other device. Returns its name."""
        others = [d for d in self.devices() if d[0] != 1]
        if not others:
            raise UgreenError("Only one device is connected; turning Dual Link off "
                              "without a second device isn't supported yet.")
        idx, name, mac = others[0]
        addr = bytes(reversed(bytes.fromhex(mac.replace(":", ""))))
        self.request(CMD_DUALLINK, bytes([0x00, idx]) + addr)
        return name


def show_status(hp):
    st = hp.status()
    rows = [
        ("model", st["model"]),
        ("battery", f"{st['battery']}%"),
        ("anc", st["anc"]),
        ("eq", st["eq"]),
        ("game", "on" if st["game"] else "off"),
        ("spatial", "on" if st["spatial"] else "off"),
    ]
    if st["wind"] is not None:
        rows.append(("wind", "on" if st["wind"] else "off"))
    if st["sharing"] is not None:
        rows.append(("sharing", "on" if st["sharing"] else "off"))
    rows += [
        ("dual link", "on" if st["duallink"] else "off"),
        ("hi-res", "on (LDAC)" if st["hires"] else "off"),
        ("voice", st["voice"]),
        ("prompts", f"volume {st['prompt_volume']}/15"),
    ]
    rows += [(f"btn {slot}", act) for slot, act in st["buttons"].items()]
    if st["vol_hold"] is not None:
        rows += [(f"vol{'+' if k == 'up' else '-'} hold", act) for k, act in st["vol_hold"].items()]
    for k, v in rows:
        print(f"{k + ':':<12}{v}")
    if os.environ.get("UGREEN_DEBUG"):
        print(f"raw status: {st['raw'].hex(' ')}")


def main():
    p = argparse.ArgumentParser(prog="ugreen", description="Control UGREEN headphones")
    p.add_argument("--addr", default=os.environ.get("UGREEN_ADDR"),
                   help="Bluetooth address (default: auto-detect a paired UGREEN device)")
    sub = p.add_subparsers(dest="action", required=True)
    sub.add_parser("status", help="show all settings")
    sub.add_parser("battery", help="battery percentage")
    sub.add_parser("anc", help="set noise control mode").add_argument("mode", choices=list(ANC))
    sub.add_parser("eq", help="set EQ preset").add_argument("preset", choices=list(EQ))
    for name, what in (("game", "game mode"), ("spatial", "spatial sound"),
                       ("wind", "wind noise reduction (Studio Pro)")):
        sub.add_parser(name, help=f"turn {what} on or off (no argument: toggle)") \
           .add_argument("state", nargs="?", choices=["on", "off"])
    b = sub.add_parser("button", help="set ANC button action, e.g. 'button double game'")
    b.add_argument("slot", choices=list(BUTTON_SLOTS))
    b.add_argument("what", choices=list(BUTTON_ACTIONS))
    sub.add_parser("share", help="audio sharing with a second pair of Studio Pro headphones "
                                 "(on turns Dual Link off; no argument: toggle)") \
       .add_argument("state", nargs="?", choices=["on", "off"])
    vh = sub.add_parser("vol-hold", help="Vol+/Vol- press-and-hold action (Studio Pro)")
    vh.add_argument("button", choices=list(VOL_BUTTONS))
    vh.add_argument("what", choices=list(VOL_ACTIONS))
    sub.add_parser("voice", help="voice prompt language").add_argument("lang", choices=list(VOICE))
    v = sub.add_parser("prompt-volume", help="voice prompt volume 1-15")
    v.add_argument("level", type=int, choices=range(1, 16), metavar="1-15")
    sub.add_parser("hires", help="Hi-Res audio/LDAC (on turns Dual Link off; headphones reconnect)") \
       .add_argument("state", choices=["on", "off"])
    sub.add_parser("duallink", help="Dual Link on, or off (disconnects the other device)") \
       .add_argument("state", choices=["on", "off"])
    sub.add_parser("devices", help="devices connected via Dual Link")
    r = sub.add_parser("raw", help="send a raw command, e.g. 'raw 04 00' or 'raw 0a 08000007...'")
    r.add_argument("cmd")
    r.add_argument("data", nargs="?", default="00", help="hex bytes")
    args = p.parse_args()

    try:
        hp = Headphones(args.addr)
    except UgreenError as e:
        sys.exit(str(e))
    try:
        a = args.action
        if a == "status":
            show_status(hp)
        elif a == "battery":
            print(f"{hp.status()['battery']}%")
        elif a == "anc":
            hp.request(CMD_ANC, ANC[args.mode])
            print(f"anc: {args.mode}")
        elif a == "eq":
            hp.request(CMD_EQ, EQ[args.preset])
            print(f"eq: {args.preset}")
        elif a in TOGGLES:
            state = args.state
            if a == "wind" or state is None:
                current = hp.status()[a]
                if current is None:
                    sys.exit(f"{hp.name} doesn't have wind noise reduction.")
                if state is None:
                    state = "off" if current else "on"
            hp.request(TOGGLES[a], 1 if state == "on" else 0)
            print(f"{a}: {state}")
        elif a == "hires":
            on = args.state == "on"
            hp.set_hires(on)
            print(f"hi-res: {args.state}" + (" (Dual Link turned off)" if on else "")
                  + " - headphones are reconnecting")
        elif a == "duallink":
            if args.state == "on":
                hp.duallink_on()
                print("dual link: on")
            else:
                print(f"dual link: off (disconnected {hp.duallink_off()})")
        elif a == "button":
            hp.set_button(args.slot, args.what)
            print(f"button {args.slot}: {args.what}")
        elif a == "share":
            current = hp.status()["sharing"]
            if current is None:
                sys.exit(f"{hp.name} doesn't have audio sharing.")
            on = (not current) if args.state is None else args.state == "on"
            hp.set_sharing(on)
            print(f"audio sharing: {'on' if on else 'off'}"
                  + (" - pair the second headphones now (Dual Link is off)" if on else ""))
        elif a == "vol-hold":
            if hp.status()["vol_hold"] is None:
                sys.exit(f"{hp.name} doesn't have configurable volume buttons.")
            hp.request(VOL_BUTTONS[args.button], VOL_ACTIONS[args.what])
            print(f"vol {args.button} hold: {args.what}")
        elif a == "voice":
            hp.request(CMD_VOICE, VOICE[args.lang])
            print(f"voice: {args.lang}")
        elif a == "prompt-volume":
            hp.request(CMD_PROMPT_VOLUME, args.level)
            print(f"prompt volume: {args.level}")
        elif a == "devices":
            for i, name, mac in hp.devices():
                print(f"{i}. {name}  {mac}")
        elif a == "raw":
            print(hp.request(int(args.cmd, 16), bytes.fromhex(args.data)).hex(" "))
    except UgreenError as e:
        sys.exit(str(e))
    finally:
        hp.close()


if __name__ == "__main__":
    main()
