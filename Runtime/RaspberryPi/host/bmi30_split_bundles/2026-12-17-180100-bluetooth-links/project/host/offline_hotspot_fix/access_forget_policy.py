"""Render the verified access owner with per-SSID forgetting, without entering offline mode.

The original access.py remains the system component's immutable input. The
successor release binds this rendered copy into the access service only.
"""
from hashlib import sha256


PARENTS = {
    '77be1d949b8f88470184c1a4fcf6e42854c4111e51c993de73a1b421c20d57f4': 'network-0.2.4',
    '08b8ee9a87e4da578e853ef2b186eb57c07e40adfc5f59332cf85c6482b4fa85': 'network-0.2.11',
    '0521e454f2f002bb8c32f14f30a8e994e1742023e95d0adad5c77e6adafe7696': 'always-hotspot-0.1.2',
    # Existing 0.2.4 service namespace: uplink owns the dynamic AP address.
    '0bd0f5858e35ac0f349fb3e97200cf479daf9c2c703a5f47c1378304fbfbf1f8': 'network-0.2.4-uplink',
}


# These names resolve in the verified access owner's namespace. No second
# controller, discovery thread, connection activation or manual lease is added.
LEGACY_OWNERSHIP = '''def claim_busy(path):
    path = Path(path)
    token = uuid.uuid4().hex
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return None
    info = os.fstat(fd)
    ownership = (token, info.st_dev, info.st_ino)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump({'started': time.time(), 'owner': 'bmi30-access', 'token': token}, stream)
            stream.flush()
            os.fsync(stream.fileno())
    except Exception:
        try:
            current = path.stat()
            if (current.st_dev, current.st_ino) == ownership[1:]:
                path.unlink()
        except OSError:
            pass
        raise
    return ownership


def release_busy(path, ownership):
    path = Path(path)
    try:
        with path.open('r', encoding='utf-8') as stream:
            value = json.load(stream)
            info = os.fstat(stream.fileno())
        current = path.stat()
        if (isinstance(value, dict) and value.get('token') == ownership[0]
                and (info.st_dev, info.st_ino) == ownership[1:]
                and (current.st_dev, current.st_ino) == ownership[1:]):
            path.unlink()
            return True
    except (OSError, ValueError):
        pass
    return False


'''


HELPER = '''def _router_offer_radio_off(action, value):
    if action != 'radio' or value is not False:
        return False
    try:
        from peer_router_offer import owned_busy
        return owned_busy(RUNTIME/'busy')
    except (ImportError, OSError, ValueError):
        return False


def _forget_router(supervisor, ssid):
    if (not isinstance(ssid, str) or not ssid or len(ssid.encode()) > 32
            or ssid.upper().startswith('BMI30')):
        raise ValueError('Выберите сохранённую сеть роутера')
    # Access owns the busy marker while executing this action. Existing portal
    # connection transactions have priority; automatic NM acquisition does not
    # turn a selected profile into an undeletable profile.
    with station_window.locked() as state:
        now = time.monotonic()
        txn = state.get('channel_txn')
        if ((txn and txn.get('expires', 0) > now)
                or (state.get('manual') and state.get('lease', 0) > now)):
            raise ValueError('Дождитесь завершения подключения Wi-Fi')
    prefs = access_policy.preferences()
    forgotten = prefs.get('forgotten_ssids', [])
    if not isinstance(forgotten, list) or not all(isinstance(s, str) for s in forgotten):
        raise ValueError('Некорректный список забытых сетей')
    # Forget only this device's current copy, not its authority to receive the
    # same router from an enrolled neighbor or the central service again.
    # Clear an older per-SSID ban before touching local copies, preserving all
    # other explicit bans and the independently selected offline/radio modes.
    supervisor.save({'forgotten_ssids': sorted(set(forgotten) - {ssid})})
    for filename in ('credentials.json', 'credential-sources.json'):
        path = Path('/var/lib/bmi30-network') / filename
        if path.exists():
            data = json.loads(path.read_text())
            if not isinstance(data, dict):
                raise ValueError('Некорректный каталог сетей')
            if 'wifi:' + ssid in data:
                data.pop('wifi:' + ssid)
                atomic(path, data)

    def selected(profile):
        return (profile.get('mode') == 'infrastructure' and profile.get('ssid') == ssid
                and profile.get('iface') in ('wlan0', '--', ''))

    # NM's inventory includes persistent and /run shadow profiles. Take one
    # bounded inventory and delete each selected UUID at most once. A trusted
    # credential resync may legitimately recreate this SSID during the action;
    # do not chase or purge the newly received copy. Re-read each selected
    # UUID's properties immediately before deleting it, never trusting a queued
    # request, display name or raw filename.
    targets = [p['uuid'] for p in profile_list() if selected(p)]
    for ident in dict.fromkeys(targets):
        if not valid_uuid(ident):
            raise ValueError('Некорректный профиль Wi-Fi')
        try:
            kind = nm(ident, 'connection.type')
            fresh = {'mode': nm(ident, '802-11-wireless.mode'),
                     'ssid': nm(ident, '802-11-wireless.ssid'),
                     'iface': nm(ident, 'connection.interface-name')}
        except RuntimeError:
            # NM may already have removed a transient copy. Only absence of
            # this exact UUID permits continuing after a failed property read.
            if any(p.get('uuid') == ident for p in profile_list()):
                raise
            continue
        if kind in ('wifi', '802-11-wireless') and selected(fresh):
            run('nmcli', 'connection', 'delete', 'uuid', ident)
    # Forgetting a router does not opt into an autonomous test. Re-read current
    # preferences and permissions so a separately selected offline/Wi-Fi-off
    # mode wins. Enabling NM autoconnect does not choose a profile or borrow a
    # manual radio lease; other known routers and enrolled peers remain usable.
    prefs = access_policy.preferences()
    permissions = json.loads(CONFIG.read_text()).get('channel_permissions', {})
    if (radio_access_policy.enabled() and prefs.get('offline_mode', False) is not True
            and permissions.get('wifi', True) is True):
        run('nmcli', 'device', 'set', 'wlan0', 'autoconnect', 'yes')
    if radio_access_policy.enabled():
        supervisor.repair_ap()


'''


def render(source: bytes) -> bytes:
    """Accept the pinned base variants and the effective legacy uplink view."""
    if not isinstance(source, bytes) or sha256(source).hexdigest() not in PARENTS:
        raise ValueError('Unrecognized 213000 access owner')
    marker = b'class Supervisor:\n'
    branch = b"        if action in ('offline', 'forget'):\n"
    if source.count(marker) != 1 or source.count(branch) != 1 or b'def _forget_router(' in source:
        raise ValueError('Unexpected access action layout')
    candidate = source.replace(marker, HELPER.encode() + marker)
    candidate = candidate.replace(branch, b"        if action == 'forget':\n"
        b"            _forget_router(self, value)\n"
        b"            return\n" + branch)
    def once(before, after):
        nonlocal candidate
        if candidate.count(before) != 1:
            raise ValueError('Unexpected radio access integration point')
        candidate = candidate.replace(before, after)
    once(b'import access_policy\n', b'import access_policy\nimport radio_access_policy\n')
    once(b"            if action not in ('recover', 'forget', 'offline', 'resume', 'power'):",
         b"            if action not in ('recover', 'forget', 'offline', 'resume', 'power', 'radio'):")
    once(b"            if action == 'power' and type(value) is not bool:",
         b"            if action in ('power', 'radio') and type(value) is not bool:")
    once(b'    def action(self, action, value):\n', b'''    def action(self, action, value):
        if action == 'radio':
            radio_access_policy.set_enabled(self, value, run)
            if value:
                self.repair_ap()
            return
        if action == 'recover':
            radio_access_policy.set_enabled(self, True, run)
''')
    once(b"            if self.pending is not None or (RUNTIME/'busy').exists():\n",
         b"            if self.pending is not None or ((RUNTIME/'busy').exists() and not _router_offer_radio_off(action, value)):\n")
    if b'def claim_busy(' not in source:
        # The older owner overwrote and unlinked any maintenance marker after
        # queueing. Give its rendered successor the same token/inode ownership
        # discipline as the two newer pinned owners.
        once(b'def _router_offer_radio_off(', LEGACY_OWNERSHIP.encode() + b'def _router_offer_radio_off(')
        once(b"            if job: self.pending = None\n"
             b"        if job:\n"
             b"            atomic(RUNTIME/'busy', {'started': time.time()})\n",
             b"            ownership = claim_busy(RUNTIME/'busy') if job else None\n"
             b"            if job and ownership is not None:\n"
             b"                self.pending = None\n"
             b"            else:\n"
             b"                job = None\n"
             b"        if job:\n")
        once(b"                (RUNTIME/'busy').unlink(missing_ok=True)\n",
             b"                release_busy(RUNTIME/'busy', ownership)\n")
    once(b"            ownership = claim_busy(RUNTIME/'busy') if job else None\n"
         b"            if job and ownership is not None:\n",
         b"            radio_interrupt = bool(job and (RUNTIME/'busy').exists() and _router_offer_radio_off(job[1], job[2]))\n"
         b"            ownership = claim_busy(RUNTIME/'busy') if job and not radio_interrupt else None\n"
         b"            if job and (ownership is not None or radio_interrupt):\n")
    once(b"                release_busy(RUNTIME/'busy', ownership)\n",
         b"                if ownership is not None:\n"
         b"                    release_busy(RUNTIME/'busy', ownership)\n")
    once(b'                self.next_repair = now + 60\n', b'''                self.next_repair = now + 60
        if not radio_access_policy.enabled():
            self.status = radio_access_policy.status(self.last_action, pending=bool(self.pending), portal=http_ready())
            atomic(RUNTIME/'status.json', self.status, 0o644)
            return
''')
    once(b'        result = dict(self.status)\n', b'''        result = dict(self.status)
        result['radio_enabled'] = radio_access_policy.enabled()
        result['ethernet_always_on'] = True
''')
    once(b'    def prepare_connect(self, ssid):\n', '''    def prepare_connect(self, ssid):
        if not radio_access_policy.enabled():
            raise ValueError('Радиодоступ выключен. Включите его локально или через Ethernet.')
'''.encode())
    for path in ('/begin-connect', '/prepare-scan'):
        before = ("                elif self.path == '" + path + "':\n").encode()
        once(before, before + b'''                    if not radio_access_policy.enabled():
                        raise ValueError('Radio access is disabled')
''')
    compile(candidate, 'access.py', 'exec')
    return candidate
