"""Best-effort, additive import from this CM5's verified eMMC snapshot before NetworkManager starts."""
import configparser
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import uuid

from usb_recovery_wifi_merge import MAX_BYTES, NAMESPACE, PROFILES, Refused, inspect_profile, rewritten_uuid


def directory(root):
    p = Path(root)
    if not p.is_dir() or p.is_symlink():
        raise ValueError("Invalid snapshot root")
    for component in PROFILES.parts:
        p = p / component
        if not p.is_dir() or p.is_symlink():
            raise ValueError("Profile store unavailable")
    return p


def entries(root, strict):
    good = []
    skipped = 0
    total = 0
    folder = directory(root)
    for path in sorted(folder.iterdir()):
        if path.name.startswith(".") or path.name.endswith(("~", ".bak", ".orig", ".swp", ".rpmnew", ".rpmsave")):
            continue
        try:
            st = path.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or (os.name == "posix" and
                    (st.st_uid != 0 or st.st_mode & 0o077)) or st.st_size > MAX_BYTES:
                raise ValueError("Invalid profile")
            total += st.st_size
            if total > MAX_BYTES:
                raise ValueError("Too many profiles")
            raw = path.read_bytes()
            good.append((path.name, raw, inspect_profile(raw, preserving=strict)))
        except (OSError, Refused, ValueError):
            skipped += 1
    return good, skipped


def install_new(path, raw):
    # Never rename over any pre-existing USB profile, even a malformed one.
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".bmi30-boot-", delete=False) as out:
        name = out.name
        try:
            if os.name == "posix":
                os.fchmod(out.fileno(), 0o600)
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            out.close()
            os.unlink(name)
            raise
    try:
        os.link(name, path)
    finally:
        os.unlink(name)


def import_at_boot(live_root, own_settings):
    counts = dict(emmc_snapshot_available=bool(own_settings), usb_existing=0, emmc_added=0, emmc_existing=0,
                  emmc_skipped=0, usb_unreadable=0, import_failed=False)
    if not own_settings:
        return counts
    try:
        settings = Path(live_root) / "var/lib/bmi30-access/settings.json"
        try:
            prefs = json.loads(settings.read_text(encoding="utf-8"))
            names = prefs.get("forgotten_ssids", []) if isinstance(prefs, dict) else None
            if not isinstance(names, list) or not all(isinstance(s, str) for s in names):
                raise ValueError("Invalid local network preferences")
            forgotten = {name.encode() for name in names}
        except FileNotFoundError:
            forgotten = set()
        local, counts["usb_unreadable"] = entries(live_root, strict=False)
        if counts["usb_unreadable"]:
            # Its network/UUID may overlap an incoming entry. Leave the USB store untouched.
            counts["import_failed"] = True
            return counts
        present = {info.ssid for _, _, info in local if info.ssid}
        counts["usb_existing"] = sum(bool(info.ssid) for _, _, info in local)
        used = {info.uid for _, _, info in local if info.uid}
        incoming, counts["emmc_skipped"] = entries(own_settings, strict=True)
        store = directory(live_root)
        for name, raw, info in incoming:
            if not info.ssid:
                continue
            if info.ssid in forgotten:
                counts["emmc_skipped"] += 1
                continue
            if info.ssid in present:
                counts["emmc_existing"] += 1
                continue
            uid = info.uid
            if uid in used:
                index = 0
                while uid in used:
                    uid = str(uuid.uuid5(NAMESPACE, info.uid + ":" + info.ssid.hex() + ":" + str(index)))
                    index += 1
                raw = rewritten_uuid(raw, info.uid, uid)
            destination = store / name
            if os.path.lexists(destination):
                destination = store / ("bmi30-station-" + uid + ".nmconnection")
            try:
                install_new(destination, raw)
            except FileExistsError:
                counts["emmc_skipped"] += 1
                continue
            used.add(uid)
            present.add(info.ssid)
            counts["emmc_added"] += 1
        if os.name == "posix" and counts["emmc_added"]:
            fd = os.open(store, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    except (OSError, Refused, ValueError):
        counts["import_failed"] = True
    return counts


def update_personalized_ap(profiles, ap, actual, hostname, atomic):
    """Keep unrelated STA/AP keyfiles and malformed operator files byte-for-byte."""
    for path in profiles.iterdir():
        if path.is_symlink() or not path.is_file():
            continue
        try:
            parser = configparser.ConfigParser(interpolation=None)
            parser.read_string(path.read_text())
            wifi = "wifi" if "wifi" in parser else "802-11-wireless"
            mode = parser.get(wifi, "mode", fallback="infrastructure")
            ssid = parser.get(wifi, "ssid", fallback="").upper()
            managed = (mode == "ap" and (re.fullmatch(r"BMI30-[A-F0-9]{9}(?:[A-F0-9]{7})?", ssid)
                       or (ssid == "BMI30-EMERGENCY" and path.name == "bmi30-emergency-hotspot.nmconnection"))
                       and parser.get("connection", "interface-name", fallback="") in ("wlan0", "wlan0ap")
                       and parser.get("ipv4", "method", fallback="") == "shared")
            obsolete = (path.name == "bmi30-recovery-via-source.nmconnection" and mode == "infrastructure"
                        and ssid in (hostname(actual), "BMI30-" + actual.upper()))
            if managed or obsolete:
                path.unlink()
        except (OSError, UnicodeError, configparser.Error):
            continue
    # A user file can already have the traditional filename.
    path = profiles / "bmi30-emergency-hotspot.nmconnection"
    index = 0
    while os.path.lexists(path):
        index += 1
        path = profiles / f"bmi30-emergency-hotspot-{index}.nmconnection"
    atomic(path, ap.encode(), 0o600)
