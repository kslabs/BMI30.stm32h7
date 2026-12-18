"""Install the peer router correction on the receipt-owned December CM5 network stack."""
import json
import os
from pathlib import Path
import stat
import subprocess

from access_forget_install import OFFER
import peer_component_lock

VERSION = "2026-12-10-135400"
STATE = "var/lib/bmi30-peer-router-update"
BEFORE = "9e6a6a366cdfa99d4e44641300c7092c712c44bff13a555570581239ef66bc0f"
AFTER = "03833d311e93c0f17a1e65e24abf3f114d7e29bde19af37d1ce81d67cb6eeac1"
OLD_RECEIPT = "6037907a83972bb901d754e4a9c7c2a163e18036d05c1520858439d48b51c91b"
UNIT = "bmi30-network.service"


def sha_file(legacy, root, name):
    path = legacy.safe_path(root, name)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"Unexpected component file: {name}")
    if os.name == "posix" and (info.st_uid != 0 or info.st_mode & 0o022):
        raise ValueError(f"Untrusted component file: {name}")
    return legacy.file_hash(path)


def network_pid():
    return int(subprocess.check_output(
        ["systemctl", "show", UNIT, "--property=MainPID", "--value"], text=True, timeout=8))


def verify_stack(root, legacy, current):
    # This field release is an additional immutable baseline, distributed on USB.
    # Check every owned file in all three layers, including the field corrections.
    contract = json.loads((Path(__file__).parent / "router_field_contract.json").read_bytes())
    for ledger, expected in contract["receipts"].items():
        name = f"var/lib/{ledger}/files.json"
        sha_file(legacy, root, name)
        recorded = json.loads(legacy.safe_path(root, name).read_bytes())
        if set(recorded) != set(expected):
            raise ValueError(f"Unexpected file list in {ledger}")
        for key, base in recorded.items():
            pinned = expected[key]
            if base != pinned[0]:
                raise ValueError(f"Unknown previous release hash in {ledger}: {key}")
            wanted = current if key == OFFER else pinned[1]
            if sha_file(legacy, root, key) != wanted:
                raise ValueError(f"Component differs from the field release: {key}")
    for name, digest in contract["dependencies"].items():
        if sha_file(legacy, root, name) != digest:
            raise ValueError(f"Unknown field dependency: {name}")
    target = legacy.safe_path(root, OFFER)
    if os.name == "posix" and (target.parent.stat().st_uid != 0 or target.parent.stat().st_mode & 0o022):
        raise ValueError("Untrusted network component directory")
    if os.name == "posix" and stat.S_IMODE(target.stat().st_mode) != 0o644:
        raise ValueError("Unexpected peer router module mode")


def refresh(root, expected, legacy):
    if root != Path("/"):
        return
    subprocess.run(["systemctl", "restart", UNIT], check=True, timeout=35)
    pid = network_pid()
    if pid < 2 or legacy.file_hash(Path(f"/proc/{pid}/root") / OFFER) != expected or network_pid() != pid:
        raise ValueError("Network worker failed to load the selected peer router module")


def execute(action, root, previous, legacy):
    root = Path(root).resolve(strict=True)
    target = legacy.safe_path(root, OFFER)
    current = legacy.file_hash(target)
    state = legacy.safe_path(root, STATE)
    if current not in (BEFORE, AFTER) and not state.exists():
        return previous(action, root)
    if action not in ("check", "verify", "install", "rollback"):
        return previous(action, root)
    with peer_component_lock.transaction(root, legacy, readonly=action in ("check", "verify")):
        current = sha_file(legacy, root, OFFER)
        if current not in (BEFORE, AFTER):
            raise ValueError("Unexpected installed peer router module")
        verify_stack(root, legacy, current)
        if action in ("check", "verify"):
            if action == "verify" and current != AFTER:
                raise ValueError("Peer router update has not been installed")
            return dict(version=VERSION, state="installed" if current == AFTER else "ready")
        new = (Path(__file__).parent / "field_peer_router.py").read_bytes()
        if legacy.digest(new) != AFTER:
            raise ValueError("Unexpected peer router payload")
        with legacy.locked(state):
            backup = legacy.safe_path(state, "previous.py")
            receipt = legacy.safe_path(state, "status.json")
            if current == BEFORE and not backup.exists():
                legacy.replace(backup, target.read_bytes(), 0o600)
            if legacy.file_hash(backup) != BEFORE:
                raise ValueError("Previous peer router copy is missing or invalid")
            desired = AFTER if action == "install" else BEFORE
            complete = {"state": "installed" if action == "install" else "rolled-back", "version": VERSION}
            recorded = json.loads(receipt.read_bytes()) if receipt.is_file() else {}
            if current == desired and recorded == complete:
                return complete
            content = new if action == "install" else backup.read_bytes()
            try:
                legacy.write_receipt(receipt, {"state": "updating", "version": VERSION})
                legacy.replace(target, content, 0o644)
                refresh(root, desired, legacy)
                if sha_file(legacy, root, OFFER) != desired:
                    raise ValueError("Peer router update readback failed")
                legacy.write_receipt(receipt, complete)
            except Exception:
                legacy.replace(target, backup.read_bytes(), 0o644)
                refresh(root, BEFORE, legacy)
                legacy.write_receipt(receipt, {"state": "rolled-back", "version": VERSION})
                raise
            return complete
