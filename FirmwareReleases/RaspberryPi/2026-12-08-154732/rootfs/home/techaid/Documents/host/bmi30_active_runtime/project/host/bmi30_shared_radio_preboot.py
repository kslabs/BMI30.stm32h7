"""Use a common 5 GHz channel width on the BCM43455 when it provides a hotspot."""
import errno
import json
import os
from pathlib import Path
import re
import struct
import subprocess


AP = "wlan0ap"
STA = "wlan0"
LAYOUT = Path("/run/bmi30-radio-layout/status.json")
SETTINGS = Path("/home/techaid/Documents/host/bmi30_config.json")


def command(*args):
    return subprocess.check_output(args, timeout=4, text=True, env={**os.environ, "LC_ALL": "C"}).strip()


def in_use(interface):
    base = Path("/sys/class/net") / interface
    flags = int((base / "flags").read_text().strip(), 16)
    if flags & 0x10000:  # IFF_LOWER_UP
        return True
    try:
        return (base / "carrier").read_text().strip() != "0"
    except OSError as exc:
        if exc.errno == errno.EINVAL and not flags & 1:
            return False
        raise


def radio_request(op, body, size, writing):
    header = struct.pack("<IiIII", op, size, 20, int(writing), 0x14E46C77)
    reply = subprocess.run(["iw", "dev", AP, "vendor", "recvbin", "0x001018", "0x1", "-"],
                           input=header + body, capture_output=True, check=True, timeout=5).stdout
    if writing:
        return  # The caller always reads the accepted value back independently.
    attrs = {}
    offset = 0
    while offset < len(reply):
        length, key = struct.unpack_from("<HH", reply, offset)
        if length < 4 or length > len(reply) - offset or key in attrs:
            raise ValueError("Unknown radio capability reply")
        attrs[key] = reply[offset+4:offset+length]
        offset += (length + 3) & ~3
    if attrs.keys() != {1, 2} or attrs[1] != struct.pack("<H", size) or len(attrs[2]) != size:
        raise ValueError("Incomplete radio capability reply")
    return struct.unpack_from("<I", attrs[2])[0]


def bandwidth(band, value=None):
    # brcmfmac's vendor reply holds NL attributes (u16 length, binary payload).
    if band not in (1, 2) or value is not None and (band != 1 or value not in (1, 7)):
        raise ValueError("Invalid bandwidth setting")
    body = b"bw_cap\0" + struct.pack("<I", band)
    if value is None:
        return radio_request(262, body, 32, False)
    body += struct.pack("<I", value)
    return radio_request(263, body, len(body), True)


def radio_up():
    return radio_request(162, b"", 4, False)


def power(up):
    radio_request(2 if up else 3, struct.pack("<I", 1), 4, True)


def roles():
    signatures = []
    for name in (AP, STA):
        info = command("iw", "dev", name, "info")
        signature = tuple(re.search(r"^\s*" + key + r" (\S+)\s*$", info, re.M)
                          for key in ("wiphy", "ifindex", "wdev", "addr", "type"))
        if not all(signature):
            raise ValueError("Incomplete Wi-Fi interface identity")
        signatures.append(tuple(m[1] for m in signature))
    return tuple(signatures)


def eligible():
    if (not LAYOUT.is_file() or
            command("systemctl", "show", "-p", "ActiveState", "--value", "NetworkManager.service") != "inactive"):
        return False
    layout = json.loads(LAYOUT.read_bytes())
    if layout.get("ok") is not True or layout.get("layout") != "primary-AP-virtual-STA":
        return False
    if json.loads(SETTINGS.read_bytes()).get("channel_permissions", {}).get("hotspot", True) is not True:
        return False
    fw = command("ethtool", "-i", AP).splitlines()
    if ("driver: brcmfmac" not in fw or not any("7.45.16.144" in row for row in fw)
            or not any("01-b677b91b" in row for row in fw)):
        return False
    ap, sta = roles()
    return (ap[0] == sta[0] and ap[2] == "0x1" and sta[2] != ap[2] and ap[4] == "AP" and sta[4] == "managed"
            and not in_use(AP) and not in_use(STA) and not command("iw", "dev", AP, "station", "dump")
            and command("iw", "dev", STA, "link") == "Not connected.")


def configure(value):
    try:
        power(False)
        if radio_up() != 0:
            raise RuntimeError("Radio did not enter standby")
        bandwidth(1, value)
    finally:
        # A command acknowledgement can be lost after the firmware applies it.
        for attempt in range(2):
            try:
                power(True)
                if radio_up() == 1:
                    break
            except (OSError, subprocess.SubprocessError):
                if attempt:
                    raise
        else:
            raise RuntimeError("Radio did not return from standby")


def prepare():
    if not eligible() or bandwidth(2) != 1 or bandwidth(1) != 7 or radio_up() != 1:
        return False
    before = roles()
    try:
        configure(1)
        if roles() != before or bandwidth(1) != 1 or bandwidth(2) != 1:
            raise RuntimeError("Shared radio readback changed after initialization")
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, struct.error):
        if bandwidth(1) == 1:
            configure(7)
            if bandwidth(1) != 7:
                raise RuntimeError("Could not restore the radio bandwidth")
        raise
    return True


if __name__ == "__main__":
    if prepare():
        print("[HOTSPOT] Prepared shared 5 GHz radio at 20 MHz", flush=True)
