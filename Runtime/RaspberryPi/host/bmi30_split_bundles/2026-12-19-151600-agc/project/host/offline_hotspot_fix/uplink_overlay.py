"""Install a release-specific network worker alongside the verified OS files."""
import json
import os
from pathlib import Path
import stat
import subprocess

import addressing
import bt_routes
import route_profiles
import uplink_radio
import uplink_runtime

STATE = 'var/lib/bmi30-uplink-recovery'
LIB = 'usr/local/lib/bmi30-uplink/'
UNIT = 'etc/systemd/system/bmi30-network.service.d/80-bmi30-uplink.conf'
ACCESS_UNIT = 'etc/systemd/system/bmi30-access.service.d/80-bmi30-uplink.conf'
HOTSPOT_UNIT = 'etc/systemd/system/bmi30-hotspot.service.d/80-bmi30-uplink.conf'
LEGACY_AP = {LIB + 'access.py', LIB + 'hotspot.sh', ACCESS_UNIT, HOTSPOT_UNIT}
BT_SHA = 'b4d1628cddb92868b74ac0fc64aa31e29314370825696458bf7e8da82b27a13e'
ALWAYS_SERVICE_SHA = '6b9a0ef7ea855cd5cbee4764a823a1830cf31b1bfaeb1d1548afa520b931edc8'
DROP_IN = b'''[Service]
ExecStart=
ExecStart=/usr/bin/python3 -IB /usr/local/lib/bmi30-uplink/uplink_runtime.py
'''


def reload_network(root, changed):
    if root != Path('/') or not Path('/run/systemd/system').is_dir():
        return
    if not changed:
        needs_reload = subprocess.check_output(
            ['systemctl', 'show', '-p', 'NeedDaemonReload', '--value', 'bmi30-network.service'],
            text=True, timeout=10).strip()
        if needs_reload != 'yes':
            return
    subprocess.run(['systemctl', 'daemon-reload'], check=True, timeout=20)
    subprocess.run(['systemctl', '--no-block', 'try-restart', 'bmi30-network.service', 'bmi30-access.service'],
                   check=True, timeout=10)


def mode_for(name):
    return 0o755 if name == LIB + 'hotspot.sh' else 0o644


def check_permissions(path, root, name):
    if os.name == 'posix':
        meta = path.stat()
        owner = 0 if root == Path('/') else os.geteuid()
        if stat.S_IMODE(meta.st_mode) != mode_for(name) or meta.st_uid != owner:
            raise ValueError(f'Unexpected uplink component ownership or mode: {path.name}')


def plan(root, base, legacy):
    component = legacy.component
    inputs = {}
    if base['state'] == 'ready':
        _scheme, pending = component.plan(root)
        inputs = {path: item.content for path, item in pending.items()}
    def source(name):
        rel = 'opt/bmi30-network/' + name
        if rel in inputs:
            return inputs[rel]
        return legacy.safe_path(root, rel).read_bytes()

    bluetooth = source('bluetooth_transport.py')
    if legacy.digest(bluetooth) != BT_SHA:
        raise ValueError('Unrecognized Bluetooth transport')
    service = source('service.py')
    # This OS scheme owns network.py but does not include service.py in its base receipt.
    receipt = legacy.read_receipt(legacy.safe_path(root, legacy.STATE + '/receipt.json'))
    scheme = base.get('scheme') or (receipt and receipt['scheme'])
    if scheme == 'always-hotspot-0.1.2' and legacy.digest(service) != ALWAYS_SERVICE_SHA:
        raise ValueError('Unrecognized AlwaysHotspot network server')
    service, network = route_profiles.patch(service, source('network.py'))
    bluetooth, service = bt_routes.patch(bluetooth, service)
    service, network = uplink_radio.patch(service, network)
    modules = {'network.py': network, 'service.py': service, 'bluetooth_transport.py': bluetooth}
    for name, data in modules.items():
        compile(data, name, 'exec')
    files = {LIB + name: body for name, body in modules.items()}
    files[LIB + 'uplink_runtime.py'] = Path(uplink_runtime.__file__).read_bytes()
    files[LIB + 'uplink_radio.py'] = Path(uplink_radio.__file__).read_bytes()
    if scheme == 'network-0.2.4':
        hotspot = inputs.get(component.HOTSPOT) or legacy.safe_path(root, component.HOTSPOT).read_bytes()
        access = source('access.py')
        old_ip = b"AP_IP = '10.42.0.1'"
        old_cidr = b'ipv4.addresses 10.42.0.1/24'
        if access.count(old_ip) != 1 or hotspot.count(old_cidr) != 1:
            raise ValueError('Unrecognized legacy AP address owners')
        runner = '/usr/local/lib/bmi30-uplink/uplink_runtime.py'
        query = repr(['/usr/bin/python3', '-IB', runner, '--hotspot-cidr'])
        access = access.replace(old_ip, f"AP_IP = subprocess.check_output({query}, text=True).strip().split('/')[0]".encode())
        compile(access, component.ACCESS, 'exec')
        files[LIB + 'access.py'] = access
        expression = f'ipv4.addresses "$(/usr/bin/python3 -IB {runner} --hotspot-cidr)"'
        files[LIB + 'hotspot.sh'] = hotspot.replace(old_cidr, expression.encode())
        for drop, src, dst in ((ACCESS_UNIT, 'access.py', component.ACCESS), (HOTSPOT_UNIT, 'hotspot.sh', component.HOTSPOT)):
            files[drop] = f'[Service]\nBindReadOnlyPaths=/{LIB}{src}:/{dst}\n'.encode()
    files.update(addressing.files(root))
    # Install the service entry last, after all imported files exist.
    files[UNIT] = DROP_IN
    return files


def execute(action, root, base_execute, legacy):
    root = Path(root).resolve(strict=True)
    if action in ('base-install', 'previous-station'):
        return base_execute('install' if action == 'base-install' else action, root)
    state = legacy.safe_path(root, STATE)
    receipt = legacy.safe_path(state, 'files.json')
    if action in ('check', 'verify'):
        base = base_execute(action, root)
        if base['state'] == 'restore-detected':
            # The stock installer can reconstruct a mixed state left by a Hub restore.
            return dict(base, uplink='pending-restore')
        files = plan(root, base, legacy)
        hashes = {name: legacy.digest(data) for name, data in files.items()}
        tracked = json.loads(receipt.read_bytes()) if receipt.exists() else None
        if tracked is not None and tracked != hashes:
            raise ValueError('Uplink receipt differs from this release')
        complete = True
        for name, expected in hashes.items():
            path = legacy.safe_path(root, name)
            actual = legacy.file_hash(path)
            if actual is not None and (not tracked or actual != expected):
                raise ValueError(f'Unexpected uplink component file: {name}')
            complete &= actual == expected
            if actual is not None:
                check_permissions(path, root, name)
        if action == 'verify' and not complete:
            raise ValueError('Uplink component installation is incomplete')
        return dict(base, uplink='installed' if complete else 'ready')
    with legacy.locked(state):
        if action in ('previous-uplink', 'rollback'):
            if receipt.exists():
                tracked = json.loads(receipt.read_bytes())
                allowed = {LIB + n for n in ('bluetooth_transport.py', 'service.py', 'network.py', 'uplink_runtime.py', 'uplink_radio.py')}
                allowed.update(addressing.files(root))
                allowed.add(UNIT)
                if set(tracked) not in (allowed, allowed | LEGACY_AP):
                    raise ValueError('Unrecognized uplink receipt paths')
                for name, expected in tracked.items():
                    if legacy.file_hash(legacy.safe_path(root, name)) not in (None, expected):
                        raise ValueError(f'Uplink component changed before rollback: {name}')
                addressing.rollback(root)
                for name in sorted(tracked, key=lambda n: n != UNIT):
                    path = legacy.safe_path(root, name)
                    if path.exists():
                        path.unlink()
                        legacy.sync_directory(path.parent)
                reload_network(root, True)
                receipt.unlink()
                legacy.sync_directory(state)
            if action == 'rollback':
                return base_execute('rollback', root)
            return dict(version='0.1.0', state='rolled-back')
        if action != 'install':
            raise ValueError('Unknown uplink component operation')
        if root == Path('/') and not uplink_runtime.selected(root):
            raise ValueError('The selected release no longer requests the uplink component')
        base = base_execute('install', root)
        files = plan(root, base, legacy)
        hashes = {name: legacy.digest(data) for name, data in files.items()}
        tracked = json.loads(receipt.read_bytes()) if receipt.exists() else None
        if tracked is not None and tracked != hashes:
            raise ValueError('Installed uplink receipt differs')
        for name, expected in hashes.items():
            actual = legacy.file_hash(legacy.safe_path(root, name))
            if actual is not None and (not tracked or actual != expected):
                raise ValueError(f'Uplink destination already occupied: {name}')
        if tracked is None:
            legacy.write_receipt(receipt, hashes)
        changed = False
        for name, content in files.items():
            dst = legacy.safe_path(root, name)
            if os.name == 'posix':
                dst.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                meta = dst.parent.stat()
                if meta.st_uid != os.geteuid() or meta.st_mode & 0o022:
                    raise ValueError(f'Untrusted uplink program directory: {dst.parent}')
            if legacy.file_hash(dst) is None:
                legacy.replace(dst, content, mode_for(name))
                changed = True
            if legacy.file_hash(dst) != hashes[name]:
                raise ValueError(f'Uplink install readback failed: {name}')
            check_permissions(dst, root, name)
        # Also capture the local ID on a retry after the last file was written.
        if root == Path('/') and (changed or not (root / addressing.STATE / ('observations-' + addressing.serial(root) + '.json')).exists()):
            addressing.observe(root)
        reload_network(root, changed)
        return dict(base, uplink='installed', changed=changed or base.get('changed', False))
