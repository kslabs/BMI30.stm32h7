"""Bind the corrected forget action without changing earlier component receipts."""
import os
from pathlib import Path
import re
import subprocess
import time

import access_forget_policy
import handoff_install
import radio_access_policy
import peer_always_join
import peer_router_offer
import peer_service_transport
import peer_service_exchange
import peer_uplink_memory
import peer_install
import owner_bindings
import managed_standby_install
import antenna_peer_transport
import uplink_overlay
import ap_continuity_install

STATE = 'var/lib/bmi30-access-forget'
SRC = 'usr/local/lib/bmi30-access-forget/access.py'
DST = 'opt/bmi30-network/access.py'
UNIT = 'bmi30-access.service'
DROP = 'etc/systemd/system/bmi30-access.service.d/zzz-bmi30-access-forget.conf'
LIB = 'usr/local/lib/bmi30-radio-access/'
HELPER = 'opt/bmi30-network/radio_access_policy.py'
OFFER = 'opt/bmi30-network/peer_router_offer.py'
MEMORY = 'opt/bmi30-network/peer_uplink_memory.py'
EXCHANGE = 'opt/bmi30-network/peer_service_exchange.py'
COMM = 'opt/bmi30-network/communication_recovery.py'
NETWORK = 'opt/bmi30-network/network.py'
MAIN_NETWORK = ap_continuity_install.LIB + 'network.py'
MAIN_SERVICE = ap_continuity_install.LIB + 'service.py'
MAIN_PEER = ap_continuity_install.LIB + 'wifi_peer_bootstrap.py'
MAIN_TRANSPORT = peer_install.LIB + 'transport_policy.py'
MAIN_BLUETOOTH = uplink_overlay.LIB + 'bluetooth_transport.py'
ANTENNA = 'opt/bmi30-antenna-auto/daemon.py'
ANTENNA_UNIT = 'bmi30-antenna-auto.service'
PREPARE = 'bmi30-radio-access-prepare.service'
PREPARE_FILE = 'etc/systemd/system/' + PREPARE
OWNERS = ('bmi30-access.service', 'bmi30-network.service', 'bmi30-hotspot-info.service',
          'bmi30-channel-policy.service', 'bmi30-communication-recovery.service')
PREVIOUS = ('previous-forget', 'previous-standby', 'previous-continuity', 'previous-join',
            'previous-field-update', 'previous-field', 'previous-peer', 'previous-handoff',
            'previous-uplink', 'rollback')


def binding_documents(root, unit, projected, legacy):
    """Read every representable inherited owner, without our overlay drop-in.

    Parent component projections make check-before-install identical to the
    installed state. Native reconciliation below detects generator/control
    paths or unsupported precedence instead of dropping a foreign binding.
    """
    bases = ('etc/systemd/system', 'run/systemd/system', 'usr/local/lib/systemd/system',
             'usr/lib/systemd/system', 'lib/systemd/system')
    own = {DROP, *('etc/systemd/system/' + owner + '.d/zzz-bmi30-radio-access.conf' for owner in (*OWNERS, unit))}

    def content(name):
        if name in projected:
            return projected[name]
        path = legacy.safe_path(root, name)
        info = path.stat()
        if os.name == 'posix' and (info.st_uid != os.geteuid() or info.st_mode & 0o022):
            raise ValueError('Untrusted inherited unit file: ' + name)
        if info.st_size > 1048576:
            raise ValueError('Inherited unit file is too large: ' + name)
        return path.read_bytes()

    def existing(name):
        return name in projected or (root / name).is_file()

    roots = []
    seen = set()
    for base in bases:
        directory = root / base
        if directory.exists():
            resolved = directory.resolve()
            if resolved in seen:
                continue  # /lib is commonly an alias of /usr/lib.
            seen.add(resolved)
        roots.append(base)
    fragments = [base + '/' + unit for base in roots if existing(base + '/' + unit)]
    if not fragments:
        raise ValueError('Missing inherited owner unit: ' + unit)
    documents = [(fragments[0], content(fragments[0]))]
    stem, suffix = unit.rsplit('.', 1)
    folders = [suffix + '.d', *(stem[:index + 1] + '.' + suffix + '.d'
                               for index, character in enumerate(stem) if character == '-'), unit + '.d']
    choices = {}
    for folder in folders:
        for priority, base in enumerate(roots):
            directory = root / base / folder
            names = {path.name for path in directory.glob('*.conf')}
            names.update(Path(name).name for name in projected
                         if str(Path(name).parent.as_posix()) == base + '/' + folder and name.endswith('.conf'))
            for name in names:
                relative = base + '/' + folder + '/' + name
                if relative in own:
                    continue
                if name in choices and choices[name][0] != folder:
                    raise ValueError('Ambiguous inherited drop-in precedence: ' + name)
                current = choices.get(name)
                if current is None or priority < current[1]:
                    choices[name] = (folder, priority, relative)
    documents.extend((entry[2], content(entry[2])) for _, entry in sorted(choices.items()))
    return documents


def reconcile_bindings(root, unit, documents, inherited, replacements, *, ready=False):
    """Compare native systemd's complete binding view before any own writes."""
    desired = owner_bindings.effective([owner_bindings.render(inherited, replacements)])
    if root != Path('/') or ready or not Path('/run/systemd/system').is_dir():
        return desired
    values = {}
    for key in ('FragmentPath', 'DropInPaths', 'BindPaths', 'BindReadOnlyPaths'):
        values[key] = subprocess.check_output(['systemctl', 'show', unit, '--value', '-p', key],
                                               text=True, timeout=10).strip()
    actual_paths = {values['FragmentPath'], *values['DropInPaths'].split()}
    known_paths = {'/' + name for name, _ in documents}
    own = {'/' + DROP, *('/etc/systemd/system/' + owner + '.d/zzz-bmi30-radio-access.conf' for owner in (*OWNERS, unit))}
    if actual_paths - own != known_paths:
        raise ValueError('Inherited unit paths cannot be represented safely: ' + unit)
    actual = owner_bindings.normalize((*owner_bindings.parse_property(values['BindPaths'], readonly=False, native=True),
                                      *owner_bindings.parse_property(values['BindReadOnlyPaths'], readonly=True, native=True)))
    if actual not in (owner_bindings.normalize(inherited), owner_bindings.normalize(desired)):
        raise ValueError('Native inherited bindings differ from protected unit inputs: ' + unit)
    return desired


def authorize_bindings(root, inherited, parents, projected, legacy):
    """Keep foreign mounts; refuse an unverified replacement/ancestor view."""
    helpers = {HELPER, OFFER, MEMORY, EXCHANGE}
    targets = set(parents) | {'/' + name for name in helpers}
    for binding in inherited:
        destination = binding.destination
        if destination in {'/' + name for name in helpers}:
            raise ValueError('Foreign binding hides a new runtime helper: ' + destination)
        if any(target.startswith(destination.rstrip('/') + '/') for target in targets):
            if binding.source != destination:
                raise ValueError('Foreign ancestor binding hides runtime sources: ' + destination)
        if destination not in parents:
            continue
        name = binding.source.removeprefix('/')
        source = projected[name] if name in projected else legacy.safe_path(root, name).read_bytes()
        if source != parents[destination]:
            raise ValueError('Unverified inherited implementation binding: ' + destination)


def selected(root):
    host = root / 'home/techaid/Documents/host'
    marker = host / 'bmi30_split_active_version.env'
    if not marker.is_file():
        return False
    names = re.findall(r'^BMI30_SPLIT_BUNDLE_ID=([A-Za-z0-9._-]+)$', marker.read_text(), re.M)
    return (len(names) == 1 and names[0] not in ('.', '..')
            and (host / 'bmi30_split_bundles' / names[0]
                 / 'project/host/offline_hotspot_fix/access_forget_install.py').is_file())


def planned(root, base, legacy):
    pending = {}
    record = legacy.read_receipt(legacy.safe_path(root, legacy.STATE + '/receipt.json'))
    scheme = (record or {}).get('scheme') or base.get('scheme')
    if base.get('state') == 'ready':
        scheme, pending = legacy.component.plan(root)

    def source(name):
        return pending[name].content if name in pending else legacy.safe_path(root, name).read_bytes()

    # The 0.2.4 service already binds the uplink's dynamic AP-address copy.
    # Render that effective owner, never restore its old hard-coded 10.42 IP.
    uplink = uplink_overlay.plan(root, base, legacy)
    access = source(DST)
    if scheme == 'network-0.2.4':
        access = uplink[uplink_overlay.LIB + 'access.py']
    corrected = access_forget_policy.render(access)
    parents = ap_continuity_install.planned(root, base, legacy)
    main = parents[MAIN_NETWORK]
    service = parents[MAIN_SERVICE]
    peer = parents[MAIN_PEER]
    transport = peer_install.planned(root, base, legacy)[MAIN_TRANSPORT]
    bluetooth = uplink[MAIN_BLUETOOTH]
    projected = {name: item.content for name, item in pending.items()} | uplink
    if scheme in managed_standby_install.SCHEMES:
        projected.update(managed_standby_install.files())
    communication = source(COMM)
    if legacy.digest(communication) not in radio_access_policy.COMM_PARENTS:
        # A portal subprocess can inherit its communication-only bind. Keep
        # the pinned parent as an owned input, and accept the mapped body only
        # when it is exactly our rendering of that immutable parent.
        parent = legacy.safe_path(root, LIB + 'communication-parent.py')
        if not parent.is_file() or legacy.digest(parent.read_bytes()) not in radio_access_policy.COMM_PARENTS:
            raise ValueError('Unrecognized communication recovery source')
        original = parent.read_bytes()
        if communication != radio_access_policy.render_communication(original):
            raise ValueError('Unexpected mapped communication recovery owner')
        communication = original
    files = {
        HELPER: Path(radio_access_policy.__file__).read_bytes(),
        OFFER: Path(peer_router_offer.__file__).read_bytes(),
        MEMORY: Path(peer_uplink_memory.__file__).read_bytes(),
        EXCHANGE: Path(peer_service_exchange.__file__).read_bytes(),
        LIB + 'access-parent.py': access,
        SRC: corrected,
        LIB + 'network-parent.py': main,
        LIB + 'network-main.py': peer_router_offer.render_network(radio_access_policy.render_network(main)),
        LIB + 'service-parent.py': service,
        LIB + 'service.py': peer_router_offer.render_service(service),
        LIB + 'peer-parent.py': peer,
        LIB + 'wifi_peer_bootstrap.py': peer_router_offer.render_peer_bootstrap(peer_always_join.render(peer)),
        LIB + 'transport-parent.py': transport,
        LIB + 'transport_policy.py': peer_service_transport.render(transport),
        LIB + 'bluetooth-parent.py': bluetooth,
        LIB + 'bluetooth_transport.py': peer_service_exchange.render_bluetooth(bluetooth),
        LIB + 'communication-parent.py': communication,
        LIB + 'communication_recovery.py': radio_access_policy.render_communication(communication),
    }
    common = '[Unit]\nWants=' + PREPARE + '\nAfter=' + PREPARE + '\n\n'
    owners = list(OWNERS)
    antenna = legacy.safe_path(root, ANTENNA)
    if antenna.is_file():
        original = antenna.read_bytes()
        files[LIB + 'antenna-parent.py'] = original
        files[LIB + 'antenna-daemon.py'] = antenna_peer_transport.render(original)
        owners.append(ANTENNA_UNIT)
    for owner in owners:
        replacements = {'/' + COMM: '/' + LIB + 'communication_recovery.py'}
        originals = {'/' + COMM: communication}
        if owner == UNIT:
            replacements['/' + DST] = '/' + SRC
            originals['/' + DST] = access
            path = DROP
        else:
            path = 'etc/systemd/system/' + owner + '.d/zzz-bmi30-radio-access.conf'
        if owner == 'bmi30-network.service':
            for destination, filename, original in ((MAIN_NETWORK, 'network-main.py', main),
                    (MAIN_SERVICE, 'service.py', service), (MAIN_PEER, 'wifi_peer_bootstrap.py', peer),
                    (MAIN_TRANSPORT, 'transport_policy.py', transport),
                    (MAIN_BLUETOOTH, 'bluetooth_transport.py', bluetooth)):
                replacements['/' + destination] = '/' + LIB + filename
                originals['/' + destination] = original
        if owner == ANTENNA_UNIT:
            replacements = {'/' + ANTENNA: '/' + LIB + 'antenna-daemon.py'}
            originals = {'/' + ANTENNA: files[LIB + 'antenna-parent.py']}
        documents = binding_documents(root, owner, projected, legacy)
        inherited = owner_bindings.effective([body for _, body in documents])
        authorize_bindings(root, inherited, originals, projected, legacy)
        reconcile_bindings(root, owner, documents, inherited, replacements, ready=base.get('state') == 'ready')
        text = common + owner_bindings.render(inherited, replacements).decode()
        text += 'Environment=PYTHONDONTWRITEBYTECODE=1\n'
        files[path] = text.encode()
    files[PREPARE_FILE] = ('''[Unit]
Description=BMI30 durable radio choice and unconditional wired access
After=local-fs.target bmi30-usb-adopt.service
Before=bmi30-channel-policy.service NetworkManager.service bmi30-hotspot.service bmi30-primary-ap.service bmi30-always-hotspot-prepare.service
RequiresMountsFor=/home/techaid/Documents/host

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -IB /''' + HELPER + ''' --prepare
RemainAfterExit=yes
TimeoutStartSec=40
''').encode()
    files['etc/systemd/system/NetworkManager.service.d/zz-bmi30-radio-access.conf'] = (
        '[Unit]\nWants=' + PREPARE + '\nAfter=' + PREPARE
        + '\n\n[Service]\nExecStartPost=-/usr/bin/nmcli device set eth0 managed yes autoconnect yes\n').encode()
    for owner in ('bmi30-hotspot.service', 'bmi30-primary-ap.service', 'bmi30-always-hotspot-prepare.service'):
        existing = any((root / parent / owner).is_file() for parent in ('etc/systemd/system', 'usr/lib/systemd/system', 'lib/systemd/system'))
        if not existing:
            continue
        files['etc/systemd/system/' + owner + '.d/zzz-bmi30-radio-access.conf'] = (
            '[Unit]\nWants=' + PREPARE + '\nAfter=' + PREPARE
            + '\n\n[Service]\nExecCondition=/usr/bin/python3 -IB /' + HELPER + ' --require-radio\n').encode()
    return files


def reload_owner(root, expected, legacy, changed, *, removing=False):
    if root != Path('/') or not Path('/run/systemd/system').is_dir():
        return

    def field(unit, key):
        return subprocess.check_output(['systemctl', 'show', unit, '--value', '-p', key],
                                       text=True, timeout=10).strip()

    def observed(unit, wanted):
        pid = int(field(unit, 'MainPID'))
        actual = {path: legacy.file_hash(Path('/proc') / str(pid) / 'root' / path) if pid else None for path in wanted}
        stable = pid > 0 and int(field(unit, 'MainPID')) == pid
        return pid, actual, stable

    owners = [owner for owner in expected if owner != 'bmi30-network.service']
    if 'bmi30-network.service' in expected:
        owners.append('bmi30-network.service')
    if changed or any(field(owner, 'NeedDaemonReload') == 'yes' for owner in owners):
        subprocess.run(['systemctl', 'daemon-reload'], check=True, timeout=25)
    if not removing:
        subprocess.run(['/usr/bin/python3', '-IB', '/' + HELPER, '--prepare'], check=True, timeout=45)
        subprocess.run(['nmcli', 'connection', 'reload'], check=True, timeout=20)
        # A late-enumerated Ethernet controller must not turn a successful
        # update (or NetworkManager startup) into a failure. Its disk profiles
        # already permit autoconnect, and the NM startup hook repeats this.
        subprocess.run(['nmcli', 'device', 'set', 'eth0', 'managed', 'yes', 'autoconnect', 'yes'], check=False, timeout=20)
    for owner in owners:
        wanted = expected[owner]
        # An exited boot oneshot has no process to refresh. Its next invocation
        # receives the new namespace after daemon-reload.
        if field(owner, 'ActiveState') in ('active', 'activating', 'reloading') and int(field(owner, 'MainPID')):
            _, actual, stable = observed(owner, wanted)
            if changed or not stable or actual != wanted:
                subprocess.run(['systemctl', 'try-restart', owner], check=True, timeout=60)
                deadline = time.monotonic() + 8
                while True:
                    pid, actual, stable = observed(owner, wanted)
                    if stable and actual == wanted:
                        break
                    if time.monotonic() >= deadline:
                        path = next((path for path in wanted if actual[path] != wanted[path]), next(iter(wanted)))
                        raise RuntimeError('Runtime mapping failed in ' + owner + ' PID=' + str(pid)
                                           + ' path=/' + path + ' expected=' + wanted[path] + ' actual=' + str(actual[path]))
                    time.sleep(.1)


def remove(root, state, receipt, hashes, legacy):
    if not receipt.is_file():
        return
    if not radio_access_policy.enabled(root / 'var/lib/bmi30-access/settings.json'):
        raise ValueError('Turn Wi-Fi radio on before rolling back radio access control')
    with legacy.locked(state):
        handoff_install.checked(root, receipt, hashes, legacy)
        if root == Path('/') and Path('/run/systemd/system').is_dir():
            subprocess.run(['systemctl', 'stop', PREPARE], check=False, timeout=20)
        drops = sorted(name for name in hashes if '/systemd/system/' in name)
        for name in drops:
            path = legacy.safe_path(root, name)
            if path.exists():
                path.unlink()
                legacy.sync_directory(path.parent)
        # A caller may still see a service's old bind namespace after its
        # drop-ins were removed. Prove the restarted owner against the pinned
        # pre-overlay input, never a caller's still-mapped destination bytes.
        expected = owner_hashes(root, legacy, removing=True)
        reload_owner(root, expected, legacy, True, removing=True)
        for name in sorted(set(hashes) - set(drops)):
            path = legacy.safe_path(root, name)
            if path.exists():
                path.unlink()
                legacy.sync_directory(path.parent)
        receipt.unlink()
        legacy.sync_directory(state)


def execute(action, root, previous, legacy):
    root = Path(root).resolve(strict=True)
    state = legacy.safe_path(root, STATE)
    receipt = legacy.safe_path(state, 'files.json')
    # Removal must run before the underlying Wi-Fi layers are restored.
    if action in PREVIOUS:
        if receipt.is_file():
            files = planned(root, {'state': 'installed'}, legacy)
            hashes = {name: legacy.digest(body) for name, body in files.items()}
            remove(root, state, receipt, hashes, legacy)
        if action == 'previous-forget':
            return {'state': 'rolled-back'}
    base = previous(action, root)
    if action not in ('check', 'install', 'verify') or base.get('state') == 'restore-detected':
        return base
    if action == 'install' and not selected(root):
        return base
    files = planned(root, base, legacy)
    hashes = {name: legacy.digest(body) for name, body in files.items()}
    if action != 'install':
        missing = handoff_install.checked(root, receipt, hashes, legacy)
        if action == 'verify' and missing:
            raise ValueError('Forget recovery layer is incomplete')
        return dict(base, access_forget='ready' if missing else 'installed')
    with legacy.locked(state):
        missing = handoff_install.checked(root, receipt, hashes, legacy)
        if not receipt.exists():
            legacy.write_receipt(receipt, hashes)
        for name in missing:
            path = legacy.safe_path(root, name)
            path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            if os.name == 'posix' and (path.parent.stat().st_uid != os.geteuid()
                                      or path.parent.stat().st_mode & 0o022):
                raise ValueError('Untrusted forget recovery directory')
            legacy.replace(path, files[name], 0o644)
        if handoff_install.checked(root, receipt, hashes, legacy):
            raise ValueError('Forget recovery readback failed')
        expected = owner_hashes(root, legacy)
        reload_owner(root, expected, legacy, bool(missing))
    return dict(base, access_forget='installed', changed=bool(missing) or base.get('changed', False))


def owner_hashes(root, legacy, *, removing=False):
    """Prove every imported overlay in the restarted owner's namespace."""
    common = {COMM: LIB + ('communication-parent.py' if removing else 'communication_recovery.py')}
    if not removing:
        common.update({HELPER: HELPER, OFFER: OFFER, MEMORY: MEMORY, EXCHANGE: EXCHANGE})
    owners = {owner: dict(common) for owner in OWNERS}
    owners[UNIT][DST] = LIB + 'access-parent.py' if removing else SRC
    owners['bmi30-network.service'].update({
        MAIN_NETWORK: LIB + ('network-parent.py' if removing else 'network-main.py'),
        MAIN_SERVICE: LIB + ('service-parent.py' if removing else 'service.py'),
        MAIN_PEER: LIB + ('peer-parent.py' if removing else 'wifi_peer_bootstrap.py'),
        MAIN_TRANSPORT: LIB + ('transport-parent.py' if removing else 'transport_policy.py'),
        MAIN_BLUETOOTH: LIB + ('bluetooth-parent.py' if removing else 'bluetooth_transport.py'),
    })
    if legacy.safe_path(root, LIB + 'antenna-parent.py').is_file():
        owners[ANTENNA_UNIT] = {ANTENNA: LIB + ('antenna-parent.py' if removing else 'antenna-daemon.py')}
    return {owner: {path: legacy.file_hash(legacy.safe_path(root, source))
                    for path, source in sources.items()} for owner, sources in owners.items()}
