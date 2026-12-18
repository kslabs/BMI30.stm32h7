"""Install a supplementary worker alongside the verified 191500 release."""
import json
import os
from pathlib import Path
import ap_continuity_launch
import handoff_install
import peer_join_install
import peer_ap_continuity

STATE = 'var/lib/bmi30-ap-continuity'
LIB = 'usr/local/lib/bmi30-ap-continuity/'
DROP = 'etc/systemd/system/bmi30-network.service.d/zz-bmi30-ap-continuity.conf'
ENTRY = b'[Service]\nExecStart=\nExecStart=/usr/bin/python3 -IB /usr/local/lib/bmi30-ap-continuity/ap_continuity_launch.py\n'
MEMBERS = {DROP, *(LIB + n for n in ('ap_continuity_launch.py','service.py','network.py','wifi_peer_bootstrap.py'))}


def planned(root, base, legacy):
    old = peer_join_install.planned(root, base, legacy)
    service, network, helper = peer_ap_continuity.patch(
        old[peer_join_install.LIB + 'service.py'], old[peer_join_install.LIB + 'network.py'],
        old[peer_join_install.LIB + 'wifi_peer_bootstrap.py'])
    files = {LIB + 'service.py': service, LIB + 'network.py': network, LIB + 'wifi_peer_bootstrap.py': helper,
             LIB + 'ap_continuity_launch.py': Path(ap_continuity_launch.__file__).read_bytes()}
    for path, data in files.items():
        compile(data, path, 'exec')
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
    if action in ('previous-continuity', 'previous-join', 'previous-field-update', 'previous-field', 'previous-peer', 'previous-handoff', 'previous-uplink', 'rollback'):
        remove(root, state, receipt, legacy)
        if action == 'previous-continuity':
            return {'state': 'rolled-back'}
    base = previous(action, root)
    if action not in ('check', 'verify', 'install') or base.get('state') == 'restore-detected':
        return base
    selector = root / 'home/techaid/Documents/host/bmi30_split_active_version.env'
    if action == 'install' and (root == Path('/') or selector.exists()) and not ap_continuity_launch.selected(root):
        return base
    files = planned(root, base, legacy)
    hashes = {name: legacy.digest(body) for name, body in files.items()}
    if action != 'install':
        missing = handoff_install.checked(root, receipt, hashes, legacy)
        if missing and action == 'verify':
            raise ValueError('Wi-Fi peer component installation is incomplete')
        return dict(base, ap_continuity='ready' if missing else 'installed')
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
        return dict(base, ap_continuity='installed', changed=bool(missing) or base.get('changed', False))
