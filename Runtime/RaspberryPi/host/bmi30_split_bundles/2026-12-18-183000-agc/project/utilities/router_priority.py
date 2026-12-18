"""Use persistent station profile priorities in the BMI30 route chooser."""
from pathlib import Path
import re
import stat
import subprocess


def profiles():
    from gi.repository import GLib
    result = {}
    for path in Path('/etc/NetworkManager/system-connections').glob('*.nmconnection'):
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid or info.st_mode & 0o077:
                continue
            k = GLib.KeyFile.new()
            k.load_from_file(str(path), GLib.KeyFileFlags.NONE)
            def value(section, key, default=''):
                try:
                    return k.get_string(section, key)
                except GLib.Error:
                    return default
            wifi = 'wifi' if k.has_group('wifi') else '802-11-wireless'
            name = value('connection', 'id').lower()
            if (value('connection', 'type') not in ('wifi', '802-11-wireless')
                    or value('connection', 'interface-name') not in ('', 'wlan0')
                    or value(wifi, 'mode', 'infrastructure') != 'infrastructure'
                    or name.startswith(('bmi30-net-', 'bmi30-peer-', 'bmi30-central-'))):
                continue
            ssid = value(wifi, 'ssid')
            if re.fullmatch(r'(?:[0-9]{1,3};)+', ssid):
                ssid = bytes(map(int, ssid[:-1].split(';'))).decode()
            ident = value('connection', 'uuid')
            if ssid and not ssid.upper().startswith('BMI30') and re.fullmatch(r'[0-9a-fA-F-]{36}', ident):
                result.setdefault(ssid, {})[ident] = int(value('connection', 'autoconnect-priority', '0'))
        except (FileNotFoundError, UnicodeError, GLib.Error, ValueError):
            continue
    return result


def levels():
    return {ssid: max(rows.values()) for ssid, rows in profiles().items()}


def set_priority(ssid, priority):
    import fcntl
    if not isinstance(ssid, str) or type(priority) is not int or not -999 <= priority <= 999:
        raise ValueError('Invalid network priority')
    with open('/run/bmi30-router-priority.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        original = profiles().get(ssid)
        if not original:
            raise ValueError('Unknown saved router')
        def update(ident, level):
            subprocess.run(['nmcli', 'connection', 'modify', 'uuid', ident,
                            'connection.autoconnect-priority', str(level)], check=True,
                           timeout=12, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        changed = []
        try:
            for ident, old in original.items():
                if old != priority:
                    update(ident, priority)
                    changed.append(ident)
            if set(profiles().get(ssid, {}).values()) != {priority}:
                raise RuntimeError('Priority readback failed')
        except Exception:
            for ident in reversed(changed):
                update(ident, original[ident])
            raise
    return {'ok': True, 'priority': priority}


def restrict_choices(local, choices, priorities, healthy):
    """Keep fallback available when the current BSS fails its WAN probe."""
    current = local.get('bssid', '').lower()
    if not healthy:
        alternatives = [c for c in choices if c['bssid'].lower() != current]
        if alternatives:
            choices = alternatives
    direct = [c for c in choices if c.get('kind') == 'direct' and c.get('signal', 0) >= 40]
    current_level = priorities.get(local.get('ssid'), 0)
    if not direct:
        return choices, False
    best = max(priorities.get(c['ssid'], 0) for c in direct)
    live = healthy and local.get('uplink') == 'wifi' and not local.get('parent') and local.get('signal', 0) >= 40
    if live and current_level > best:
        return [], False
    values = {priorities.get(c.get('ssid'), 0) if c.get('kind') == 'direct' else 0 for c in choices}
    if len(values) == 1 and (not live or current_level == best):
        return choices, False
    if best < 0 and any(c.get('kind') == 'relay' for c in choices):
        return [c for c in choices if c.get('kind') == 'relay'], False
    selected = [c for c in direct if priorities.get(c['ssid'], 0) == best]
    return selected, live and best > current_level
