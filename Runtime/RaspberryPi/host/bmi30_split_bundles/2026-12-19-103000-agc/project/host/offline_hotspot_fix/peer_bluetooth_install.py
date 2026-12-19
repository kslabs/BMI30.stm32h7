"""Supplement the immutable 0.1.7 owners with a separate Bluetooth layer."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
import time

import access_forget_install as parent
import handoff_install
import owner_bindings
import peer_service_discovery as discovery
import peer_service_exchange_v2 as exchange

STATE = 'var/lib/bmi30-peer-bluetooth'
LIB = 'usr/local/lib/bmi30-peer-bluetooth/'
UNIT = 'bmi30-network.service'
DROP = 'etc/systemd/system/' + UNIT + '.d/zzzz-bmi30-peer-bluetooth.conf'
BLUEZ = 'opt/bmi30-network/bluez_service.py'
DISCOVERY = 'opt/bmi30-network/peer_service_discovery.py'
PREVIOUS = ('previous-bluetooth', *parent.PREVIOUS)


def selected(root):
    host = root / 'home/techaid/Documents/host'
    marker = host / 'bmi30_split_active_version.env'
    if not marker.is_file():
        return False
    names = re.findall(r'^BMI30_SPLIT_BUNDLE_ID=([A-Za-z0-9._-]+)$', marker.read_text(), re.M)
    return (len(names) == 1 and names[0] not in ('.', '..')
            and (host / 'bmi30_split_bundles' / names[0]
                 / 'project/host/offline_hotspot_fix/peer_bluetooth_install.py').is_file())


@contextmanager
def parent_view(overrides=None, *, child_present=False):
    """Adapt only this short-lived component process, never installed parents.

    The unchanged 0.1.7 producer must reproduce its original receipt while a
    newer unit drop-in and namespace are present. Its complete global files
    are still checked by its original code. Our own native reconciliation and
    readback prove the three narrowly overridden runtime destinations.
    """
    documents, reconcile, reload = parent.binding_documents, parent.reconcile_bindings, parent.reload_owner
    def inherited(root, unit, projected, legacy):
        return [(name, body) for name, body in documents(root, unit, projected, legacy) if name != DROP]
    def native(root, unit, docs, bindings, replacements, *, ready=False):
        return reconcile(root, unit, docs, bindings, replacements,
                         ready=ready or (child_present and unit == UNIT))
    def refresh(root, expected, legacy, changed, *, removing=False):
        expected = {unit: dict(paths) for unit, paths in expected.items()}
        if child_present and overrides and UNIT in expected:
            expected[UNIT].update(overrides)
        return reload(root, expected, legacy, changed, removing=removing)
    parent.binding_documents, parent.reconcile_bindings, parent.reload_owner = inherited, native, refresh
    try:
        yield
    finally:
        parent.binding_documents, parent.reconcile_bindings, parent.reload_owner = documents, reconcile, reload


def plan(root, base, legacy):
    with parent_view(child_present=True):
        previous = parent.planned(root, base, legacy)
    bluez = legacy.safe_path(root, BLUEZ).read_bytes()
    raw_bluetooth = parent.uplink_overlay.plan(root, base, legacy)[parent.MAIN_BLUETOOTH]
    # The original 0.1.7 copies remain global, receipt-owned and untouched.
    files = {
        LIB + 'bluez-parent.py': bluez,
        LIB + 'bluez_service.py': discovery.render_bluez(bluez),
        LIB + 'bluetooth-parent.py': previous[parent.LIB + 'bluetooth_transport.py'],
        LIB + 'bluetooth_transport.py': exchange.render_bluetooth(raw_bluetooth),
        LIB + 'exchange-parent.py': previous[parent.EXCHANGE],
        LIB + 'peer_service_exchange.py': Path(exchange.__file__).read_bytes(),
        DISCOVERY: Path(discovery.__file__).read_bytes(),
    }
    old_drop = 'etc/systemd/system/' + UNIT + '.d/zzz-bmi30-radio-access.conf'
    inherited = owner_bindings.effective([previous[old_drop]])
    protect_sources(inherited)
    replacements = {'/' + BLUEZ: '/' + LIB + 'bluez_service.py',
                    '/' + parent.MAIN_BLUETOOTH: '/' + LIB + 'bluetooth_transport.py',
                    '/' + parent.EXCHANGE: '/' + LIB + 'peer_service_exchange.py'}
    originals = {'/' + BLUEZ: bluez, '/' + parent.MAIN_BLUETOOTH: files[LIB + 'bluetooth-parent.py'],
                 '/' + parent.EXCHANGE: files[LIB + 'exchange-parent.py']}
    parent.authorize_bindings(root, inherited, originals, previous, legacy)
    files[DROP] = owner_bindings.render(inherited, replacements) + b'Environment=PYTHONDONTWRITEBYTECODE=1\n'
    return files, previous, inherited, replacements


def protect_sources(bindings):
    """Refuse foreign views of every new import and private bind source."""
    helper, private = '/' + DISCOVERY, '/' + LIB.rstrip('/')
    for binding in bindings:
        destination = binding.destination.rstrip('/') or '/'
        if (destination == helper or helper.startswith(destination.rstrip('/') + '/')
                or destination == private or destination.startswith(private + '/')
                or private.startswith(destination.rstrip('/') + '/')):
            raise ValueError('Foreign binding hides Bluetooth runtime source: ' + binding.destination)


def overrides(hashes):
    return {BLUEZ: hashes[LIB + 'bluez_service.py'],
            parent.MAIN_BLUETOOTH: hashes[LIB + 'bluetooth_transport.py'],
            parent.EXCHANGE: hashes[LIB + 'peer_service_exchange.py'],
            DISCOVERY: hashes[DISCOVERY]}


def live_readback(root, expected, legacy):
    """Verify the running import view without restarting or touching radios."""
    if root != Path('/') or not Path('/run/systemd/system').is_dir():
        return
    def field(key):
        return subprocess.check_output(['systemctl', 'show', UNIT, '--value', '-p', key],
                                       text=True, timeout=10).strip()
    deadline = time.monotonic() + 8
    while True:
        pid = int(field('MainPID'))
        actual = {name: legacy.file_hash(Path('/proc') / str(pid) / 'root' / name) if pid else None
                  for name in expected}
        if pid and int(field('MainPID')) == pid and actual == expected and field('ActiveState') == 'active':
            return
        if time.monotonic() >= deadline:
            name = next((name for name in expected if actual[name] != expected[name]), next(iter(expected)))
            raise ValueError('Bluetooth runtime namespace differs: PID=' + str(pid) + ' path=/' + name
                             + ' expected=' + expected[name] + ' actual=' + str(actual[name]))
        time.sleep(.1)


def native_check(root, inherited, replacements, legacy, *, ready=False):
    # Gather the complete parent list including 0.1.7's own reset, but exclude
    # our child reset. The original parent helper intentionally hides its own
    # drop-in, so add that protected input explicitly.
    docs = [(name, body) for name, body in parent.binding_documents(root, UNIT, {}, legacy) if name != DROP]
    old_drop = 'etc/systemd/system/' + UNIT + '.d/zzz-bmi30-radio-access.conf'
    if legacy.safe_path(root, old_drop).is_file():
        docs.append((old_drop, legacy.safe_path(root, old_drop).read_bytes()))
    # This layer represents the parent's own reset too; the parent's native
    # checker deliberately excludes that path and cannot be reused here.
    if legacy.safe_path(root, DROP).is_file():
        docs.append((DROP, legacy.safe_path(root, DROP).read_bytes()))
    if root != Path('/') or ready or not Path('/run/systemd/system').is_dir():
        return
    values = {key: subprocess.check_output(['systemctl', 'show', UNIT, '--value', '-p', key],
                                           text=True, timeout=10).strip()
              for key in ('FragmentPath', 'DropInPaths', 'BindPaths', 'BindReadOnlyPaths')}
    if {values['FragmentPath'], *values['DropInPaths'].split()} != {'/' + name for name, _ in docs}:
        raise ValueError('Bluetooth inherited native unit paths differ')
    actual = owner_bindings.normalize((*owner_bindings.parse_property(values['BindPaths'], readonly=False, native=True),
                                      *owner_bindings.parse_property(values['BindReadOnlyPaths'], readonly=True, native=True)))
    desired = owner_bindings.effective([owner_bindings.render(inherited, replacements)])
    if actual not in (owner_bindings.normalize(inherited), owner_bindings.normalize(desired)):
        raise ValueError('Bluetooth native binding list differs')


def write_files(root, state, receipt, files, legacy):
    hashes = {name: legacy.digest(body) for name, body in files.items()}
    with legacy.locked(state):
        missing = handoff_install.checked(root, receipt, hashes, legacy)
        if not receipt.exists():
            legacy.write_receipt(receipt, hashes)
        for name in missing:
            path = legacy.safe_path(root, name)
            path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            if os.name == 'posix' and (path.parent.stat().st_uid != os.geteuid() or path.parent.stat().st_mode & 0o022):
                raise ValueError('Untrusted Bluetooth overlay directory')
            legacy.replace(path, files[name], 0o644)
        if handoff_install.checked(root, receipt, hashes, legacy):
            raise ValueError('Bluetooth overlay readback failed')
    return hashes, bool(missing)


def remove(root, state, receipt, files, legacy):
    hashes = {name: legacy.digest(body) for name, body in files.items()}
    with legacy.locked(state):
        handoff_install.checked(root, receipt, hashes, legacy)
        drop = legacy.safe_path(root, DROP)
        if drop.exists():
            drop.unlink(); legacy.sync_directory(drop.parent)
        expected = parent.owner_hashes(root, legacy)
        expected[UNIT][BLUEZ] = hashes[LIB + 'bluez-parent.py']
        parent.reload_owner(root, {UNIT: expected[UNIT]}, legacy, True, removing=True)
        for name in sorted(set(hashes) - {DROP}):
            path = legacy.safe_path(root, name)
            if path.exists():
                path.unlink(); legacy.sync_directory(path.parent)
        receipt.unlink(); legacy.sync_directory(state)


def execute(action, root, previous, legacy):
    root = Path(root).resolve(strict=True)
    state = legacy.safe_path(root, STATE)
    receipt = legacy.safe_path(root, STATE + '/files.json')
    if action in ('check', 'verify', 'install'):
        # Do this before the parent callback: it may repair files or restart
        # owners. Our own reset is receipt-checked separately, never mistaken
        # for an inherited foreign binding.
        with parent_view():
            documents = parent.binding_documents(root, UNIT, {}, legacy)
        protect_sources(owner_bindings.effective([body for _, body in documents]))
    if action in PREVIOUS:
        if receipt.is_file():
            files, _, _, _ = plan(root, {'state': 'installed'}, legacy)
            remove(root, state, receipt, files, legacy)
        if action == 'previous-bluetooth':
            return {'state': 'rolled-back'}
        return previous(action, root)
    child_present = receipt.is_file()
    current = None
    repaired = False
    if child_present:
        current = plan(root, {'state': 'installed'}, legacy)
        hashes = {name: legacy.digest(body) for name, body in current[0].items()}
        missing = handoff_install.checked(root, receipt, hashes, legacy)
        if action == 'install':
            native_check(root, current[2], current[3], legacy)
            hashes, repaired = write_files(root, state, receipt, current[0], legacy)
        with parent_view(overrides(hashes), child_present=True):
            base = previous(action, root)
    else:
        base = previous(action, root)
    if action not in ('check', 'verify', 'install') or base.get('state') == 'restore-detected':
        return base
    if action == 'install' and not selected(root):
        return base
    files, _, inherited, replacements = current or plan(root, base, legacy)
    hashes = {name: legacy.digest(body) for name, body in files.items()}
    missing = handoff_install.checked(root, receipt, hashes, legacy)
    if action != 'install':
        if action == 'verify' and missing:
            raise ValueError('Bluetooth recovery layer is incomplete')
        native_check(root, inherited, replacements, legacy, ready=base.get('state') == 'ready')
        if action == 'verify':
            expected = parent.owner_hashes(root, legacy)[UNIT]
            expected.update(overrides(hashes))
            live_readback(root, expected, legacy)
        return dict(base, peer_bluetooth='ready' if missing else 'installed')
    native_check(root, inherited, replacements, legacy)
    hashes, changed = write_files(root, state, receipt, files, legacy)
    changed = changed or repaired
    expected = parent.owner_hashes(root, legacy)
    expected[UNIT].update(overrides(hashes))
    # This child changes only imported code, with no station/AP/radio policy.
    parent.reload_owner(root, {UNIT: expected[UNIT]}, legacy, changed, removing=True)
    return dict(base, peer_bluetooth='installed', changed=changed or base.get('changed', False))
