"""Preserve an identified destination's NetworkManager station profiles across a system copy."""
import configparser
from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
import tempfile
import uuid

try:
    from usb_recovery_common import Refused
except ModuleNotFoundError as error:
    if error.name != "usb_recovery_common":
        raise
    class Refused(RuntimeError):
        pass


PROFILES = Path("etc/NetworkManager/system-connections")
MAX_BYTES = 64 * 1024 * 1024  # Same limit as the stock recovery settings snapshot.
NAMESPACE = uuid.UUID("ccba54aa-4dda-41ca-9abc-62c21e60bb71")


def need(condition, reason):
    if not condition:
        raise Refused(reason)


def group(config, short, long):
    need(not (config.has_section(short) and config.has_section(long)), "Ambiguous Wi-Fi keyfile sections.")
    return config[short] if short in config else config[long] if long in config else {}


def octets(value):
    if re.fullmatch(r"(?:[0-9]{1,3};)+[0-9]{0,3}", value):
        try:
            return bytes(int(v) for v in value.rstrip(";").split(";"))
        except ValueError:
            raise Refused("Invalid byte sequence in Wi-Fi keyfile.") from None
    escapes = {"s": " ", "t": "\t", "n": "\n", "r": "\r", "\\": "\\", ";": ";"}
    def unescape(match):
        need(match[1] in escapes, "Unrecognized Wi-Fi keyfile escape.")
        return escapes[match[1]]
    return re.sub(r"\\(.)", unescape, value).encode()


@dataclass(frozen=True)
class Profile:
    uid: str
    ssid: bytes = b""
    security: str = ""
    bssid: str = ""
    identity: bytes = b""

    def overlaps(self, other):
        return (self.ssid == other.ssid and self.security == other.security
                and (not self.bssid or not other.bssid or self.bssid == other.bssid)
                and (not self.identity or not other.identity or self.identity == other.identity))


def portable_secrets(security, enterprise, method):
    for section in (security, enterprise):
        for key, value in section.items():
            if key.endswith("-flags"):
                need(value.strip() in {"0", "4"}, "Wi-Fi credentials require an external secret agent.")
    if method in {"wpa-psk", "sae"}:
        need(security.get("psk"), "A protected Wi-Fi profile has no stored password.")
    if method == "none":
        need(any(security.get(f"wep-key{i}") for i in range(4)), "A WEP profile has no stored key.")
    if method in {"wpa-eap", "wpa-eap-suite-b-192", "ieee8021x"} or enterprise:
        # A bare keyfile cannot guarantee the presence of custom CA stores,
        # certificates, tokens, PAC files or user keyrings after re-imaging.
        eap = set(enterprise.get("eap", "").lower().strip(";").split(";"))
        supported = {"peap", "ttls", "pwd", "md5", "leap", "fast"}
        external = any(value and (key.endswith(("-cert", "-path", "-private-key", "pac-file"))
                                  or key in {"private-key", "pin"}) for key, value in enterprise.items())
        external |= enterprise.get("system-ca-certs", "false").lower() not in {"false", "0", "no"}
        need(eap <= supported and not external and (enterprise.get("password") or enterprise.get("password-raw")),
             "Enterprise Wi-Fi needs a self-contained keyfile; an external credential or certificate must be backed up first.")


def inspect_profile(data, preserving=False):
    cfg = configparser.ConfigParser(interpolation=None, delimiters=("=",), strict=True, empty_lines_in_values=False)
    cfg.optionxform = str
    try:
        cfg.read_string(data.decode("utf-8"))
    except (UnicodeError, configparser.Error):
        raise Refused("Cannot parse a NetworkManager keyfile without losing settings.") from None
    need("connection" in cfg and not cfg.defaults(), "Unrecognized NetworkManager keyfile.")
    conn = cfg["connection"]
    uid = conn.get("uuid", "")
    if uid:
        try:
            uid = str(uuid.UUID(uid))
        except ValueError:
            raise Refused("Invalid NetworkManager profile UUID.") from None
    wifi = group(cfg, "wifi", "802-11-wireless")
    if conn.get("type") not in {"wifi", "802-11-wireless"} and not wifi:
        return Profile(uid)
    need(wifi and conn.get("type", "wifi") in {"wifi", "802-11-wireless"}, "Invalid Wi-Fi connection type.")
    ssid = octets(wifi.get("ssid", ""))
    need(0 < len(ssid) <= 32, "Invalid Wi-Fi SSID in keyfile.")
    mode = wifi.get("mode", "infrastructure")
    if mode != "infrastructure":
        # Only the standard BMI30 shared AP belongs to the identity/adoption
        # service. Arbitrary access points cannot silently disappear in a copy.
        managed_ap = (mode == "ap" and re.fullmatch(br"BMI30-[A-Fa-f0-9]{9}(?:[A-Fa-f0-9]{7})?", ssid)
                      and conn.get("interface-name") in {"wlan0ap", "wlan0"}
                      and cfg.get("ipv4", "method", fallback="") == "shared")
        need(not preserving or managed_ap, "Destination has a custom AP or unsupported Wi-Fi mode; preserve it before copying.")
        return Profile(uid)
    need(uid, "A Wi-Fi station has no stable UUID.")
    security = group(cfg, "wifi-security", "802-11-wireless-security")
    enterprise = cfg["802-1x"] if "802-1x" in cfg else {}
    method = security.get("key-mgmt", "open")
    if preserving:
        need(not security or "key-mgmt" in security, "Unrecognized Wi-Fi security settings.")
        need(method in {"open", "owe", "none", "wpa-psk", "sae", "wpa-eap", "wpa-eap-suite-b-192", "ieee8021x"},
             "Unsupported destination Wi-Fi security mode.")
        portable_secrets(security, enterprise, method)
    bssid = wifi.get("bssid", "").lower()
    if bssid and ";" in bssid:
        encoded = octets(bssid)
        need(len(encoded) == 6, "Invalid Wi-Fi BSSID.")
        bssid = encoded.hex(":")
    need(not bssid or re.fullmatch("(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", bssid), "Invalid Wi-Fi BSSID.")
    return Profile(uid, ssid, method, bssid, octets(enterprise.get("identity", "")))


def keyfiles(root):
    root = Path(root)
    need(root.is_dir() and not root.is_symlink(), "Invalid Wi-Fi settings root.")
    folder = root
    for component in PROFILES.parts:
        folder /= component
        need(folder.is_dir() and not folder.is_symlink(), "Destination NetworkManager profile directory is unavailable.")
    result = {}
    total = 0
    for p in sorted(folder.iterdir()):
        if p.name.startswith(".") or p.name.endswith(("~", ".bak", ".orig", ".swp", ".rpmnew", ".rpmsave")):
            continue
        # NM also accepts extensionless keyfiles. Unknown active files must
        # not get silently skipped when capturing a destination.
        info = p.lstat()
        need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Unexpected file type in Wi-Fi settings.")
        if os.name == "posix":
            need(info.st_uid == 0 and not info.st_mode & 0o077, "NetworkManager profile permissions are unsafe.")
        total += info.st_size
        need(total <= MAX_BYTES, "Wi-Fi profile store exceeds the supported backup size.")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        try:
            with os.fdopen(os.open(p, flags), "rb") as stream:
                opened = os.fstat(stream.fileno())
                need(os.path.samestat(info, opened) and stat.S_ISREG(opened.st_mode),
                     "NetworkManager profile changed before reading.")
                raw = stream.read(info.st_size + 1)
                final = p.lstat()
                need(len(raw) == info.st_size and os.path.samestat(info, final)
                     and final.st_mtime_ns == info.st_mtime_ns, "NetworkManager profile changed while reading.")
                result[p.name] = raw
        except OSError:
            raise Refused("Cannot read a NetworkManager keyfile safely.") from None
    return result


def capture_profiles(root):
    """Call on the identified old target, before formatting. Keep returned bytes private."""
    data = keyfiles(root)
    saved = {name: raw for name, raw in data.items() if inspect_profile(raw, preserving=True).ssid}
    ids = [inspect_profile(raw).uid for raw in saved.values()]
    need(len(ids) == len(set(ids)), "Destination already has ambiguous duplicate station UUIDs.")
    return saved


def rewritten_uuid(data, previous, replacement):
    lines = data.splitlines(keepends=True)
    active = False
    count = 0
    for i, line in enumerate(lines):
        if line.strip().startswith(b"["):
            active = line.strip() == b"[connection]"
        elif active and re.fullmatch(rb"[ \t]*uuid[ \t]*=[^\r\n]+(?:\r?\n)?", line):
            ending = line[len(line.rstrip(b"\r\n")):]
            need(str(uuid.UUID(line.split(b"=", 1)[1].strip().decode())) == previous, "Conflicting UUID in keyfile.")
            lines[i] = b"uuid=" + replacement.encode() + ending
            count += 1
    need(count == 1, "Cannot change the imported station UUID safely.")
    return b"".join(lines)


def merged_files(incoming, saved):
    targets = {}
    for name, raw in saved.items():
        need(isinstance(name, str) and Path(name).name == name and name not in {".", ".."} and not name.startswith("."),
             "Invalid captured Wi-Fi filename.")
        profile = inspect_profile(raw, preserving=True)
        need(profile.ssid and profile.uid not in targets, "Ambiguous captured Wi-Fi profile.")
        targets[profile.uid] = profile
    files = {name: inspect_profile(raw) for name, raw in incoming.items()}
    result = {name: incoming[name] for name, profile in files.items() if not profile.ssid}
    taken = {p.uid for p in files.values() if p.uid} | set(targets)
    need(not {p.uid for p in files.values() if not p.ssid} & targets.keys(),
         "Destination Wi-Fi UUID conflicts with an unrelated copied connection.")
    counters = dict(destination_saved=len(saved), source_added=0, source_shadowed=0, source_rekeyed=0)

    def add(name, raw, uid):
        if name in result:
            name = f"bmi30-station-{uid}.nmconnection"
            for index in range(1, len(incoming) + len(saved) + 2):
                if name not in result:
                    break
                name = f"bmi30-station-{uid}-{index}.nmconnection"
        result[name] = raw

    for name, raw in sorted(saved.items()):
        add(name, raw, inspect_profile(raw).uid)
    remaining = set()
    for name, p in files.items():
        if not p.ssid:
            continue
        if any(p.overlaps(old) for old in targets.values()):
            counters["source_shadowed"] += 1
            continue
        need(p.uid not in remaining, "Copied stations contain an ambiguous duplicate UUID.")
        remaining.add(p.uid)
        raw = incoming[name]
        uid = p.uid
        if uid in targets:
            # Never include secrets in filenames or in a derived identifier.
            index = 0
            while uid in taken:
                uid = str(uuid.uuid5(NAMESPACE, p.uid + ":" + p.ssid.hex() + ":" + str(index)))
                index += 1
            taken.add(uid)
            raw = rewritten_uuid(raw, p.uid, uid)
            counters["source_rekeyed"] += 1
        add(name, raw, uid)
        counters["source_added"] += 1
    return result, counters


def preflight_profiles(source_root, preserved):
    """Validate the union before a destructive worker starts; no I/O beyond reading."""
    return merged_files(keyfiles(source_root), preserved)[1]


def merge_profiles(root, preserved):
    folder = Path(root) / PROFILES
    current = keyfiles(root)
    result, counters = merged_files(current, preserved)
    need(current == keyfiles(root), "Wi-Fi profile directory changed during planning.")
    # Materialize relocated/new profiles before replacing name collisions.
    # Incomplete media are never certified by the caller.
    for name in sorted(result, key=lambda n: (n in current, n)):
        if current.get(name) == result[name]:
            continue
        with tempfile.NamedTemporaryFile(dir=folder, prefix=".bmi30-profile-", delete=False) as out:
            temporary = Path(out.name)
            try:
                if os.name == "posix":
                    os.fchmod(out.fileno(), 0o600)
                out.write(result[name])
                out.flush()
                os.fsync(out.fileno())
            except BaseException:
                out.close()
                temporary.unlink(missing_ok=True)
                raise
        try:
            os.replace(temporary, folder / name)
        finally:
            temporary.unlink(missing_ok=True)
    for name in current.keys() - result.keys():
        (folder / name).unlink()
    if os.name == "posix":
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    need(keyfiles(root) == result, "Wi-Fi profile copy failed verification.")
    return counters
