"""Enable the stock Hub agent and its hardware-bound enrollment on the selected CM5."""
import argparse
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


CONFIG = "etc/bmi30-agent/config.json"
UNIT = "etc/systemd/system/bmi30-agent.service"
AGENT = "opt/bmi30-agent/bmi30_agent.py"
CONFIG_HASH = "7332d97c21464c3e94fb1a5519589f7b5b5e4fe05a68498029f8948deab8efdf"
UNIT_HASH = "a5542a94dda7046f37808378f89dd87c228800de7b48095c88da6f86670e3376"
PROGRAM_HASH = "1ef0db2d03a0eae112134f706e0d28481939057721c8b1ddbeab7a93337f238d"
ASSETS = Path(__file__).resolve().parent
FILES = (
    (AGENT, PROGRAM_HASH, 0o755),
    ("opt/bmi30-agent/run_bmi30_tunnel.sh", "25c771cb8091f887de60e95799f7beb1dbfe628e8f4be8865feadf25a3c5924c", 0o755),
    ("etc/systemd/system/bmi30-tunnel.service", "d67fca2319875d103981a3c99730de5c3ece150caa8f90aafdd513eafce3812b", 0o644),
    (UNIT, UNIT_HASH, 0o644),
)


def checked(path, digest):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Required regular file: {path}")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"Unexpected component version: {path}")
    return data


def atomic(path, data, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            tmp.chmod(mode)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def plain(root, relative):
    p = root / relative
    if any(parent.is_symlink() for parent in p.parents if parent != root and root in parent.parents):
        raise ValueError(f"Unexpected directory link: {relative}")
    return p


def regular(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"Invalid agent file: {path}")
    return path.is_file()


def stash(path, backups):
    # A malformed file is still available for explicit recovery by root.
    directory = Path(tempfile.mkdtemp(prefix="before-agent-repair-", dir=backups))
    saved = directory / path.name
    try:
        os.replace(path, saved)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        shutil.copy2(path, saved)
        path.unlink()


def repair_credentials(root, serial, backups):
    # The stock agent validates the serial and public-key comment, generates
    # keys and a token on the CM5, and retires donor material BEFORE any POST.
    # It cannot recover malformed text or a corrupt token for a matching CM5.
    for name in ("etc/bmi30-agent/known_hosts",
                 "etc/bmi30-agent/tunnel.env", "var/lib/bmi30-agent/identity.lock",
                 "var/lib/bmi30-agent/state.json"):
        regular(plain(root, name))
    binding = plain(root, "var/lib/bmi30-agent/bound_raspberry_serial")
    public = plain(root, "etc/bmi30-agent/id_ed25519.pub")
    private = plain(root, "etc/bmi30-agent/id_ed25519")
    token = plain(root, "var/lib/bmi30-agent/device_api_token")
    for path in (binding, public, private, token):
        regular(path)

    def text_value(path):
        if not path.exists() or path.stat().st_size > 8192:
            return ""
        try:
            return path.read_text(encoding="ascii").strip()
        except UnicodeError:
            return ""

    key = text_value(public).split()
    if public.exists() and not key:
        # The stock comment parser expects a decodable UTF-8 public file.
        stash(public, backups)
    if not binding.exists():
        return
    own = text_value(binding).lower() == serial
    credential = text_value(token)
    complete = private.exists() and len(key) == 3 and key[0] == "ssh-ed25519" and (
        key[2] == "BMI30-" + serial.upper() + "@bmi30-tunnel"
    ) and 40 <= len(credential) <= 512 and not any(c.isspace() for c in credential)
    if own and complete:
        private.chmod(0o600)
        derived = subprocess.run(["ssh-keygen", "-y", "-P", "", "-f", str(private)],
                                 capture_output=True, timeout=15)
        if derived.returncode == 0 and derived.stdout.split()[:2] == [s.encode("ascii") for s in key[:2]]:
            return
    # A new token with the previous fingerprint is unauthorized on Hub.
    # Invalidate the binding atomically before the stock agent can use any part
    # of the old set. A retry after interruption also goes through full rotation.
    stash(binding, backups)


def prepare(root, serial, assets=ASSETS):
    if len(serial) != 16 or not all(c in "0123456789abcdef" for c in serial) or not int(serial, 16):
        raise ValueError("Invalid CM5 serial")
    root = root.resolve(strict=True)
    payload = [(plain(root, name), checked(assets / Path(name).name, digest), mode)
               for name, digest, mode in FILES]
    defaults = checked(assets / "config.example.json", CONFIG_HASH)
    for name in ("etc/bmi30-agent", "var/lib/bmi30-agent", "var/backups/bmi30-agent"):
        directory = plain(root, name)
        if directory.is_symlink():
            raise ValueError(f"Unexpected directory link: {directory}")
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.chmod(0o700)
    backups = root / "var/backups/bmi30-agent"
    repair_credentials(root, serial, backups)
    cfg = plain(root, CONFIG)
    if regular(cfg):
        try:
            saved = json.loads(cfg.read_bytes())
            if not isinstance(saved, dict):
                raise ValueError()
            expected = json.loads(defaults)
            for key in ("server_url", "ssh_private_key_path", "ssh_public_key_path",
                        "ssh_known_hosts_path", "device_api_token_path"):
                if saved.get(key) != expected[key]:
                    raise ValueError()
            # Invalid timing/port settings cannot permanently prevent the first POST.
            for field in ("heartbeat_seconds", "request_timeout_seconds", "auth_error_retry_seconds", "local_port"):
                value = saved.get(field, expected[field])
                if type(value) is not int or value <= 0 or (field == "local_port" and value > 65535):
                    raise ValueError()
        except (ValueError, UnicodeError):
            stash(cfg, backups)
    if not cfg.exists():
        atomic(cfg, defaults, 0o600)
    for path, data, mode in payload:
        masked = path.suffix == ".service" and path.is_symlink() and os.readlink(path) == "/dev/null"
        if masked or not regular(path) or path.read_bytes() != data:
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic(path, data, mode)
        elif path.stat().st_mode & 0o777 != mode:
            path.chmod(mode)
    enabled = plain(root, "etc/systemd/system/multi-user.target.wants/bmi30-agent.service")
    if os.path.lexists(enabled) and (not enabled.is_symlink() or
            os.readlink(enabled) not in ("../bmi30-agent.service", "/" + UNIT)):
        raise ValueError("Unexpected agent boot entry")
    enabled.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    if not os.path.lexists(enabled):
        enabled.symlink_to("../bmi30-agent.service")
    wants = plain(root, "etc/systemd/system/multi-user.target.wants/bmi30-tunnel.service")
    if os.path.lexists(wants):
        if not wants.is_symlink() or Path(os.readlink(wants)).name != "bmi30-tunnel.service":
            raise ValueError("Unexpected tunnel boot entry")
        wants.unlink()
    # The preparation unit already orders after the optional USB adopter.
    # A raw clone can carry its old Requires even when the adopter is absent.
    dropin = plain(root, UNIT + ".d/05-bmi30-usb-adopt.conf")
    if regular(dropin) and dropin.read_bytes() == (
            b"[Unit]\nRequires=bmi30-usb-adopt.service\nAfter=bmi30-usb-adopt.service\n"):
        dropin.unlink()


def output(*args):
    return subprocess.check_output(args, text=True, timeout=15).strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target-emmc", type=Path)
    args = parser.parse_args()
    serial = Path("/proc/device-tree/serial-number").read_text().strip("\0\r\n ").lower()
    if b"raspberrypi,5-compute-module" not in Path("/proc/device-tree/compatible").read_bytes().split(b"\0"):
        raise ValueError("Expected a Compute Module 5")
    if args.target_emmc is not None:
        root = args.target_emmc.resolve(strict=True)
        if root == Path("/") or output("findmnt", "-n", "-o", "SOURCE", "--mountpoint", str(root)) != "/dev/mmcblk0p2":
            raise ValueError("Expected the selected offline eMMC partition")
        if output("findmnt", "-n", "-o", "SOURCE", "/").startswith("/dev/mmcblk0"):
            raise ValueError("eMMC is the running system")
        prepare(root, serial)
        return
    # Only the local CPU serial identifies this CM5. Copied hostnames and
    # root/boot PARTUUIDs are not identities or prerequisites for enrollment.
    prepare(Path("/"), serial)
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--no-block", "stop", "bmi30-tunnel.service"], check=True)
    subprocess.run(["systemctl", "--no-block", "start", "bmi30-agent.service"], check=True)


if __name__ == "__main__":
    main()
