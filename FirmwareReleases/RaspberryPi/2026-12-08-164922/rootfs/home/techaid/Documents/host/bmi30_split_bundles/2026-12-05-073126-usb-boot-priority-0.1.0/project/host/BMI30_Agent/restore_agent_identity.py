"""Keep a complete identity, or recover this physical board's last approved backup."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


CONF = Path("etc/bmi30-agent")
STATE = Path("var/lib/bmi30-agent")
PRIVATE = CONF / "id_ed25519"
PUBLIC = CONF / "id_ed25519.pub"
TOKEN = STATE / "device_api_token"
BOUND = STATE / "bound_raspberry_serial"


def read(path):
    if path.is_symlink() or not path.is_file():
        return ""
    try:
        return path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return ""


def owned_pair(root, serial):
    if read(root / BOUND).upper() != serial:
        return False
    public = read(root / PUBLIC).split()
    if len(public) != 3 or public[0] != "ssh-ed25519" or public[2] != f"BMI30-{serial}@bmi30-tunnel":
        return False
    private = root / PRIVATE
    if private.is_symlink() or not private.is_file():
        return False
    result = subprocess.run(["ssh-keygen", "-y", "-P", "", "-f", str(private)],
                            capture_output=True, text=True, timeout=5)
    return result.returncode == 0 and result.stdout.split()[:2] == public[:2]


def valid_token(root):
    token = read(root / TOKEN)
    return 40 <= len(token) <= 512 and not any(ch.isspace() for ch in token)


def repair(root, backups, serial):
    if not re.fullmatch(r"[A-F0-9]{16}", serial):
        raise ValueError("Physical CM5 serial unavailable")
    if owned_pair(root, serial) and valid_token(root):
        return "retained"
    # Installation already backed these up and stopped the tunnel. The next
    # approved HTTPS response supplies the current host key and assignment.
    for name in ("known_hosts", "tunnel.env"):
        (root / CONF / name).unlink(missing_ok=True)
    candidates = sorted(backups.glob("*/var/lib/bmi30-agent/state.json"),
                        key=lambda p: p.stat().st_mtime_ns, reverse=True)
    for state_file in candidates:
        candidate = state_file.parents[3]
        if state_file.is_symlink() or not owned_pair(candidate, serial) or not valid_token(candidate):
            continue
        try:
            state = json.loads(state_file.read_bytes())
        except (OSError, ValueError, UnicodeError):
            continue
        if not isinstance(state, dict) or state.get("server_state") != "approved":
            continue
        # Publish binding last. An interrupted install cannot certify a mixed identity.
        (root / BOUND).unlink(missing_ok=True)
        for rel in (PRIVATE, PUBLIC, TOKEN, BOUND):
            with tempfile.NamedTemporaryFile(dir=(root / rel).parent, delete=False) as out:
                tmp = Path(out.name)
                with (candidate / rel).open("rb") as src:
                    shutil.copyfileobj(src, out)
                out.flush()
                os.fsync(out.fileno())
            try:
                tmp.chmod(0o644 if rel == PUBLIC else 0o600)
                os.replace(tmp, root / rel)
            finally:
                tmp.unlink(missing_ok=True)
        return "restored"
    # For incomplete/foreign credentials the released agent generates a new
    # key AND token once, under its lock. A known CM5 gets a Hub rotation review.
    (root / BOUND).unlink(missing_ok=True)
    return "initialize"


if __name__ == "__main__":
    serial = Path("/proc/device-tree/serial-number").read_bytes().strip(b"\x00\r\n ").decode().upper()
    print("Local BMI30 identity:", repair(Path("/"), Path("/var/backups/bmi30-agent"), serial))
