#!/usr/bin/env python3
"""Independent local access supervisor. No detector, USB, GPIO or reboot APIs."""
import fcntl
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import select
import signal
import socket
import stat
import struct
import subprocess
import threading
import time
import urllib.request
import uuid

import access_policy
import radio_access_policy
import station_window
from access_power import PowerTrial

STATE = Path('/var/lib/bmi30-access')
RUNTIME = Path('/run/bmi30-access')
CONFIG = Path('/home/techaid/Documents/host/bmi30_config.json')
def retained_ap_cidr():
    import ipaddress
    for path,key in ((Path('/var/lib/bmi30-access/retained-ap.json'),'cidr'),
                     (Path('/etc/bmi30-network/config.json'),'ap_address')):
        try:
            value=ipaddress.IPv4Interface(json.loads(path.read_text())[key])
            if value.ip.is_private:return str(value)
        except (OSError,ValueError,KeyError,TypeError):pass
    return '10.42.0.1/24'

AP_CIDR = retained_ap_cidr()
AP_IP = AP_CIDR.split('/')[0]

LOG = logging.getLogger('bmi30-access')

def atomic(path, value, mode=0o600):
    path = Path(path)
    original = path.stat() if path.exists() else None
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.access-new')
    with temp.open('w', encoding='utf-8') as f:
        json.dump(value, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    temp.chmod(mode)
    if original is not None:
        os.chown(temp, original.st_uid, original.st_gid)
    os.replace(temp, path)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)

def claim_busy(path):
    """Claim without replacing a maintenance owner; return a unique file token."""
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
        # A failed write did not consume the queued job. Remove only the inode
        # we just created; an externally replaced maintenance file survives.
        try:
            current = path.stat()
            if (current.st_dev, current.st_ino) == ownership[1:]:
                path.unlink()
        except OSError:
            pass
        raise
    return ownership


def release_busy(path, ownership):
    """Never release another maintenance owner's token, even after replacement."""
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


def run(*args, timeout=12, check=True):
    r = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                       env={**os.environ, 'LC_ALL': 'C'})
    if check and r.returncode:
        raise RuntimeError(args[0] + ' failed')
    return r.stdout.strip()

def nm(uuid_value, name):
    return run('nmcli', '-g', name, 'connection', 'show', 'uuid', uuid_value)

def valid_uuid(value):
    return isinstance(value, str) and str(uuid.UUID(value)) == value.lower()

def profile_list():
    # Read the same nmcli fields in bulk. Keep its SSID escaping identical to
    # the fresh per-UUID check performed immediately before a requested removal.
    fields = ('connection.uuid', 'connection.id', 'connection.type', 'connection.interface-name',
              '802-11-wireless.ssid', '802-11-wireless.mode')
    for attempt in range(2):
        catalog = run('nmcli', '-t', '--escape', 'no', '-f', 'UUID,TYPE,FILENAME', 'connection', 'show')
        filenames = {}
        for line in catalog.splitlines():
            parts = line.split(':', 2)
            if len(parts) != 3:
                raise RuntimeError('Incomplete NetworkManager profile inventory')
            ident, kind, filename = parts
            if kind in ('wifi', '802-11-wireless') and valid_uuid(ident):
                filenames[ident] = filename
        identifiers = list(filenames)
        if not identifiers:
            return []
        selectors = [arg for ident in identifiers for arg in ('uuid', ident)]
        try:
            text = run('nmcli', '-t', '--escape', 'no', '-m', 'multiline', '-f', ','.join(fields),
                       'connection', 'show', *selectors)
        except RuntimeError:
            if attempt == 0:
                continue  # A transient profile may disappear between the two reads.
            raise
        profiles = []
        for block in text.split('\n\n'):
            data = {}
            for line in block.splitlines():
                key, sep, value = line.partition(':')
                if sep and key in fields:
                    data[key] = value
            if set(data) != set(fields) or data['connection.type'] not in ('wifi', '802-11-wireless'):
                break
            profiles.append({'uuid': data['connection.uuid'], 'filename': filenames[data['connection.uuid']], 'id': data['connection.id'], 'mode': data['802-11-wireless.mode'],
                             'ssid': data['802-11-wireless.ssid'], 'iface': data['connection.interface-name']})
        else:
            if sorted(p['uuid'] for p in profiles) == sorted(identifiers):
                return profiles
    raise RuntimeError('Wi-Fi profile inventory changed or was incomplete')

def active_uuid(iface):
    value = run('nmcli', '-g', 'GENERAL.CON-UUID', 'device', 'show', iface, check=False)
    return value if value and value != '--' else ''

def http_ready():
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open('http://127.0.0.1/login', timeout=3) as r:
            return r.status == 200 and b'BMI30' in r.read(4096)
    except Exception:
        return False

def dns_ready():
    try:
        ident = os.urandom(2)
        query = ident + b'\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00'
        query += b'\x05bmi30\x05local\x00\x00\x01\x00\x01'
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(1)
            s.sendto(query, (AP_IP, 53))
            data, sender = s.recvfrom(2048)
        return (sender[0] == AP_IP and data[:2] == ident and len(data) >= 12
                and (data[3] & 15) == 0 and data[6:8] != b'\x00\x00'
                and socket.inet_aton(AP_IP) in data[12:])
    except OSError:
        return False

def dhcp_running():
    for proc in Path('/proc').glob('[0-9]*'):
        try:
            cmd = (proc / 'cmdline').read_bytes().split(b'\0')
            if (cmd and cmd[0].endswith(b'dnsmasq')
                    and (b'--interface=wlan0ap' in cmd or any(b'nm-dnsmasq-wlan0ap' in x for x in cmd))):
                return True
        except OSError:
            continue
    return False

def ap_radio_ready(info, addresses, channel=None):
    """Observe the AP without requiring an optional local DNS alias."""
    if not re.search(r'\btype AP\b', info):
        return False
    if not re.search(r'(?<![0-9.])' + re.escape(AP_CIDR) + r'(?![0-9/])', addresses):
        return False
    if channel is not None:
        actual = re.search(r'\bchannel\s+(\d+)\b', info)
        if not actual or int(actual[1]) != channel:
            return False
    return True


def ap_setting_matches(name, value, expected):
    value = value.strip()
    # NM prints the disabled WPS bit either as a word or a labelled bitmask.
    if name == 'wifi-sec.wps-method' and re.search(r'\bdisabled\b', value):
        value = 'disabled'
    return value == expected


def station_metrics(text):
    rows = []
    for block in re.split(r'(?=Station )', text):
        mac = re.search(r'^Station ([0-9a-f:]{17})', block, re.I)
        if not mac: continue
        def integer(name, default=0):
            m = re.search(r'^\s*' + name + r':\s*(-?\d+)', block, re.M)
            return int(m[1]) if m else default
        rows.append({'mac': mac[1].lower(), 'signal': integer('signal', -100),
                     'packets': integer('tx packets'), 'failed': integer('tx failed'),
                     'connected': integer('connected time')})
    return rows

class Button:
    def __init__(self, callback, clock=time.monotonic):
        self.callback, self.clock = callback, clock
        self.pressed = None
        self.last = -100

    def event(self, kind, code, value):
        if kind != 1 or code != 116: return
        now = self.clock()
        if value == 1 and self.pressed is None:
            self.pressed = now
        elif value == 0 and self.pressed is not None:
            duration, self.pressed = now - self.pressed, None
            if .04 <= duration <= 1.5 and now - self.last >= 10:
                self.last = now
                try: self.callback()
                except ValueError: pass  # Already queued; keep watching the button.

def button_loop(callback):
    # Exact hardware device name: never read a keyboard, HDMI device or STM32.
    event = next((p for p in Path('/sys/class/input').glob('event*')
                  if (p/'device/name').read_text().strip() == 'pwr_button'), None)
    if event is None:
        LOG.warning('Power button input unavailable')
        return
    fmt = struct.Struct('@llHHi')
    decoder = Button(callback)
    with open('/dev/input/' + event.name, 'rb', buffering=0) as stream:
        fcntl.ioctl(stream.fileno(), 0x40044590, 1)  # EVIOCGRAB
        while True:
            if select.select([stream], [], [], 1)[0]:
                data = stream.read(fmt.size)
                if len(data) != fmt.size: return
                _, _, kind, code, value = fmt.unpack(data)
                decoder.event(kind, code, value)

def _router_offer_radio_off(action, value):
    if action != 'radio' or value is not False:
        return False
    try:
        from peer_router_offer import owned_busy
        return owned_busy(RUNTIME/'busy')
    except (ImportError, OSError, ValueError):
        return False


def enrolled_mesh_profile(connection_id, connection_uuid, ssid, root="/"):
    """Match the network agent's device-derived STA UUID and enrolled peer SSID."""
    import json
    import re
    import uuid
    from pathlib import Path
    match = re.fullmatch(r"bmi30-net-sta-([0-9a-f]{12})", connection_id)
    if not match:
        return False
    base = Path(root)
    for location in ("proc/device-tree/serial-number", "sys/firmware/devicetree/base/serial-number"):
        try:
            serial = (base / location).read_text().strip("\x00 \t\r\n")
        except FileNotFoundError:
            continue
        if re.fullmatch(r"[a-fA-F0-9]{16}", serial) and int(serial, 16):
            break
    else:
        try:
            cpuinfo = (base / "proc/cpuinfo").read_text()
        except FileNotFoundError:
            return False
        cpu = re.search(r"^Serial\s*:\s*([0-9a-fA-F]{16})\s*$", cpuinfo, re.M | re.I)
        if not cpu:
            return False
        serial = cpu[1]
    identity = "BMI30-" + serial[-9:].upper()
    bssid = ":".join(match[1][i:i+2] for i in range(0, 12, 2))
    if str(uuid.uuid5(uuid.NAMESPACE_DNS, identity + ":sta:" + bssid)) != connection_uuid:
        return False
    def read(relative):
        try:
            return json.loads((base / relative).read_bytes())
        except FileNotFoundError:
            return {}
    def enrolled(peer, name):
        return (isinstance(peer, str) and peer != identity and re.fullmatch(r"BMI30-[A-Z0-9-]{1,50}", peer)
                and name == ssid)
    for peer in read("etc/bmi30-network/config.json").get("peers", []):
        if enrolled(peer.get("id"), peer.get("ap_ssid")):
            return True
    for directory in ("run/bmi30-network/credentials-ram", "var/lib/bmi30-network"):
        for key, record in read(directory + "/credentials.json").items():
            peer = record.get("origin") if isinstance(record, dict) else None
            if peer and key == "ap:" + peer and enrolled(peer, record.get("ssid")):
                return True
    return False


def _saved_router(raw, mode, interface, name):
    return mode in ('', 'infrastructure') and interface != 'wlan0ap' and raw == name.encode()


def _keyfile_router(path, name, protected):
    from gi.repository import GLib
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or (os.name == 'posix' and (info.st_uid != 0 or info.st_mode & 0o077)):
        return None
    keyfile = GLib.KeyFile.new()
    try:
        keyfile.load_from_file(str(path), GLib.KeyFileFlags.NONE)
        def field(group, item, default=''):
            if not keyfile.has_group(group) or item not in keyfile.get_keys(group)[0]:
                return default
            return keyfile.get_string(group, item)
        if (field('connection', 'type') not in ('wifi', '802-11-wireless')
                or (protected and field('connection', 'uuid') == protected)):
            return None
        wifi = 'wifi' if keyfile.has_group('wifi') else '802-11-wireless'
        value = keyfile.get_value(wifi, 'ssid')
        if re.fullmatch(r'(?:[0-9]{1,3};)+[0-9]{0,3}', value):
            raw = bytes(int(byte) for byte in value.rstrip(';').split(';'))
        else:
            raw = field(wifi, 'ssid').encode()
        if (_saved_router(raw, field(wifi, 'mode'), field('connection', 'interface-name'), name)
                and not enrolled_mesh_profile(field('connection','id'), field('connection','uuid'), name)):
            return info
    except (GLib.Error, UnicodeError, ValueError):
        pass
    return None


def _router_files(name):
    protected = active_uuid('wlan0ap')
    for base in ('/etc', '/run', '/usr/lib'):
        directory = Path(base) / 'NetworkManager/system-connections'
        if not directory.is_dir():
            continue
        for path in directory.iterdir():
            if path.name.startswith('.') or path.name.endswith(('~', '.bak', '.orig', '.rpmnew', '.rpmsave', '.nmmeta')):
                continue
            try:
                info = _keyfile_router(path, name, protected)
            except FileNotFoundError:
                continue
            if info is not None:
                yield path, info


def _router_uuid(profile, name, protected):
    meta, wifi = profile.get('connection', {}), profile.get('802-11-wireless', {})
    ident = str(meta.get('uuid', ''))
    if (ident and ident != protected and meta.get('type') == '802-11-wireless'
            and _saved_router(bytes(wifi.get('ssid', ())), wifi.get('mode', ''), meta.get('interface-name', ''), name)
            and not enrolled_mesh_profile(str(meta.get('id', '')), ident, name)):
        return ident


def _loaded_routers(name):
    """Use NM's SSID byte array; never identify a router by its displayed name."""
    import dbus
    service = 'org.freedesktop.NetworkManager'
    bus = dbus.SystemBus()
    def interface(path, kind):
        return dbus.Interface(bus.get_object(service, path), service + kind)
    manager = interface('/org/freedesktop/NetworkManager/Settings', '.Settings')
    protected = active_uuid('wlan0ap')
    result = {}
    for path in manager.ListConnections(timeout=5):
        connection = interface(path, '.Settings.Connection')
        try:
            profile = connection.GetSettings(timeout=3)
        except dbus.DBusException as error:
            if error.get_dbus_name() == 'org.freedesktop.DBus.Error.UnknownObject':
                continue
            raise
        ident = _router_uuid(profile, name, protected)
        if ident:
            result[ident] = connection
    return result


def _tunnel_uses_station(pid):
    """Match the production SSH transport to its local address and kernel route."""
    import ipaddress
    records = run('ss', '-Htnp', 'state', 'established', 'dport', '=', ':2222', timeout=2)
    def address(endpoint):
        literal = endpoint.rsplit(':', 1)[0].strip('[]').split('%', 1)[0]
        ip = ipaddress.ip_address(literal)
        return getattr(ip, 'ipv4_mapped', None) or ip
    endpoints = []
    for row in records.splitlines():
        fields, _, owner = row.partition('users:')
        if f'"ssh",pid={pid},' in owner:
            src, dst = fields.split()[-2:]
            source, peer = address(src), address(dst)
            if not peer.is_loopback:
                endpoints.append((source, peer))
    if len(endpoints) != 1:
        return False
    source, peer = endpoints[0]
    interfaces = json.loads(run('ip', '-j', 'addr', 'show', 'dev', 'wlan0', timeout=2))
    if not any(a.get('local') == str(source) for nic in interfaces for a in nic.get('addr_info', ())):
        return False
    routes = json.loads(run('ip', '-j', 'route', 'get', str(peer), 'from', str(source), timeout=2))
    return len(routes) == 1 and routes[0].get('dev') == 'wlan0'


def _release_wifi_tunnel(active):
    """Let the approved tunnel agent reacquire its listener on the next uplink."""
    import select
    import signal
    import subprocess
    def main_pid():
        return int(run('systemctl', 'show', 'bmi30-tunnel.service', '-p', 'MainPID', '--value', timeout=2))
    try:
        pid = main_pid()
        if pid <= 1:
            return
        fd = os.pidfd_open(pid)
        try:
            if (Path(f'/proc/{pid}/exe').readlink() != Path('/usr/bin/ssh') or not _tunnel_uses_station(pid)
                    or run('systemctl', 'is-active', 'bmi30-agent.service', timeout=2) != 'active'
                    or main_pid() != pid or active_uuid('wlan0') != active):
                return
            # A pidfd cannot be redirected to a successor by PID reuse. Use the
            # unit's normal signal, without starting a stopped or revoked unit.
            poll = select.poll()
            poll.register(fd, select.POLLIN)
            signal.pidfd_send_signal(fd, signal.SIGTERM)
            outcome = 'closed' if poll.poll(3000) else 'close-pending'
            print('[ACCESS] forget tunnel=' + outcome, flush=True)
        finally:
            os.close(fd)
    except (AttributeError, OSError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError):
        # Tunnel handoff is optional; the requested NetworkManager action must
        # still proceed when the process exited or inspection is unavailable.
        return


def _purge_router(name, disconnect):
    import dbus
    profiles = _loaded_routers(name)
    active = active_uuid('wlan0')
    if not disconnect and active in profiles:
        return
    if disconnect and active in profiles:
        _release_wifi_tunnel(active)
        run('nmcli', '--wait', '10', 'connection', 'down', 'uuid', active, timeout=15)
    for _ in range(3):
        for ident, connection in _loaded_routers(name).items():
            try:
                fresh = connection.GetSettings(timeout=3)
                if ident == _router_uuid(fresh, name, active_uuid('wlan0ap')):
                    connection.Delete(timeout=5)
            except dbus.DBusException as error:
                if error.get_dbus_name() != 'org.freedesktop.DBus.Error.UnknownObject':
                    raise
        removed = False
        for path, before in _router_files(name):
            try:
                after = path.lstat()
                if os.path.samestat(before, after) and before.st_mtime_ns == after.st_mtime_ns and before.st_size == after.st_size:
                    path.unlink()
                    removed = True
            except FileNotFoundError:
                pass
        if removed:
            run('nmcli', 'connection', 'reload')
        if not _loaded_routers(name) and not any(_router_files(name)):
            return
    raise RuntimeError('Wi-Fi profile removal did not finish')


def _forgotten_names():
    names = access_policy.preferences().get('forgotten_ssids', [])
    if not isinstance(names, list) or not all(isinstance(item, str) for item in names):
        raise ValueError('Некорректный список забытых сетей')
    return set(names)


def _forget_router(supervisor, ssid):
    if not isinstance(ssid, str) or not 1 <= len(ssid.encode()) <= 32:
        raise ValueError('Выберите сохранённую сеть роутера')
    with station_window.locked() as state:
        txn = state.get('channel_txn')
        if txn and txn.get('expires', 0) > time.monotonic():
            raise ValueError('Дождитесь завершения подключения Wi-Fi')
    active = active_uuid('wlan0') in _loaded_routers(ssid)
    prefs = {'forgotten_ssids': sorted(_forgotten_names() | {ssid})}
    if active:
        prefs['offline_mode'] = False
    supervisor.save(prefs)
    for path in (Path('/var/lib/bmi30-network/credentials.json'), Path('/var/lib/bmi30-network/credential-sources.json'),
                 Path('/run/bmi30-network/credentials-ram/credentials.json'), Path('/run/bmi30-network/credentials-ram/credential-sources.json')):
        if path.exists():
            data = json.loads(path.read_text())
            if not isinstance(data, dict):
                raise ValueError('Некорректный каталог сетей')
            if 'wifi:' + ssid in data:
                data.pop('wifi:' + ssid)
                atomic(path, data)
    _purge_router(ssid, disconnect=True)
    if active and radio_access_policy.enabled() and json.loads(CONFIG.read_text()).get('channel_permissions', {}).get('wifi', True):
        # Open the normal bounded station window even with an AP client present.
        # NM ranks its remaining autoconnect profiles and keeps the AP interface up.
        station_window.update('scan')
        run('nmcli', 'device', 'set', 'wlan0', 'autoconnect', 'yes')
        run('nmcli', 'device', 'wifi', 'rescan', 'ifname', 'wlan0', check=False)


def _finish_manual_router(supervisor, ssid, token, connected):
    if supervisor.manual_restore != (ssid, token) or not token or type(connected) is not bool:
        raise ValueError('Invalid manual network selection')
    forgotten = _forgotten_names()
    if ssid in forgotten:
        if connected:
            if active_uuid('wlan0') not in _loaded_routers(ssid):
                raise ValueError('Manual connection could not be verified')
            supervisor.save({'forgotten_ssids': sorted(forgotten - {ssid})})
        elif active_uuid('wlan0') not in _loaded_routers(ssid):
            # NM can retain a new, inactive trial profile after an unsuccessful join.
            _purge_router(ssid, disconnect=False)
    supervisor.manual_restore = None
    return {'ok': True}


def _private_offer_id(name, ident, iface):
    import re
    return (iface == 'wlan0'
            and bool(re.fullmatch(r'BMI30-peer-router-[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}', str(name)))
            and bool(re.fullmatch(r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}', str(ident))))

def _temporary_offer_file(filename):
    from pathlib import Path
    return filename in ('', '--') or Path(filename).parent == Path('/run/NetworkManager/system-connections')


class Supervisor:
    def __init__(self):
        self.lock = threading.RLock()
        self.pending = None
        self.manual_restore = None
        self.failures = {'ap': 0, 'portal': 0}
        self.next_repair = 0
        self.status = {'status': 'starting'}
        self.power = PowerTrial(self.limit_power, self.restore_power, time.monotonic)
        self.last_action = None
        self.forget_results = {}

    def save(self, changes):
        data = access_policy.preferences()
        data.update(changes)
        atomic(access_policy.SETTINGS, data)
        return data

    def limit_power(self, dbm):
        try:
            run('iw', 'dev', 'wlan0ap', 'set', 'txpower', 'limit', str(dbm * 100))
            info = run('iw', 'dev', 'wlan0ap', 'info')
            m = re.search(r'txpower ([\d.]+)', info)
            return bool(m and float(m[1]) <= dbm + .5)
        except Exception:
            return False

    def restore_power(self):
        try:
            run('iw', 'dev', 'wlan0ap', 'set', 'txpower', 'auto')
            return True
        except Exception:
            return False

    def queue(self, action, value=None):
        with self.lock:
            if self.pending is not None or ((RUNTIME/'busy').exists() and not _router_offer_radio_off(action, value)):
                raise ValueError('Восстановление уже выполняется. Подождите.')
            if action not in ('recover', 'forget', 'offline', 'resume', 'power', 'radio'):
                raise ValueError('Неизвестное действие')
            if action == 'forget':
                if not isinstance(value, str) or not value or len(value.encode()) > 32:
                    raise ValueError('Выберите сохранённую сеть роутера')
                if not (
                        any(_router_files(value)) or _loaded_routers(value) or value in _forgotten_names()):
                    raise ValueError('Сохранённая сеть не найдена')
                if self.manual_restore and self.manual_restore[0] == value:
                    self.manual_restore = None
            if action in ('power', 'radio') and type(value) is not bool:
                raise ValueError('Ожидается переключатель мощности')
            receipt = uuid.uuid4().hex if action == 'forget' else None
            self.pending = (time.monotonic()+2, action, value, receipt)
            return receipt

    def repair_ap(self):
        allowed = json.loads(CONFIG.read_text()).get('channel_permissions', {})
        if not allowed.get('hotspot', True): return
        profiles = [p for p in profile_list() if p['mode'] == 'ap' and p['iface'] == 'wlan0ap']
        if not profiles: raise RuntimeError('No saved AP profile; credentials preserved')
        current = active_uuid('wlan0ap')
        profile = next((p for p in profiles if p['uuid'] == current), profiles[0])
        link = run('iw', 'dev', 'wlan0', 'link', check=False)
        band, channel, _ = station_window.radio(link)

        exists = Path('/sys/class/net/wlan0ap').exists()
        info = run('iw', 'dev', 'wlan0ap', 'info', check=False) if exists else ''
        addresses = run('ip', '-4', '-o', 'addr', 'show', 'dev', 'wlan0ap', check=False) if exists else ''
        # A local-name lookup failure must not bounce an already working radio.
        if current == profile['uuid'] and ap_radio_ready(info, addresses, channel) and dhcp_running():
            return False
        if not exists:
            run('iw', 'dev', 'wlan0', 'interface', 'add', 'wlan0ap', 'type', '__ap')
        run('nmcli', 'device', 'set', 'wlan0ap', 'managed', 'yes')
        settings = ('ipv4.method', 'shared', 'ipv4.addresses', AP_CIDR,
                    'ipv6.method', 'disabled', 'wifi.band', band, 'wifi.channel', str(channel),
                    'wifi.hidden', 'no', 'wifi-sec.wps-method', 'disabled', 'connection.autoconnect', 'yes')
        changes = []
        for key, value in zip(settings[::2], settings[1::2]):
            if not ap_setting_matches(key, nm(profile['uuid'], key), value):
                changes.extend((key, value))
        if changes:
            run('nmcli', 'connection', 'modify', 'uuid', profile['uuid'], *changes)
        run('nmcli', '--wait', '25', 'connection', 'up', 'uuid', profile['uuid'], timeout=30)
        return True

    def action(self, action, value):
        if action == 'radio':
            radio_access_policy.set_enabled(self, value, run)
            if value:
                self.repair_ap()
            return
        if action == 'recover':
            radio_access_policy.set_enabled(self, True, run)
        self.power.reset('firmware-auto')
        if action == 'power':
            self.save({'adaptive_power': value})
            return
        if action == 'forget':
            _forget_router(self, value)
            return
        if action in ('offline', 'forget'):
            changes = {'offline_mode': True}
            if action == 'forget':
                prefs = access_policy.preferences()
                changes['forgotten_ssids'] = sorted(set(prefs.get('forgotten_ssids', [])) | {value})
            self.save(changes)  # Durable block before disconnect/profile deletion.
            run('nmcli', 'device', 'set', 'wlan0', 'autoconnect', 'no')
            run('nmcli', '--wait', '10', 'device', 'disconnect', 'wlan0', check=False, timeout=15)
            if action == 'forget':
                for p in profile_list():
                    if p['mode'] == 'infrastructure' and p['ssid'] == value and p['iface'] in ('wlan0', '--', ''):
                        run('nmcli', 'connection', 'delete', 'uuid', p['uuid'])
                # Purge local replicas; peers cannot re-enrol a locally blocked SSID.
                for filename in ('credentials.json', 'credential-sources.json'):
                    path = Path('/var/lib/bmi30-network')/filename
                    if path.exists():
                        data = json.loads(path.read_text())
                        data.pop('wifi:'+value, None)
                        atomic(path, data)
            self.repair_ap()
        elif action == 'resume':
            self.save({'offline_mode': False})
            station_window.update('manual')
            run('python3', '/opt/bmi30-network/communication_recovery.py', '--prepare')
            run('nmcli', 'connection', 'reload')
            run('nmcli', 'device', 'set', 'wlan0', 'autoconnect', 'yes')
            # Do not force a channel switch under the connected AP user.
        elif action == 'recover':
            config = json.loads(CONFIG.read_text())
            if config.get('channel_permissions', {}).get('hotspot') is False:
                config.setdefault('channel_permissions', {})['hotspot'] = True
                atomic(CONFIG, config, CONFIG.stat().st_mode & 0o777)
            self.repair_ap()
            if not http_ready():
                run('systemctl', 'restart', 'bmi30-hotspot-info')

    def tick(self):
        now = time.monotonic()
        with self.lock:
            job = self.pending if self.pending and now >= self.pending[0] else None
            radio_interrupt = bool(job and (RUNTIME/'busy').exists() and _router_offer_radio_off(job[1], job[2]))
            ownership = claim_busy(RUNTIME/'busy') if job and not radio_interrupt else None
            if job and (ownership is not None or radio_interrupt):
                self.pending = None
            else:
                job = None
        if job:
            try:
                self.action(job[1], job[2])
                self.last_action = {'action': job[1], 'ok': True, 'time': time.time()}
            except Exception as exc:
                LOG.error('Access action failed: %s', type(exc).__name__)
                self.last_action = {'action': job[1], 'ok': False, 'time': time.time(), 'error': type(exc).__name__}
            finally:
                if job[1] == 'forget':
                    self.forget_results[job[3]] = self.last_action['ok']
                    if len(self.forget_results) > 32:
                        self.forget_results.pop(next(iter(self.forget_results)))
                    try:
                        atomic(RUNTIME/'forget-results.json', self.forget_results, 0o644)
                    except OSError:
                        LOG.warning('Could not publish forget completion')
                if ownership is not None:
                    release_busy(RUNTIME/'busy', ownership)
                self.next_repair = now + 60
        if not radio_access_policy.enabled():
            self.status = radio_access_policy.status(self.last_action, pending=bool(self.pending), portal=http_ready())
            atomic(RUNTIME/'status.json', self.status, 0o644)
            return
        config = json.loads(CONFIG.read_text())
        allowed = config.get('channel_permissions', {}).get('hotspot', True)
        info = run('iw', 'dev', 'wlan0ap', 'info', check=False)
        addresses = run('ip', '-4', '-o', 'addr', 'show', 'dev', 'wlan0ap', check=False)
        ap_ok = ap_radio_ready(info, addresses)
        dns_ok = dns_ready() if ap_ok else False
        dhcp_ok = dhcp_running() if ap_ok else False
        web_ok = http_ready()
        for key, good in (('ap', ap_ok and dhcp_ok), ('portal', web_ok)):
            self.failures[key] = 0 if good else self.failures[key]+1
        if allowed and now >= self.next_repair and not self.pending and not (RUNTIME/'busy').exists():
            if self.failures['ap'] >= 3:
                self.queue('recover')
            elif self.failures['portal'] >= 3:
                run('systemctl', 'restart', 'bmi30-hotspot-info')
                self.next_repair = now + 90
        stations = station_metrics(run('iw', 'dev', 'wlan0ap', 'station', 'dump', check=False))
        uplink = 'Connected to ' in run('iw', 'dev', 'wlan0', 'link', check=False)
        tx = re.search(r'txpower ([\d.]+)', info)
        prefs = access_policy.preferences()
        station_state = 'idle'
        if allowed and ap_ok and not self.pending and not (RUNTIME/'busy').exists():
            try:
                auto = config.get('channel_permissions', {}).get('wifi', True) and not prefs.get('offline_mode', False)
                station_state = station_window.update('tick', clients=len(stations), automatic=auto)
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
                station_state = type(exc).__name__
        power_status = self.power.sample(stations, uplink, prefs.get('adaptive_power', True), float(tx[1]) if tx else 20)
        ready = allowed and ap_ok and dns_ok and dhcp_ok and web_ok
        self.status = {'version': '0.1.1', 'checked_at': time.time(),
                       'status': 'ready' if ready else ('disabled' if not allowed else
                                  ('degraded' if ap_ok and dhcp_ok and web_ok else 'recovering')),
                       'ap': ap_ok, 'dns': dns_ok, 'dhcp_process': dhcp_ok, 'portal': web_ok,
                       'clients': len(stations), 'offline_mode': prefs.get('offline_mode', False),
                       'power': power_status, 'adaptive_power': prefs.get('adaptive_power', True),
                       'portal_url': 'http://'+AP_IP+'/', 'last_action': self.last_action,
                       'button': 'short-press-recovery', 'pending': bool(self.pending)}
        self.status['station_state'] = station_state
        atomic(RUNTIME/'status.json', self.status, 0o644)

    def public(self):
        result = dict(self.status)
        result['radio_enabled'] = radio_access_policy.enabled()
        result['ethernet_always_on'] = True
        forgotten = _forgotten_names()
        routers = [p for p in profile_list() if p['mode'] == 'infrastructure' and p['iface'] != 'wlan0ap'
                   and p['ssid'].isprintable() and 1 <= len(p['ssid'].encode()) <= 32
                   and not (p['ssid'] in forgotten and _private_offer_id(p['id'], p['uuid'], p['iface'])
                            and _temporary_offer_file(p['filename']) and nm(p['uuid'], 'connection.autoconnect') in ('no','false','0'))
                   and not enrolled_mesh_profile(p['id'], p['uuid'], p['ssid'])]
        result['saved_networks'] = sorted({p['ssid'] for p in routers})
        result['ram_saved_networks'] = sorted({p['ssid'] for p in routers if p['filename'] in ('', '--')})
        return result

    def prepare_connect(self, ssid):
        if not radio_access_policy.enabled():
            raise ValueError('Радиодоступ выключен. Включите его локально или через Ethernet.')
        if self.pending is not None or (RUNTIME/'busy').exists():
            raise ValueError('Access action in progress')
        if not isinstance(ssid, str) or not 1 <= len(ssid.encode()) <= 32:
            raise ValueError('Invalid SSID')
        restore_token = uuid.uuid4().hex if ssid in _forgotten_names() else None
        self.manual_restore = (ssid, restore_token) if restore_token else None
        self.save({'offline_mode': False})
        station_window.update('manual')
        run('python3', '/opt/bmi30-network/communication_recovery.py', '--prepare')
        run('nmcli', 'connection', 'reload')
        run('nmcli', 'device', 'set', 'wlan0', 'autoconnect', 'yes')
        return {'ok': True, 'restore_token': restore_token}

def serve(supervisor, token):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            if not hmac.compare_digest(self.headers.get('X-BMI30-Token', ''), token):
                self.send_error(403); return
            try:
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 4096: raise ValueError('Invalid size')
                data = json.loads(self.rfile.read(size))
                if self.path == '/status': result = supervisor.public()
                elif self.path == '/begin-connect':
                    if not radio_access_policy.enabled():
                        raise ValueError('Radio access is disabled')
                    with supervisor.lock:
                        if supervisor.pending is not None or (RUNTIME/'busy').exists() or access_policy.offline_mode():
                            raise ValueError('Station connection unavailable')
                        result = station_window.begin_connect(data.get('ssid'), data.get('bssid', ''))
                elif self.path == '/finish-connect':
                    with supervisor.lock:
                        result = station_window.finish_connect(data.get('ticket'), data.get('ok'))
                elif self.path == '/confirm-manual-network':
                    with supervisor.lock:
                        result = _finish_manual_router(supervisor, data.get('ssid'), data.get('token'), data.get('ok'))
                elif self.path == '/prepare-scan':
                    if not radio_access_policy.enabled():
                        raise ValueError('Radio access is disabled')
                    with supervisor.lock:
                        if supervisor.pending is not None or (RUNTIME/'busy').exists():
                            raise ValueError('Access action in progress')
                        if access_policy.offline_mode():
                            raise ValueError('Offline mode is enabled')
                        result = {'ok': True, 'station_state': station_window.update('scan')}
                elif self.path == '/prepare-connect':
                    with supervisor.lock:
                        result = supervisor.prepare_connect(data.get('ssid'))
                        result['channel_handoff'] = bool(station_window.primary_layout())
                elif self.path == '/action':
                    receipt = supervisor.queue(data.get('action'), data.get('value'))
                    result = {'ok': True, 'message': 'Выполняется. При изменении сети подключитесь к BMI30 повторно.'}
                    if receipt: result['forget_id'] = receipt
                else: self.send_error(404); return
                body = json.dumps(result, ensure_ascii=False).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers(); self.wfile.write(body)
            except (ValueError, TypeError):
                self.send_error(400)
            except Exception:
                self.send_error(503)
    ThreadingHTTPServer(('127.0.0.1', 8793), Handler).serve_forever()

def main():
    logging.basicConfig(level=logging.INFO)
    for p in (STATE, RUNTIME): p.mkdir(parents=True, exist_ok=True)
    if not access_policy.maintenance():
        (RUNTIME/'busy').unlink(missing_ok=True)
    token = os.urandom(32).hex()
    atomic(RUNTIME/'token.json', {'token': token})
    supervisor = Supervisor()
    def stop(*unused):
        supervisor.power.reset('stopped')
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop)
    threading.Thread(target=serve, args=(supervisor, token), daemon=True).start()
    threading.Thread(target=button_loop, args=(lambda: supervisor.queue('recover'),), daemon=True).start()
    while True:
        try: supervisor.tick()
        except Exception as exc: LOG.error('Access check failed: %s', type(exc).__name__)
        time.sleep(10)

if __name__ == '__main__': main()
