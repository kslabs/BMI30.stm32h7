"""Install and roll back the BMI30 offline hotspot component without cycling a live radio."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time

# The system installer is also invoked with python -I by the update kit.
PACKAGE = Path(__file__).resolve().parent
sys.path.insert(0, str(PACKAGE))
import component

STATE = 'var/lib/bmi30-offline-hotspot-fix'


def digest(data):
    return hashlib.sha256(data).hexdigest()


def safe_path(root, relative):
    path = root / relative
    if path.resolve() != path or not path.is_relative_to(root):
        raise ValueError(f'Unexpected path: {relative}')
    return path


def file_hash(path):
    if not path.exists():
        return None
    if not path.is_file() or path.is_symlink():
        raise ValueError(f'Expected a regular file: {path}')
    return digest(path.read_bytes())


def sync_directory(path):
    if os.name == 'posix':
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def replace(path, data, mode, owner=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(handle.name)
    try:
        with handle:
            handle.write(data)
            handle.flush()
            if os.name == 'posix':
                if owner is not None:
                    os.fchown(handle.fileno(), *owner)
                os.fchmod(handle.fileno(), mode)
            else:
                temp.chmod(mode)
            os.fsync(handle.fileno())
        # Windows scanners can briefly retain a non-shareable handle on a
        # just-installed fixture. Atomic rename on the target Linux image is
        # attempted once and errors propagate immediately.
        for attempt in range(5):
            try:
                os.replace(temp, path)
                break
            except PermissionError as exc:
                if os.name != 'nt' or exc.winerror not in (5, 32, 33) or attempt == 4:
                    raise
                time.sleep(.025 * (attempt + 1))
        sync_directory(path.parent)
    finally:
        temp.unlink(missing_ok=True)


def write_receipt(path, record):
    replace(path, (json.dumps(record, sort_keys=True) + '\n').encode(), 0o600)


def read_receipt(path):
    if not path.exists():
        return None
    if path.is_symlink() or not path.is_file():
        raise ValueError('Unsafe component receipt')
    record = json.loads(path.read_bytes())
    if record.get('component') != component.NAME or record.get('version') != component.VERSION:
        raise ValueError('Unrecognized component receipt')
    for rel in record['files']:
        if rel not in component.DESTINATIONS:
            raise ValueError('Unexpected managed file')
    return record


@contextmanager
def locked(state):
    state.mkdir(mode=0o700 if os.name == 'posix' else 0o755, parents=True, exist_ok=True)
    if os.name == 'posix':
        import fcntl
        info = state.stat()
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError('Unsafe component state directory')
        lock = safe_path(state, 'lock')
        with lock.open('a') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield
    else:
        # Windows is supported for a local, offline fixture only.
        yield


def snapshot(root, state, plans):
    records = {}
    for rel, plan in plans.items():
        dst = safe_path(root, rel)
        previous = file_hash(dst)
        if previous != plan.original_sha:
            raise ValueError(f'System file changed before snapshot: {rel}')
        before = None
        if previous is not None:
            before = dst.stat()
            backup = safe_path(state, 'original-' + previous)
            original = dst.read_bytes()
            if digest(original) != previous:
                raise ValueError(f'Concurrent modification: {rel}')
            replace(backup, original, 0o600)
        records[rel] = dict(before=previous, after=digest(plan.content), mode=plan.mode,
                            old_mode=stat.S_IMODE(before.st_mode) if before else None,
                            old_uid=before.st_uid if before else None,
                            old_gid=before.st_gid if before else None)
    return dict(component=component.NAME, version=component.VERSION,
                state='installing', files=records)


def verify(root, record):
    if record is None or record['state'] != 'installed':
        raise ValueError('Component is not installed')
    for rel, expected in component.OWNERS[record['scheme']].items():
        if rel not in record['files'] and not component.owner_matches(root, rel, expected):
            raise ValueError(f'Wi-Fi system owner changed: {rel}')
    for rel, item in record['files'].items():
        dst = safe_path(root, rel)
        if file_hash(dst) != item['after']:
            raise ValueError(f'Component readback mismatch: {rel}')
        if os.name == 'posix' and stat.S_IMODE(dst.stat().st_mode) != item['mode']:
            raise ValueError(f'Component mode mismatch: {rel}')


def original_files_restored(root, record):
    reverted = False
    for rel, item in record['files'].items():
        current = file_hash(safe_path(root, rel))
        if current == item['after']:
            continue
        if current != item['before']:
            raise ValueError(f'Installed file changed since installation: {rel}')
        reverted = True
    return reverted


def live_filesystem(root):
    return os.name == 'posix' and root == Path('/')


def boot_id(root):
    try:
        return (root / 'proc/sys/kernel/random/boot_id').read_text().strip()
    except OSError:
        return None


def rollback(root, state, receipt, record):
    if record is None:
        return False
    if record['state'] == 'rolled-back':
        if record.get('pending_reboot') and live_filesystem(root):
            current = boot_id(root)
            if current and record.get('release_boot_id') and current != record['release_boot_id']:
                record['pending_reboot'] = False
                record.pop('release_error', None)
                write_receipt(receipt, record)
        return record.get('pending_reboot', False)
    for rel, item in record['files'].items():
        current = file_hash(safe_path(root, rel))
        if current not in (item['before'], item['after']):
            raise ValueError(f'Installed file changed since installation: {rel}')
        if item['before'] is not None:
            original = safe_path(state, 'original-' + item['before'])
            if file_hash(original) != item['before']:
                raise ValueError(f'Rollback copy unavailable: {rel}')
    record['state'] = 'rolling-back'
    write_receipt(receipt, record)
    record['pending_reboot'] = False
    if live_filesystem(root) and component.HELPER in record['files']:
        import station_window
        try:
            station_window.release()
            record.pop('release_error', None)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            # The saved files can be restored while NM, the PHY or D-Bus is
            # unavailable. Kernel roles, NM overrides and leases expire at boot.
            record.update(pending_reboot=True, release_error=type(exc).__name__,
                          release_boot_id=boot_id(root))
    for rel, item in reversed(list(record['files'].items())):
        dst = safe_path(root, rel)
        if item['before'] is None:
            dst.unlink(missing_ok=True)
            if dst.parent.exists():
                sync_directory(dst.parent)
        else:
            original = safe_path(state, 'original-' + item['before'])
            replace(dst, original.read_bytes(), item['old_mode'], (item['old_uid'], item['old_gid']))
    record['state'] = 'rolled-back'
    write_receipt(receipt, record)
    return record['pending_reboot']


def align_station_helper(root, receipt, record, action):
    if not record or record['state'] != 'installed':
        return
    rel = component.HELPER
    item = record['files'][rel]
    legacy = (PACKAGE / 'station_window_legacy.py').read_bytes()
    updated = (PACKAGE / 'station_window.py').read_bytes()
    accepted = {digest(legacy), digest(updated)}
    if item['after'] not in accepted:
        raise ValueError('Unknown installed Wi-Fi station helper')
    dst = safe_path(root, rel)
    actual = file_hash(dst)
    if actual not in accepted:
        # A previous Hub rollback may have removed the installed helper.
        # Let the normal component verifier handle that transition.
        if actual == item['before']:
            return
        raise ValueError('Unexpected Wi-Fi station helper contents')
    # The receipt and helper are separately atomic. A retry reconciles either
    # order of the two known revisions and checks all other installed files.
    item['after'] = actual
    if action not in ('install', 'previous-station', 'verify'):
        return
    if action == 'verify':
        if actual != digest(updated):
            raise ValueError('Previous Wi-Fi station helper is still installed')
        return
    if original_files_restored(root, record):
        return
    verify(root, record)
    wanted = legacy if action == 'previous-station' else updated
    if actual != digest(wanted):
        replace(dst, wanted, item['mode'])
    item['after'] = digest(wanted)
    if json.loads(receipt.read_bytes()) != record:
        write_receipt(receipt, record)


def execute_base(action, root):
    root = Path(root).resolve(strict=True)
    if root == Path('/') and hasattr(os, 'geteuid') and os.geteuid() != 0 and action in ('install', 'rollback'):
        raise PermissionError('Installing on the live system requires root')
    state = safe_path(root, STATE)
    receipt = safe_path(state, 'receipt.json')
    if action in ('verify', 'check'):
        record = read_receipt(receipt)
        align_station_helper(root, receipt, record, action)
        if action == 'check' and record and record['state'] in ('installing', 'rolling-back'):
            original_files_restored(root, record)
            return dict(version=component.VERSION, state='restore-detected', scheme=record['scheme'])
        if action == 'check' and record and record['state'] == 'installed' and original_files_restored(root, record):
            return dict(version=component.VERSION, state='restore-detected', scheme=record['scheme'])
        if action == 'verify' or (record and record['state'] == 'installed'):
            verify(root, record)
            return dict(version=component.VERSION, state='installed', files=len(record['files']))
        scheme, plans = component.plan(root)
        return dict(version=component.VERSION, state='ready', scheme=scheme, files=len(plans))
    with locked(state):
        record = read_receipt(receipt)
        align_station_helper(root, receipt, record, action)
        if action == 'previous-station':
            verify(root, record)
            return dict(version=component.VERSION, state='installed')
        if action == 'rollback':
            pending = rollback(root, state, receipt, record)
            return dict(version=component.VERSION, state='rolled-back', pending_reboot=pending)
        if record and record['state'] == 'installed':
            if not original_files_restored(root, record):
                verify(root, record)
                return dict(version=component.VERSION, state='installed', changed=False)
            # The normal Hub rollback restores portable system files independently.
            # Complete its restore before rebuilding the same component revision.
            rollback(root, state, receipt, record)
        if record and record['state'] != 'rolled-back':
            rollback(root, state, receipt, record)
        scheme, plans = component.plan(root)
        record = snapshot(root, state, plans)
        record['scheme'] = scheme
        write_receipt(receipt, record)
        try:
            for rel, plan in plans.items():
                dst = safe_path(root, rel)
                item = record['files'][rel]
                if file_hash(dst) != item['before']:
                    raise ValueError(f'File changed during installation: {rel}')
                if item['before'] == item['after']:
                    continue
                owner = (item['old_uid'], item['old_gid']) if item['before'] is not None else None
                replace(dst, plan.content, plan.mode, owner)
            record['state'] = 'installed'
            verify(root, record)
            write_receipt(receipt, record)
        except Exception:
            rollback(root, state, receipt, record)
            raise
        return dict(version=component.VERSION, state='installed', changed=True, scheme=scheme)


def execute_uplink(action, root):
    import addressing
    import uplink_overlay
    root = Path(root).resolve()
    if action == 'observe-address':
        # All files in this subprocess were checked against this release's pins.
        # A board without a connected STM32 retains its ordinary serial-based AP.
        report = addressing.observe(root)
        node = report.get('rs485_id')
        return dict(state='ready', address_observed=type(node) is int and 1 <= node <= 254)
    result = uplink_overlay.execute(action, root, execute_base, sys.modules[__name__])
    if action == 'install' and root == Path('/') and Path('/run/systemd/system').is_dir():
        # Hub restore enters here after selecting the new runtime. If the Core
        # was still coming up during installation, obtain a fresh observation
        # independently; AP startup never waits for the STM32.
        owner = addressing.serial(root)
        observation = addressing.read_json(root, addressing.STATE + '/observations-' + owner + '.json')
        node = observation.get('node')
        if type(node) is not int or not 1 <= node <= 254:
            subprocess.run(['systemctl', '--no-block', 'start', 'bmi30-uplink-address-observe.service',
                            'bmi30-uplink-address-observe.timer'], timeout=10, check=True)
    return result


def execute_handoff(action, root):
    import handoff_install
    return handoff_install.execute(action, root, execute_uplink, sys.modules[__name__])


def execute_peer(action, root):
    import peer_install
    return peer_install.execute(action, root, execute_handoff, sys.modules[__name__])


def execute_field(action, root):
    import field_install
    return field_install.execute(action, root, execute_peer, sys.modules[__name__])


def execute_guard(action, root):
    import field_update_install
    return field_update_install.execute(action, root, execute_field, sys.modules[__name__])


def execute_join(action, root):
    import peer_join_install
    return peer_join_install.execute(action, root, execute_guard, sys.modules[__name__])


def execute_continuity(action, root):
    import ap_continuity_install
    return ap_continuity_install.execute(action, root, execute_join, sys.modules[__name__])


def execute_standby(action, root):
    import managed_standby_install
    return managed_standby_install.execute(action, root, execute_continuity, sys.modules[__name__])


def execute_access(action, root):
    import access_forget_install
    return access_forget_install.execute(action, root, execute_standby, sys.modules[__name__])


def execute_previous_bluetooth(action, root):
    import peer_bluetooth_install
    return peer_bluetooth_install.execute(action, root, execute_access, sys.modules[__name__])


def execute_bluetooth(action, root):
    import peer_writer_install
    return peer_writer_install.execute(action, root, execute_previous_bluetooth, sys.modules[__name__])


def execute(action, root):
    import peer_component_lock
    import field_router_install
    def legacy_component(operation, location):
        return peer_component_lock.execute(operation, location, execute_bluetooth, sys.modules[__name__])
    return field_router_install.execute(action, root, legacy_component, sys.modules[__name__])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('check', 'install', 'verify', 'rollback', 'previous-station', 'previous-uplink', 'base-install', 'observe-address', 'previous-handoff', 'previous-peer', 'previous-field', 'previous-field-update', 'previous-join', 'previous-continuity', 'previous-standby', 'previous-forget', 'previous-bluetooth', 'previous-writer'))
    parser.add_argument('--root', type=Path, default=Path('/'))
    args = parser.parse_args()
    print(json.dumps(execute(args.action, args.root)))


if __name__ == '__main__':
    main()
