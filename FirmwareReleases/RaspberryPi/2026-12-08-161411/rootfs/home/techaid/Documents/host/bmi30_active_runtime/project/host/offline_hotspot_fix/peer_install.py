"""Install and roll back the Wi-Fi bootstrap without changing the prior network worker."""
import json
import os
from pathlib import Path
import re

import handoff_install
import handoff_patch
import peer_bootstrap_patch
import peer_launch
import peer_records_patch
import rs485_hint_patch
import uplink_overlay

STATE = 'var/lib/bmi30-peer-bootstrap'
LIB = 'usr/local/lib/bmi30-peer-bootstrap/'
DROP = 'etc/systemd/system/bmi30-network.service.d/90-bmi30-peer-bootstrap.conf'
ENTRY = b'[Service]\nExecStart=\nExecStart=/usr/bin/python3 -IB /usr/local/lib/bmi30-peer-bootstrap/peer_launch.py\n'
SOURCES = {'peer_launch.py': 'peer_launch.py', 'wifi_peer_bootstrap.py': 'wifi_peer_bootstrap.py',
           'rs485_hint.py': 'rs485_hint.py', 'transport_policy.py': 'peer_transport.py'}
MEMBERS = {DROP, *(LIB + name for name in (*SOURCES, 'service.py', 'network.py'))}


def transport_checks(service):
    # Older services apply the saved transport selection only to group commands.
    # Offline peers use the same challenge endpoint for credential exchanges.
    guarded, count = re.subn(rb"if purpose\s*==\s*'command' and (?=\(?not allows\()",
                             b"if purpose in ('command', 'exchange') and ", service)
    if count != 2:
        raise ValueError('Missing inbound or outbound transport check')
    exchange = b'    def exchange(self, incoming, source, transit=0):\n'
    if guarded.count(exchange) != 1:
        raise ValueError('Missing network exchange handler')
    return guarded.replace(exchange, exchange + b"        if not allows(self, 'wifi'):\n"
                           b"            raise ValueError('Wi-Fi service channel disabled')\n")


def planned(root, base, legacy):
    source = uplink_overlay.plan(root, base, legacy)
    service = source[uplink_overlay.LIB + 'service.py']
    network = handoff_patch.patch(source[uplink_overlay.LIB + 'network.py'])
    service, network = peer_bootstrap_patch.patch(service, network)
    service, network = rs485_hint_patch.patch_status(service, network)
    service = transport_checks(service)
    service = peer_records_patch.patch_service(service)
    folder = Path(__file__).resolve().parent
    files = {LIB + dest: (folder / name).read_bytes() for dest, name in SOURCES.items()}
    files.update({LIB + 'service.py': service, LIB + 'network.py': network})
    for name, body in files.items():
        compile(body, name, 'exec')
    files[DROP] = ENTRY
    return files


def remove(root, state, receipt, legacy):
    with legacy.locked(state):
        if not receipt.is_file():
            return
        hashes = json.loads(receipt.read_bytes())
        if set(hashes) != MEMBERS:
            raise ValueError('Unrecognized Wi-Fi peer component receipt')
        handoff_install.checked(root, receipt, hashes, legacy)
        for name in sorted(hashes, key=lambda n: n != DROP):
            path = legacy.safe_path(root, name)
            if path.exists():
                path.unlink()
                legacy.sync_directory(path.parent)
        handoff_install.restart_if_needed(root, True)
        receipt.unlink()
        legacy.sync_directory(state)


def execute(action, root, previous, legacy):
    root = Path(root).resolve(strict=True)
    state = legacy.safe_path(root, STATE)
    receipt = legacy.safe_path(state, 'files.json')
    if action in ('previous-peer', 'previous-handoff', 'previous-uplink', 'rollback'):
        remove(root, state, receipt, legacy)
        if action == 'previous-peer':
            return {'state': 'rolled-back'}
    base = previous(action, root)
    if action not in ('check', 'verify', 'install') or base.get('state') == 'restore-detected':
        return base
    selector = root / 'home/techaid/Documents/host/bmi30_split_active_version.env'
    if action == 'install' and (root == Path('/') or selector.exists()) and not peer_launch.selected(root):
        return base
    files = planned(root, base, legacy)
    hashes = {name: legacy.digest(body) for name, body in files.items()}
    if action != 'install':
        missing = handoff_install.checked(root, receipt, hashes, legacy)
        if missing and action == 'verify':
            raise ValueError('Wi-Fi peer component installation is incomplete')
        return dict(base, peer_bootstrap='ready' if missing else 'installed')
    with legacy.locked(state):
        missing = handoff_install.checked(root, receipt, hashes, legacy)
        if not receipt.exists():
            legacy.write_receipt(receipt, hashes)
        for name in missing:
            path = legacy.safe_path(root, name)
            path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            if os.name == 'posix' and (path.parent.stat().st_uid != os.geteuid()
                                       or path.parent.stat().st_mode & 0o022):
                raise ValueError(f'Untrusted Wi-Fi peer directory: {path.parent}')
            legacy.replace(path, files[name], 0o644)
        if handoff_install.checked(root, receipt, hashes, legacy):
            raise ValueError('Wi-Fi peer component readback failed')
        handoff_install.restart_if_needed(root, bool(missing))
        return dict(base, peer_bootstrap='installed', changed=bool(missing) or base.get('changed', False))
