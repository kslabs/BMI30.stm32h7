"""Install the relay handoff alongside the previous, separately verified network worker."""
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

STATE = 'var/lib/bmi30-uplink-handoff'
LIB = 'usr/local/lib/bmi30-uplink-handoff'
BASE = 'usr/local/lib/bmi30-uplink'
DROP = 'etc/systemd/system/bmi30-network.service.d/85-bmi30-uplink-handoff.conf'
ENTRY = b'[Service]\nExecStart=\nExecStart=/usr/bin/python3 -IB /usr/local/lib/bmi30-uplink-handoff/launch.py\n'
MEMBERS = {DROP, LIB + '/launch.py', LIB + '/network.py'}


def requested(root):
    host = root / 'home/techaid/Documents/host'
    try:
        names = re.findall(r'^BMI30_SPLIT_BUNDLE_ID=([A-Za-z0-9._-]+)$',
                           (host / 'bmi30_split_active_version.env').read_text(), re.M)
        if len(names) != 1 or names[0] in ('.', '..'):
            return False
        marker = host / 'bmi30_split_bundles' / names[0] / 'project/host/offline_hotspot_fix/handoff_install.py'
        return marker.is_file()
    except OSError:
        return False


def launch():
    root = Path('/')
    previous = root / BASE / 'uplink_runtime.py'
    system = root / 'opt/bmi30-network'
    if not requested(root):
        argv = ['-IB', str(previous)] if previous.is_file() else ['-B', str(system / 'service.py')]
        os.execv(sys.executable, [sys.executable, *argv, *sys.argv[1:]])
    sys.path[:0] = [str(root / LIB), str(root / BASE), str(system)]
    # The existing service loader imports the OS-specific adapter by this name.
    # Preload the verified, root-owned replacement before handing off to it.
    import network
    if Path(network.__file__).resolve() != root / LIB / 'network.py':
        raise RuntimeError('Unexpected handoff network adapter')
    import uplink_runtime
    uplink_runtime.main()


def planned(root, base, legacy):
    import handoff_patch
    import uplink_overlay
    network = uplink_overlay.plan(root, base, legacy)[BASE + '/network.py']
    corrected = handoff_patch.patch(network)
    compile(corrected, 'network.py', 'exec')
    return {LIB + '/network.py': corrected, LIB + '/launch.py': Path(__file__).read_bytes(), DROP: ENTRY}


def restart_if_needed(root, changed):
    if root != Path('/') or not Path('/run/systemd/system').is_dir():
        return
    if not changed:
        reload = subprocess.check_output(['systemctl', 'show', '-p', 'NeedDaemonReload', '--value', 'bmi30-network'],
                                         text=True, timeout=10).strip()
        if reload != 'yes':
            return
    subprocess.run(['systemctl', 'daemon-reload'], check=True, timeout=20)
    subprocess.run(['systemctl', '--no-block', 'try-restart', 'bmi30-network'], check=True, timeout=10)


def checked(root, receipt, hashes, legacy):
    tracked = json.loads(receipt.read_bytes()) if receipt.is_file() else None
    if tracked is not None and tracked != hashes:
        raise ValueError('Handoff component receipt differs from the release')
    missing = []
    for name, digest in hashes.items():
        path = legacy.safe_path(root, name)
        found = legacy.file_hash(path)
        if found is None:
            missing.append(name)
        elif tracked is None or found != digest:
            raise ValueError(f'Unexpected handoff component: {name}')
        elif os.name == 'posix' and (path.stat().st_uid != os.geteuid()
                                     or stat.S_IMODE(path.stat().st_mode) != 0o644):
            raise ValueError(f'Incorrect handoff component permissions: {name}')
    return missing


def remove(root, state, receipt, legacy):
    with legacy.locked(state):
        if not receipt.is_file():
            return
        hashes = json.loads(receipt.read_bytes())
        if set(hashes) != MEMBERS:
            raise ValueError('Unrecognized handoff component receipt')
        checked(root, receipt, hashes, legacy)
        for name in sorted(hashes, key=lambda n: n != DROP):
            path = legacy.safe_path(root, name)
            if path.exists():
                path.unlink()
                legacy.sync_directory(path.parent)
        restart_if_needed(root, True)
        receipt.unlink()
        legacy.sync_directory(state)


def execute(action, root, previous, legacy):
    root = Path(root).resolve(strict=True)
    state = legacy.safe_path(root, STATE)
    receipt = legacy.safe_path(state, 'files.json')
    if action in ('previous-handoff', 'previous-uplink', 'rollback'):
        remove(root, state, receipt, legacy)
        if action == 'previous-handoff':
            return {'state': 'rolled-back'}
    base = previous(action, root)
    if action not in ('check', 'verify', 'install') or base.get('state') == 'restore-detected':
        return base
    selector = root / 'home/techaid/Documents/host/bmi30_split_active_version.env'
    if action == 'install' and (root == Path('/') or selector.exists()) and not requested(root):
        return base
    files = planned(root, base, legacy)
    hashes = {name: legacy.digest(content) for name, content in files.items()}
    if action != 'install':
        missing = checked(root, receipt, hashes, legacy)
        if missing and action == 'verify':
            raise ValueError('Handoff component installation is incomplete')
        return dict(base, handoff='ready' if missing else 'installed')
    with legacy.locked(state):
        missing = checked(root, receipt, hashes, legacy)
        if not receipt.exists():
            legacy.write_receipt(receipt, hashes)
        for name in missing:
            path = legacy.safe_path(root, name)
            path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            if os.name == 'posix' and (path.parent.stat().st_uid != os.geteuid() or path.parent.stat().st_mode & 0o022):
                raise ValueError(f'Untrusted handoff directory: {path.parent}')
            legacy.replace(path, files[name], 0o644)
        if checked(root, receipt, hashes, legacy):
            raise ValueError('Handoff component readback failed')
        restart_if_needed(root, bool(missing))
        return dict(base, handoff='installed', changed=bool(missing) or base.get('changed', False))


if __name__ == '__main__':
    launch()
