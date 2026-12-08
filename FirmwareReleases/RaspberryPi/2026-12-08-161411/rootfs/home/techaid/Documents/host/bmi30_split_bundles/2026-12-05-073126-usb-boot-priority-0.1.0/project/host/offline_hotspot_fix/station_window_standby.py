"""Bound local STA acquisition on the single-radio BMI30 legacy access points."""
import configparser
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time
import sys
import uuid


ROOT = Path('/run/bmi30-offline-hotspot-fix')
AUTO_RETRY = 300
AUTO_WINDOW = 12
MANUAL_WINDOW = 45
PRIMARY_DIR = Path('/usr/local/lib/bmi30-offline-hotspot-fix')


def primary_layout():
    if not (ROOT / 'primary.json').exists():
        return None
    if str(PRIMARY_DIR) not in sys.path:
        sys.path.insert(0, str(PRIMARY_DIR))
    import primary_ap
    return primary_ap if primary_ap.primary() else None


def command(*args):
    p = subprocess.run(args, timeout=4, capture_output=True, text=True,
                       env={**os.environ, 'LC_ALL': 'C'})
    if p.returncode:
        raise RuntimeError(f'{args[0]} returned {p.returncode}')
    return p.stdout.strip()


def auto_profiles():
    for folder in ('/etc/NetworkManager/system-connections', '/run/NetworkManager/system-connections'):
        for path in Path(folder).glob('*'):
            if (not path.is_file() or path.is_symlink() or path.name.startswith('.')
                    or path.name.endswith(('.bak', '.backup', '.old', '.tmp', '~'))):
                continue
            try:
                p = configparser.ConfigParser(interpolation=None)
                p.read_string(path.read_text())
                section = 'wifi' if p.has_section('wifi') else '802-11-wireless'
                if (p.get('connection', 'type', fallback='') in ('wifi', '802-11-wireless')
                        and p.get('connection', 'interface-name', fallback='') in ('', 'wlan0')
                        and p.get(section, 'mode', fallback='infrastructure') == 'infrastructure'
                        and p.getboolean('connection', 'autoconnect', fallback=True)
                        and p.get(section, 'ssid', fallback='')):
                    return True
            except (OSError, UnicodeError, ValueError, configparser.Error):
                continue
    return False


def has_mesh_peers():
    try:
        cfg = json.loads(Path('/etc/bmi30-network/config.json').read_bytes())
        return bool(cfg.get('automatic') and not cfg.get('observe') and cfg.get('peers'))
    except (OSError, ValueError, AttributeError):
        return False


def prepare_shared_radio():
    # Called by the existing early boot owner on a verified primary-AP layout.
    # An unselected release cannot supply executable system policy.
    import hashlib
    path = Path('/home/techaid/Documents/host/bmi30_active_runtime/project/host/bmi30_shared_radio_preboot.py')
    if not path.is_file() or command('systemctl', 'show', '-p', 'ActiveState', '--value', 'NetworkManager.service') != 'inactive':
        return
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != '0fcccf813cbb06ce9e1d71ba486aebfdc8daa702b2c67856cc9f9df649014429':
        return
    module = {'__name__': 'bmi30_shared_radio_preboot', '__file__': str(path)}
    exec(compile(raw, str(path), 'exec'), module)
    if module['prepare']():
        print('[HOTSPOT] Prepared shared 5 GHz radio at 20 MHz', flush=True)


def initial_allowed():
    try:
        prepare_shared_radio()
    except Exception as exc:
        print('[HOTSPOT] Shared radio preparation skipped:', type(exc).__name__, flush=True)
    import access_policy
    return permissions().get('wifi', True) is True and not access_policy.offline_mode() and auto_profiles()


def startup():
    if permissions().get('hotspot', True) is not True:
        return 'disabled'
    # NM starts before the hotspot service. On a cold boot let an already
    # configured router finish associating, so the AP can follow its channel.
    # A running AP (including a manual recovery) must never pay this delay.
    import access_policy
    if primary_layout():
        if not associated():
            for name in ('wlan0', 'wlan0ap'):
                power = command('iw', 'dev', name, 'get', 'power_save')
                if power == 'Power save: on':
                    command('iw', 'dev', name, 'set', 'power_save', 'off')
            quiet_primary()
        return 'primary-ap'
    if (permissions().get('wifi', True) is True and not access_policy.offline_mode()
            and managed() and auto_profiles() and not associated()
            and not command('nmcli', '-g', 'GENERAL.CON-UUID', 'device', 'show', 'wlan0ap').strip('-')):
        deadline = time.monotonic() + AUTO_WINDOW
        while time.monotonic() < deadline:
            if associated():
                return 'connected'
            time.sleep(.25)
        with locked() as state:
            state['next_retry'] = time.monotonic() + AUTO_RETRY
    return update('bootstrap')


@contextmanager
def locked():
    import fcntl
    ROOT.mkdir(mode=0o700, exist_ok=True)
    info = ROOT.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('Unsafe station state directory')
    with (ROOT / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = ROOT / 'station.json'
        state = json.loads(path.read_bytes()) if path.exists() else {}
        yield state
        save_state(state)


def save_state(state):
    with tempfile.NamedTemporaryFile(mode='w', dir=ROOT, delete=False) as handle:
        temp = Path(handle.name)
        json.dump(state, handle)
        handle.flush()
        os.fsync(handle.fileno())
    try:
        os.replace(temp, ROOT / 'station.json')
    finally:
        temp.unlink(missing_ok=True)


def associated():
    link = command('iw', 'dev', 'wlan0', 'link')
    if link.startswith('Connected to '):
        return True
    if link != 'Not connected.':
        raise RuntimeError('Unknown station link state')
    return False


def managed():
    value = command('nmcli', '-g', 'GENERAL.NM-MANAGED', 'device', 'show', 'wlan0')
    if value not in ('yes', 'no'):
        raise RuntimeError('Unknown NetworkManager station state')
    return value == 'yes'


def set_managed(value):
    command('nmcli', 'device', 'set', 'wlan0', 'managed', 'yes' if value else 'no')
    if managed() != value:
        raise RuntimeError('NetworkManager station state readback failed')


def permissions():
    config = json.loads(Path('/home/techaid/Documents/host/bmi30_config.json').read_bytes())
    return config.get('channel_permissions', {})


def acquire(state, seconds, now):
    if not managed():
        if not state.get('owned'):
            layout = primary_layout()
            if not layout or layout.handoff() != 'released':
                return 'externally-unmanaged'
        else:
            set_managed(True)
    if primary_layout():
        command('ip', 'link', 'set', 'wlan0', 'up')
    state['lease'] = now + seconds
    return 'acquiring'


def quiet_primary():
    flags = int(Path('/sys/class/net/wlan0/flags').read_text().strip(), 16)
    if flags & 1 and not associated():
        command('ip', 'link', 'set', 'wlan0', 'down')


def acquisition_pending(state):
    """Keep an active NM association, including its DHCP or brief roaming window."""
    data = command('nmcli', '-g', 'GENERAL.STATE,GENERAL.CON-PATH', 'dev', 'show', 'wlan0').splitlines()
    if (len(data) != 2 or not re.fullmatch(r'/org/freedesktop/NetworkManager/ActiveConnection/\d+', data[1])
            or data[0].split(' ', 1)[0] not in ('40', '50', '60', '70', '80', '90', '100')):
        return False
    now = time.monotonic()
    # Keep one bounded window across repeated activation objects while disconnected.
    # A quiet station with no candidate does not receive a scan window here.
    if now >= state.setdefault('acquisition_until', now + 50):
        return False
    if state.get('next_retry', 0) > now + 30:
        state['next_retry'] = now + 30
    return True


def retain_managed_station():
    import access_policy
    try:
        layout=primary_layout()
        if not layout or access_policy.offline_mode() or access_policy.maintenance():
            return False
        allowed=permissions()
        if allowed.get('wifi',True) is not True or allowed.get('hotspot',True) is not True:
            return False
        if not int(Path('/sys/class/net/wlan0/flags').read_text().strip(),16)&1:
            return False
        # A previous release can be selected before its rollback handler runs.
        marker=Path('/home/techaid/Documents/host/bmi30_active_runtime/project/host/offline_hotspot_fix/managed_standby_install.py')
        if not marker.is_file():
            return False
        ident=active_ap()
        if not re.fullmatch(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}',ident):
            return False
        fields=command('nmcli','-g','connection.uuid,connection.interface-name,802-11-wireless.mode',
                       'connection','show','uuid',ident).splitlines()
        serial=Path('/proc/device-tree/serial-number').read_bytes().strip(b'\x00\n ').decode('ascii')
        # A renamed operator network still belongs to the active primary AP.
        return (fields==[ident,'wlan0ap','ap'] and bool(re.fullmatch(r'[0-9a-fA-F]{16}',serial))
                and layout.layout.ap_policy._owned_identity(Path('/'), serial.lower()))
    except (OSError,ValueError,TypeError,RuntimeError,subprocess.SubprocessError):
        return False


def quiet(state, *, protect=True):
    if managed():
        if associated():
            return 'connected'
        if protect and acquisition_pending(state):
            return 'router-pending'
        if protect and not state.get('manual') and not state.get('channel_txn') and retain_managed_station():
            return 'managed-standby'
        set_managed(False)
        state['owned'] = True
    if primary_layout():
        quiet_primary()
    return 'quiet'


def update(action, *, clients=0, automatic=False):
    with locked() as state:
        now = time.monotonic()
        if state.get('channel_txn'):
            if now < state['channel_txn']['expires']:
                return 'explicit-connection'
            settle_channel(state, False)
        if action in ('manual', 'scan') and permissions().get('wifi', True) is not True:
            raise ValueError('Station Wi-Fi is disabled')
        if associated():
            state.clear()
            return 'connected'
        if action in ('manual', 'scan'):
            result = acquire(state, MANUAL_WINDOW if action == 'manual' else AUTO_WINDOW, now)
            if result == 'externally-unmanaged':
                raise ValueError('Station is managed by another policy')
            state['manual'] = True
            return result
        if state.get('lease', 0) > now and (state.get('manual') or (automatic and not clients)):
            return 'acquiring'
        state.pop('lease', None)
        state.pop('manual', None)
        if action == 'tick' and automatic and not clients and now >= state.get('next_retry', 0):
            first = 'next_retry' not in state
            state['next_retry'] = now + AUTO_RETRY
            if auto_profiles() or (not first and has_mesh_peers()):
                return acquire(state, AUTO_WINDOW, now)
        return quiet(state, protect=automatic)


def standalone(local):
    """Protect an operating AP even with zero stations between association attempts."""
    return bool(local.get('ap', {}).get('ssid') and not local.get('bssid'))


def channel_frequency():
    info = command('iw', 'dev', 'wlan0ap', 'info')
    match = re.search(r'^\s*channel \d+ \((\d+) MHz\)', info, re.M)
    return int(match[1]) if match else 0


def radio(link):
    if link.startswith('Connected to '):
        match = re.search(r'^\s*freq:\s*(\d+)', link, re.M)
        if not match:
            raise ValueError('Connected station frequency unavailable')
        freq = int(match[1])
        if freq == 2484:
            return 'bg', 14, 1
        if 2412 <= freq <= 2472 and (freq-2407) % 5 == 0:
            return 'bg', (freq-2407)//5, 1
        if 5000 < freq <= 5900 and (freq-5000) % 5 == 0:
            return 'a', (freq-5000)//5, 1
        raise ValueError('Unknown station frequency')
    if link.strip() != 'Not connected.':
        raise ValueError('Unknown station link')
    layout = primary_layout()
    if layout and layout.POLICY.exists() and layout.layout.ap_policy.hotspot_required():
        band, channel = layout.layout.ap_policy.standalone_radio()
        return band, channel, 0
    return ('a', 36, 0) if layout else ('bg', 6, 0)


def bss_rows():
    import dbus
    nm = 'org.freedesktop.NetworkManager'
    bus = dbus.SystemBus()
    mgr = dbus.Interface(bus.get_object(nm, '/org/freedesktop/NetworkManager'), nm)
    device = bus.get_object(nm, mgr.GetDeviceByIpIface('wlan0'))
    rows = []
    for path in dbus.Interface(device, nm+'.Device.Wireless').GetAllAccessPoints():
        try:
            p = dbus.Interface(bus.get_object(nm, path), 'org.freedesktop.DBus.Properties').GetAll(nm+'.AccessPoint')
        except dbus.DBusException as exc:
            if exc.get_dbus_name() in ('org.freedesktop.DBus.Error.UnknownMethod', 'org.freedesktop.DBus.Error.UnknownObject'):
                continue  # The observed BSS disappeared while reading the cache.
            raise
        rows.append((bytes(p['Ssid']), str(p['HwAddress']).lower(), int(p['Frequency']),
                     int(p['Strength']), str(path), int(p['LastSeen'])))
    return rows


def select_bss(rows, ssid, pinned, current, now):
    mac = r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}'
    if not isinstance(ssid, str) or not 1 <= len(ssid.encode()) <= 32:
        raise ValueError('Invalid SSID')
    if not isinstance(pinned, str) or (pinned and not re.fullmatch(mac, pinned.lower())):
        raise ValueError('Invalid BSSID')
    candidates = [r for r in rows if r[0] == ssid.encode() and re.fullmatch(mac, r[1])
                  and (not pinned or r[1] == pinned.lower())
                  and re.fullmatch(r'/org/freedesktop/NetworkManager/AccessPoint/[0-9]+', r[4])
                  and r[5] >= 0 and -1 <= now-r[5] <= 90]
    return min(candidates, key=lambda r: (r[2] != current, -r[3], r[1])) if candidates else None


def active_ap():
    return command('nmcli', '-g', 'GENERAL.CON-UUID', 'dev', 'show', 'wlan0ap')


def apply_ap_channel(ident, freq):
    import network
    band, channel, _ = radio('Connected to selected\n\tfreq: ' + str(freq))
    # Change only the in-memory settings. The original security and profile are retained.
    network.run('nmcli', 'con', 'modify', '--temporary', 'uuid', ident, 'wifi.band', band, 'wifi.channel', str(channel))
    network.run('nmcli', '--wait', '14', 'con', 'up', 'uuid', ident, 'ifname', 'wlan0ap', timeout=17)
    for _ in range(10):
        if active_ap() == ident and channel_frequency() == freq:
            return
        time.sleep(.2)
    raise RuntimeError('Hotspot channel did not change')


def checkpoint_close(path, success):
    import dbus
    nm = 'org.freedesktop.NetworkManager'
    mgr = dbus.Interface(dbus.SystemBus().get_object(nm, '/org/freedesktop/NetworkManager'), nm)
    if not success:
        result = mgr.CheckpointRollback(path, timeout=20)
        if any(int(v) for v in result.values()):
            raise RuntimeError('NetworkManager checkpoint rollback incomplete')
    mgr.CheckpointDestroy(path)


def await_restored_ap(ident, freq):
    # CheckpointRollback acknowledges the operation before WPA/NM finish
    # reactivating the AP. A second up here interrupts the driver's first start.
    for _ in range(25):
        try:
            if (command('nmcli','-g','GENERAL.STATE','dev','show','wlan0ap').startswith('100 ')
                    and active_ap() == ident and channel_frequency() == freq):
                return True
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            pass
        time.sleep(.2)
    return False


def settle_channel(state, success):
    import network
    txn = state['channel_txn']
    if success:
        checkpoint_close(txn['checkpoint'], True)
    else:
        if txn['moving']:
            # NM may consult the in-memory profile again when it restores its
            # active connection. Put its original channel back without a restart.
            network.run('nmcli', 'con', 'modify', '--temporary', 'uuid', txn['ap'],
                        'wifi.band', txn['old_band'], 'wifi.channel', txn['old_channel'])
        try:
            checkpoint_close(txn['checkpoint'], False)
        except Exception:
            # NM also restores this checkpoint autonomously if the portal or
            # service dies. Check the original AP independently either way.
            pass
        if txn['moving']:
            if not await_restored_ap(txn['ap'], txn['old_freq']):
                apply_ap_channel(txn['ap'], txn['old_freq'])
                network.run('nmcli', 'con', 'modify', '--temporary', 'uuid', txn['ap'],
                            'wifi.band', txn['old_band'], 'wifi.channel', txn['old_channel'])
    state.pop('channel_txn')
    state.pop('manual', None)
    state.pop('lease', None)
    save_state(state)


def channel_pending():
    if not (ROOT / 'station.json').is_file():
        return False
    with locked() as state:
        if not state.get('channel_txn'):
            return False
        if state['channel_txn']['expires'] <= time.monotonic():
            settle_channel(state, False)
            return False
        return True


def begin_connect(ssid, pinned='', *, protected_primary=False):
    import network
    with locked() as state:
        now = time.monotonic()
        if state.get('channel_txn'):
            if now < state['channel_txn']['expires']:
                raise ValueError('Another Wi-Fi connection is in progress')
            settle_channel(state, False)
        if permissions().get('wifi', True) is not True:
            raise ValueError('Station Wi-Fi is disabled')
        if not protected_primary and not primary_layout():
            return {'ok': True, 'ticket':'', 'bssid':'', 'ap_path':'', 'moved':False}
        ident, current = active_ap(), channel_frequency()
        if not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', ident) or not current:
            return {'ok': True, 'ticket':'', 'bssid':'', 'ap_path':'', 'moved':False}
        role = network.nm_fields('connection', ident, ['802-11-wireless.mode', 'connection.interface-name',
                                  '802-11-wireless.band', '802-11-wireless.channel'])
        if role.get('802-11-wireless.mode') != 'ap' or role.get('connection.interface-name') != 'wlan0ap':
            raise ValueError('Active hotspot role is unknown')
        row = select_bss(bss_rows(), ssid, pinned, current, time.clock_gettime(time.CLOCK_BOOTTIME))
        if pinned and not row:
            raise ValueError('Selected access point is not visible')
        freq, bssid, ap_path = (row[2], row[1], row[4]) if row else (current, '', '')
        moving = freq != current
        ck = network.Checkpoint(('wlan0', 'wlan0ap') if moving else ('wlan0',), timeout=95)
        txn = {'ticket': str(uuid.uuid4()), 'checkpoint': str(ck.path), 'expires': now+85,
               'moving': moving, 'ap': ident, 'old_freq': current, 'freq': freq, 'bssid': bssid, 'ssid':ssid,
               'old_band': role.get('802-11-wireless.band', ''), 'old_channel': role.get('802-11-wireless.channel', '0')}
        state.update(channel_txn=txn, manual=True, lease=txn['expires'])
        save_state(state)  # Make rollback possible before changing either interface.
        try:
            if moving:
                if associated():
                    network.run('nmcli', '--wait', '5', 'dev', 'disconnect', 'wlan0', timeout=7)
                apply_ap_channel(ident, freq)
        except Exception:
            settle_channel(state, False)
            raise
        return {'ok': True, 'ticket':txn['ticket'], 'bssid':bssid, 'ap_path':ap_path, 'moved':moving}


def finish_connect(ticket, success):
    with locked() as state:
        txn = state.get('channel_txn')
        if not txn or not isinstance(ticket, str) or not ticket or txn['ticket'] != ticket or type(success) is not bool:
            raise ValueError('Unknown Wi-Fi transaction')
        if success:
            try:
                link = command('iw', 'dev', 'wlan0', 'link').lower()
                ok = (link.startswith('connected to ' + txn['bssid'])
                      and (not txn['bssid'] or bool(re.search(r'^\s*freq:\s*'+str(txn['freq'])+r'\s*$', link, re.M)))
                      and active_ap() == txn['ap'] and channel_frequency() == txn['freq']
                      and bool(command('ip', '-4', '-o', 'addr', 'show', 'dev', 'wlan0', 'scope', 'global')))
                if ok and not txn['bssid']:
                    import dbus
                    nm = 'org.freedesktop.NetworkManager'
                    bus = dbus.SystemBus()
                    mgr = dbus.Interface(bus.get_object(nm, '/org/freedesktop/NetworkManager'), nm)
                    dev = bus.get_object(nm, mgr.GetDeviceByIpIface('wlan0'))
                    path = dbus.Interface(dev, 'org.freedesktop.DBus.Properties').Get(nm+'.Device.Wireless','ActiveAccessPoint')
                    active = dbus.Interface(bus.get_object(nm, path), 'org.freedesktop.DBus.Properties')
                    ok = bytes(active.Get(nm+'.AccessPoint','Ssid')) == txn['ssid'].encode()
            except Exception:
                ok = False
        else:
            ok = False
        settle_channel(state, ok)
        return {'ok': ok, 'restored': not ok}


def reserve_candidate(candidate_mhz):
    # Only an automatic STA acquisition may be extended for a known same-channel
    # router/peer. The authenticated explicit portal connection owns its window.
    with locked() as state:
        now = time.monotonic()
        if (state.get('manual') or state.get('lease', 0) <= now or not managed() or associated()
                or acquisition_pending(state) or not candidate_mhz or channel_frequency() != candidate_mhz
                or command('iw', 'dev', 'wlan0ap', 'station', 'dump')):
            return False
        state['lease'] = now + MANUAL_WINDOW
        return True


def release():
    if not ROOT.exists():
        return
    with locked() as state:
        if state.get('channel_txn'):
            settle_channel(state, False)
        layout = primary_layout()
        if layout:
            layout.handoff()
        if state.get('owned') and not associated() and not managed():
            set_managed(True)
        if layout and managed():
            command('ip', 'link', 'set', 'wlan0', 'up')
        state.clear()


if __name__ == '__main__':
    # Called by the dedicated hotspot owner, before activating the AP.
    # An already associated router connection keeps its original NM ownership.
    import sys
    if sys.argv[1:] == ['--radio']:
        print(*radio(command('iw', 'dev', 'wlan0', 'link')))
    elif sys.argv[1:] == ['--bootstrap']:
        startup()
    else:
        raise SystemExit(2)
