"""Bind only the durable Session.send owner; preserve all Bluetooth parents."""
from contextlib import contextmanager
from pathlib import Path
import re
import subprocess

import peer_bluetooth_install as child
import peer_writer_durability as writer
import handoff_install
import owner_bindings

STATE = 'var/lib/bmi30-peer-writer'
LIB = 'usr/local/lib/bmi30-peer-writer/'
UNIT = child.UNIT
TARGET = child.parent.MAIN_BLUETOOTH
DROP = 'etc/systemd/system/' + UNIT + '.d/zzzzz-bmi30-peer-writer.conf'
PREVIOUS = ('previous-writer', *child.PREVIOUS)


@contextmanager
def parent_view(runtime_hash=None, *, active=False):
    docs, native, overrides, refresh = (child.parent.binding_documents, child.native_check,
                                       child.overrides, child.parent.reload_owner)
    def documents(root, unit, projected, legacy):
        return [(name, body) for name, body in docs(root, unit, projected, legacy) if name != DROP]
    def reconcile(root, inherited, replacements, legacy, *, ready=False):
        return native(root, inherited, replacements, legacy, ready=ready or active)
    def imported(hashes):
        result = overrides(hashes)
        if active and runtime_hash:
            result[TARGET] = runtime_hash
        return result
    def reload(root, expected, legacy, changed, *, removing=False):
        expected = {unit: dict(paths) for unit, paths in expected.items()}
        if active and runtime_hash and UNIT in expected:
            expected[UNIT][TARGET] = runtime_hash
        return refresh(root, expected, legacy, changed, removing=removing)
    child.parent.binding_documents, child.native_check = documents, reconcile
    child.overrides, child.parent.reload_owner = imported, reload
    try:
        yield
    finally:
        child.parent.binding_documents, child.native_check = docs, native
        child.overrides, child.parent.reload_owner = overrides, refresh


def protect(bindings):
    prefix = '/' + LIB.rstrip('/')
    for binding in bindings:
        destination = binding.destination.rstrip('/') or '/'
        if (destination == prefix or destination.startswith(prefix + '/')
                or prefix.startswith(destination.rstrip('/') + '/')):
            raise ValueError('Foreign binding hides durable Bluetooth source: ' + binding.destination)


def selected(root):
    host = root / 'home/techaid/Documents/host'
    marker = host / 'bmi30_split_active_version.env'
    if not marker.is_file(): return False
    names = re.findall(r'^BMI30_SPLIT_BUNDLE_ID=([A-Za-z0-9._-]+)$', marker.read_text(), re.M)
    return (len(names) == 1 and names[0] not in ('.', '..')
            and (host / 'bmi30_split_bundles' / names[0]
                 / 'project/host/offline_hotspot_fix/peer_writer_install.py').is_file())


def plan(root, base, legacy):
    with parent_view(active=True):
        previous, _, _, _ = child.plan(root, base, legacy)
    original = previous[child.LIB + 'bluetooth_transport.py']
    files = {LIB + 'bluetooth-parent.py': original,
             LIB + 'bluetooth_transport.py': writer.render(original)}
    inherited = owner_bindings.effective([previous[child.DROP]])
    protect(inherited)
    replacements = {'/' + TARGET: '/' + LIB + 'bluetooth_transport.py'}
    # All inherited destinations come from the unchanged, receipt-checked
    # predecessor recipe. Keep its helper/private/config mounts byte-exact.
    files[DROP] = owner_bindings.render(inherited, replacements) + b'Environment=PYTHONDONTWRITEBYTECODE=1\n'
    return files, previous, inherited, replacements


def native_check(root, inherited, replacements, legacy):
    with parent_view():
        docs = child.parent.binding_documents(root, UNIT, {}, legacy)
    for name in ('etc/systemd/system/' + UNIT + '.d/zzz-bmi30-radio-access.conf', DROP):
        path = legacy.safe_path(root, name)
        if path.is_file(): docs.append((name, path.read_bytes()))
    if root != Path('/') or not Path('/run/systemd/system').is_dir(): return
    values = {key: subprocess.check_output(['systemctl', 'show', UNIT, '--value', '-p', key],
                                          text=True, timeout=10).strip()
              for key in ('FragmentPath', 'DropInPaths', 'BindPaths', 'BindReadOnlyPaths')}
    if {values['FragmentPath'], *values['DropInPaths'].split()} != {'/' + name for name, _ in docs}:
        raise ValueError('Durable Bluetooth inherited native unit paths differ')
    actual = owner_bindings.normalize((*owner_bindings.parse_property(values['BindPaths'], readonly=False, native=True),
                                      *owner_bindings.parse_property(values['BindReadOnlyPaths'], readonly=True, native=True)))
    desired = owner_bindings.effective([owner_bindings.render(inherited, replacements)])
    if actual not in (owner_bindings.normalize(inherited), owner_bindings.normalize(desired)):
        raise ValueError('Durable Bluetooth native binding list differs')


def expected(root, previous, legacy):
    wanted = child.parent.owner_hashes(root, legacy)[UNIT]
    wanted.update(child.overrides({name: legacy.digest(body) for name, body in previous.items()}))
    return wanted


def remove(root, state, receipt, files, previous, legacy):
    hashes = {name: legacy.digest(body) for name, body in files.items()}
    with legacy.locked(state):
        handoff_install.checked(root, receipt, hashes, legacy)
        drop = legacy.safe_path(root, DROP)
        if drop.exists(): drop.unlink(); legacy.sync_directory(drop.parent)
        child.parent.reload_owner(root, {UNIT: expected(root, previous, legacy)}, legacy, True, removing=True)
        for name in sorted(set(hashes) - {DROP}):
            path = legacy.safe_path(root, name)
            if path.exists(): path.unlink(); legacy.sync_directory(path.parent)
        receipt.unlink(); legacy.sync_directory(state)


def execute(action, root, previous_execute, legacy):
    root = Path(root).resolve(strict=True)
    state = legacy.safe_path(root, STATE)
    receipt = legacy.safe_path(root, STATE + '/files.json')
    active = receipt.is_file()
    with parent_view():
        docs = child.parent.binding_documents(root, UNIT, {}, legacy)
    protect(owner_bindings.effective([body for _, body in docs]))
    if not active and legacy.safe_path(root, DROP).exists():
        raise ValueError('Unowned durable Bluetooth binding')
    if action in PREVIOUS:
        if active:
            files, parent_files, _, _ = plan(root, {'state': 'installed'}, legacy)
            remove(root, state, receipt, files, parent_files, legacy)
        return {'state': 'rolled-back'} if action == 'previous-writer' else previous_execute(action, root)
    current = None
    repaired = False
    if active:
        current = plan(root, {'state': 'installed'}, legacy)
        files, _, inherited, replacements = current
        hashes = {name: legacy.digest(body) for name, body in files.items()}
        handoff_install.checked(root, receipt, hashes, legacy)
        native_check(root, inherited, replacements, legacy)
        if action == 'install':
            hashes, repaired = child.write_files(root, state, receipt, files, legacy)
        with parent_view(hashes[LIB + 'bluetooth_transport.py'], active=True):
            base = previous_execute(action, root)
    else:
        base = previous_execute(action, root)
    if action not in ('check', 'verify', 'install') or base.get('state') == 'restore-detected': return base
    if action == 'install' and not selected(root): return base
    files, parent_files, inherited, replacements = current or plan(root, base, legacy)
    hashes = {name: legacy.digest(body) for name, body in files.items()}
    missing = handoff_install.checked(root, receipt, hashes, legacy)
    native_check(root, inherited, replacements, legacy)
    wanted = expected(root, parent_files, legacy)
    wanted[TARGET] = hashes[LIB + 'bluetooth_transport.py']
    if action != 'install':
        if action == 'verify':
            if missing: raise ValueError('Durable Bluetooth layer is incomplete')
            child.live_readback(root, wanted, legacy)
        return dict(base, peer_writer='ready' if missing else 'installed')
    hashes, changed = child.write_files(root, state, receipt, files, legacy)
    changed = changed or repaired
    child.parent.reload_owner(root, {UNIT: wanted}, legacy, changed, removing=True)
    return dict(base, peer_writer='installed', changed=changed or base.get('changed', False))
