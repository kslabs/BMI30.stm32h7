"""Prepare the CM5 primary interface as AP before NM starts; preserve other owners."""
import configparser
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import radio_layout as layout

CONFIG = Path('/home/techaid/Documents/host/bmi30_config.json')
POLICY = Path('/etc/bmi30-hotspot-policy/config.json')
PROFILE_DIR = Path('/etc/NetworkManager/system-connections')
OWNED = Path('/run/bmi30-offline-hotspot-fix/primary.json')
AP_HOLD = Path('/run/NetworkManager/conf.d/91-bmi30-initial-station.conf')
AP_HOLD_BYTES = b'[device-bmi30-initial-station]\nmatch-device=interface-name:wlan0ap\nmanaged=0\n'
COMPATIBLE = ('usr/local/bin/bmi30-hotspot.sh', 'usr/local/sbin/bmi30-refresh-network-identity.sh',
              'opt/bmi30-network/access.py', 'opt/bmi30-network/network.py',
              'opt/bmi30-network/service.py', 'opt/bmi30-network/station_window.py')


def trusted_file(path, mode):
    if path.resolve() != path or not path.is_file():
        return False
    info = path.stat()
    return (stat.S_ISREG(info.st_mode) and info.st_uid == info.st_gid == 0
            and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == mode)


def managed(kernel):
    value = kernel.run(['nmcli', '-g', 'GENERAL.NM-MANAGED', 'device', 'show', 'wlan0'])
    if value not in ('yes', 'no'):
        raise RuntimeError('station_managed_state_unknown')
    return value == 'yes'


def may_wake(kernel):
    # Older NM versions report only a generic reason. Inspect the remaining
    # effective device settings after removing our own file before overriding
    # a stale soft default. keyfile.unmanaged-devices is strict in NM itself.
    reason = kernel.run(['nmcli', '-g', 'GENERAL.REASON', 'device', 'show', 'wlan0'])
    if reason.split(' ', 1)[0] not in ('0', '1', '3', '69', '70', '74'):
        return False
    config = configparser.ConfigParser(interpolation=None, strict=False)
    config.read_string(kernel.run(['NetworkManager', '--print-config']))
    for section in config.sections():
        if (section == 'device' or section.startswith('device-')) and not config.getboolean(section, 'managed', fallback=True):
            match = config.get(section, 'match-device', fallback='').strip()
            # A different literal interface rule cannot apply to wlan0. Leave
            # ambiguous selectors under that administrator's control.
            other = re.fullmatch(r'interface-name:([a-zA-Z0-9_.-]+)', match)
            if not other or other[1] == 'wlan0':
                return False
    rules = kernel.run(['udevadm', 'info', '-q', 'property', '-p', '/sys/class/net/wlan0'])
    props = dict(line.split('=', 1) for line in rules.splitlines() if '=' in line)
    return (props.get('NM_UNMANAGED', '0').lower() in ('0', 'false', 'no')
            and props.get('ID_NET_MANAGED_BY', 'org.freedesktop.NetworkManager') == 'org.freedesktop.NetworkManager')


def handoff(kernel=None):
    """Release our precise boot setting; NetworkManager evaluates other rules itself."""
    k = kernel or Kernel()
    if not primary() or not trusted_file(layout.STATUS, 0o600) or not trusted_file(layout.STA_HOLD, 0o644):
        return 'unowned'
    receipt = json.loads(layout.STATUS.read_bytes())
    if (receipt.get('ok') is not True or receipt.get('layout') != 'primary-AP-virtual-STA'
            or layout.STA_HOLD.read_bytes() != layout.STA_HOLD_BYTES):
        return 'unowned'
    probe = k.probe()
    layout.hardware(probe)
    if not layout.exact_layout(probe) or not k.nm_active():
        return 'unowned'
    k.hold_sta(False)
    released = False
    try:
        k.run(['nmcli', 'general', 'reload', 'conf'])
        # NM may leave an externally created virtual interface unmanaged while
        # its netdev is down. Let it see the link before waiting for ownership.
        k.run(['ip', 'link', 'set', 'wlan0', 'up'])
        if not managed(k) and may_wake(k):
            k.run(['nmcli', 'device', 'set', 'wlan0', 'managed', 'yes'])
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if managed(k):
                released = True
                return 'released'
            time.sleep(.1)
        return 'externally-unmanaged'
    finally:
        # A failed first automatic attempt must not consume the capability
        # needed for a later explicit scan/connection.
        if not released:
            k.hold_sta(True)
            k.run(['nmcli', 'general', 'reload', 'conf'])
            if not managed(k):
                k.run(['ip', 'link', 'set', 'wlan0', 'down'])


class Kernel(layout.Kernel):
    def profiles(self):
        # NM also uses root-owned symlinks to /dev/null as keyfile masks.
        # Never follow such a link or compare it as contents of an active profile.
        hashes = {}
        for path in sorted(PROFILE_DIR.iterdir()):
            if path.is_symlink():
                target = os.readlink(path)
                if path.lstat().st_uid != 0 or target != '/dev/null':
                    raise layout.LayoutError('foreign_profile_symlink')
                hashes[path.name] = 'mask:/dev/null'
            elif path.is_file():
                hashes[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
        return hashes


def enabled():
    settings = json.loads(CONFIG.read_bytes())
    return (settings.get('channel_permissions', {}).get('hotspot', True) is True
            and (not POLICY.exists() or layout.ap_policy.hotspot_required()))


def primary():
    if not trusted_file(OWNED, 0o600):
        return False
    data = json.loads(OWNED.read_bytes())
    return data.get('boot_id') == Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def station_tools():
    sys.path.insert(0, '/opt/bmi30-network')
    import station_window
    return station_window


def create_ap_hold():
    # radio_layout just checked and populated the same root-owned NM directory.
    if AP_HOLD.exists() or AP_HOLD.is_symlink():
        return trusted_file(AP_HOLD, 0o644) and AP_HOLD.read_bytes() == AP_HOLD_BYTES
    with AP_HOLD.open('xb') as out:
        os.fchmod(out.fileno(), 0o644)
        out.write(AP_HOLD_BYTES)
    return True


def initial_station(kernel=None):
    if not (trusted_file(AP_HOLD, 0o644) and AP_HOLD.read_bytes() == AP_HOLD_BYTES):
        return 'no-window'
    k = kernel or Kernel()
    try:
        if not primary() or not compatible():
            return 'previous-owner'
        s = station_tools()
        if not enabled() or not s.initial_allowed():
            return 'disabled'
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if k.run(['nmcli', '-g', 'GENERAL.NM-MANAGED', 'dev', 'show', 'wlan0'], check=False) in ('yes','no'):
                break
            time.sleep(.15)
        else:
            return 'registration-timeout'
        current = k.run(['nmcli','-g','GENERAL.CON-UUID','dev','show','wlan0ap'], check=False)
        if re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', current):
            return 'already-active'
        if handoff(k) != 'released':
            return 'externally-unmanaged'
        while time.monotonic() < deadline:
            if k.run(['nmcli','-g','GENERAL.STATE','dev','show','wlan0']).startswith('100 ') and s.associated():
                # The ordinary AP bootstrap reads the established STA frequency.
                # Until then NM must not activate a stale AP channel on this PHY.
                k.run(['nmcli','dev','set','wlan0ap','autoconnect','no'])
                return 'connected'
            time.sleep(.25)
        with s.locked() as state:
            state['next_retry'] = time.monotonic() + s.AUTO_RETRY
            if not s.associated():
                s.quiet(state)
        return 'router-unavailable'
    finally:
        if trusted_file(AP_HOLD, 0o644) and AP_HOLD.read_bytes() == AP_HOLD_BYTES:
            AP_HOLD.unlink()
            k.run(['nmcli','general','reload','conf'])


def compatible(root=Path('/')):
    path = root / 'var/lib/bmi30-offline-hotspot-fix/receipt.json'
    if not trusted_file(path, 0o600):
        return False
    try:
        receipt = json.loads(path.read_bytes())
        if (receipt['component'] != 'bmi30-offline-hotspot-fix' or receipt['state'] != 'installed'
                or receipt['scheme'] not in ('network-0.2.4', 'network-0.2.11')):
            return False
        for rel in COMPATIBLE:
            path = root / rel
            if (path.resolve() != path or not path.is_file()
                    or hashlib.sha256(path.read_bytes()).hexdigest() != receipt['files'][rel]['after']):
                return False
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return True


def prepare():
    if not compatible():
        return {'state': 'previous-owner'}
    if not enabled():
        return {'state': 'disabled'}
    # This file-based owner is already gated by the installed legacy component
    # and the operator's AP permission. Never install a second persistent policy.
    required = layout.ap_policy.hotspot_required
    layout.ap_policy.hotspot_required = lambda: True
    k = Kernel()
    try:
        result = layout.prepare(k)
    except layout.LayoutError as exc:
        if str(exc) == 'radio_layout_failed_rollback_incomplete':
            raise
        # Preflight errors occur before mutation. Transactional errors must
        # positively verify restored link types/IDs, MACs and profile hashes.
        return {'state': 'legacy', 'reason': str(exc)}
    finally:
        layout.ap_policy.hotspot_required = required
    if result.get('ok') and result.get('layout') == 'primary-AP-virtual-STA':
        OWNED.parent.mkdir(mode=0o700, exist_ok=True)
        p = OWNED.parent.lstat()
        if not stat.S_ISDIR(p.st_mode) or p.st_uid != 0 or stat.S_IMODE(p.st_mode) != 0o700:
            raise ValueError('Unsafe primary state directory')
        data = {'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip()}
        temp = OWNED.with_name('primary-' + str(os.getpid()))
        with temp.open('x') as out:
            os.fchmod(out.fileno(), 0o600)
            json.dump(data, out)
        os.replace(temp, OWNED)
        if not k.nm_active() and station_tools().initial_allowed():
            create_ap_hold()
    return result


if __name__ == '__main__':
    if os.geteuid() != 0:
        raise SystemExit('root_required')
    if sys.argv[1:] == ['--prepare']:
        signal.signal(signal.SIGTERM, lambda *_: setattr(layout, 'STOP', True))
        print(json.dumps(prepare(), sort_keys=True))
    elif sys.argv[1:] == ['--handoff']:
        print(handoff())
    elif sys.argv[1:] == ['--initial-station']:
        print(initial_station())
    else:
        raise SystemExit('expected --prepare or --handoff')
