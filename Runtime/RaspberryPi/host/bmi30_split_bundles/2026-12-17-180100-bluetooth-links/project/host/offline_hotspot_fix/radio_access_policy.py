"""One explicit Wi-Fi radio switch; wired access is never disabled.

Installed as an additive release component.  This module never changes a
Wi-Fi password, profile identity, addressing, detector setting or Ethernet
connection state.  Existing owner modules receive small rendered guards.
"""
import argparse
import ast
import configparser
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time

SETTINGS = Path('/var/lib/bmi30-access/settings.json')
CONFIG = Path('/home/techaid/Documents/host/bmi30_config.json')
PROFILES = Path('/etc/NetworkManager/system-connections')
UNIT_DIRECTORY = Path('/etc/systemd/system')
COMM_PARENTS = frozenset({
    '60b00003c2e6846080732b951a5edbc6cc69d6e9aea85627d117981e7d73cc59',
    'b3109b51f1ec9b02c7b1a9288254dd4928fdbed984f835b9e9351f9e87dd0ef5',
})


def load(path):
    path = Path(path)
    if not path.exists():
        return {}
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 1048576:
        raise ValueError('Unsafe radio policy file')
    value = json.loads(path.read_bytes())
    if not isinstance(value, dict):
        raise ValueError('Invalid radio policy')
    return value


def enabled(settings=None):
    try:
        value = load(SETTINGS if settings is None else settings).get('radio_enabled', True)
        return value if type(value) is bool else False
    except (OSError, ValueError):
        return False


def permissions(value, radio=None):
    """Keep the cable rescue path even for old or unreadable preferences."""
    result = dict(value) if isinstance(value, dict) else dict(wifi=False, hotspot=False, remote=False)
    result['ethernet'] = True
    if not (enabled() if radio is None else radio):
        result.update(wifi=False, hotspot=False)
    return result


def _atomic(path, body):
    path = Path(path)
    previous = path.lstat() if path.exists() else None
    if path.is_symlink() or (previous and not stat.S_ISREG(previous.st_mode)):
        raise ValueError('Unsafe radio policy destination')
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.radio-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as output:
            output.write(body)
            output.flush()
            os.fsync(output.fileno())
            if previous and hasattr(os, 'fchown'):
                os.fchown(output.fileno(), previous.st_uid, previous.st_gid)
            mode = stat.S_IMODE(previous.st_mode) if previous else 0o600
            if hasattr(os, 'fchmod'):
                os.fchmod(output.fileno(), mode)
            else:
                os.chmod(temporary, mode)
        os.replace(temporary, path)
        if hasattr(os, 'O_DIRECTORY'):
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


def save_flag(value, settings=None):
    if type(value) is not bool:
        raise ValueError('Radio switch requires a boolean')
    path = SETTINGS if settings is None else Path(settings)
    payload = load(path)
    payload['radio_enabled'] = value
    _atomic(path, (json.dumps(payload, ensure_ascii=False) + '\n').encode())


def ensure_ethernet(config=None, profiles=None):
    """Repair the old Ethernet-off preference without activating a profile."""
    config = CONFIG if config is None else Path(config)
    profiles = PROFILES if profiles is None else Path(profiles)
    payload = load(config)
    saved = payload.get('channel_permissions', {})
    if not isinstance(saved, dict):
        saved = {}
    if saved.get('ethernet') is not True:
        payload['channel_permissions'] = {**saved, 'ethernet': True}
        _atomic(config, (json.dumps(payload, ensure_ascii=False, indent=2) + '\n').encode())
    changed = 0
    if profiles.is_dir():
        for path in sorted(profiles.iterdir()):
            # Use NetworkManager's normal keyfile exclusion rules.
            if (not path.is_file() or path.is_symlink() or path.name.startswith('.')
                    or path.name.endswith('~') or '.bmi30bak.' in path.name
                    or re.search(r'\.[A-Za-z0-9]{6}$', path.name)
                    or path.suffix.lower() in ('.pem', '.der')):
                continue
            parser = configparser.ConfigParser(interpolation=None, strict=False)
            parser.optionxform = str
            parser.read_string(path.read_text())
            if parser.get('connection', 'type', fallback='') not in ('ethernet', '802-3-ethernet'):
                continue
            if parser.get('connection', 'autoconnect', fallback='true').lower() in ('true', 'yes', '1'):
                continue
            parser['connection']['autoconnect'] = 'true'
            output = io.StringIO()
            parser.write(output, space_around_delimiters=False)
            _atomic(path, output.getvalue().encode())
            changed += 1
    return changed


def _run(*args, check=True, timeout=20):
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError('Radio command failed: ' + args[0])
    return result.stdout.strip()


def set_enabled(supervisor, value, run):
    if type(value) is not bool:
        raise ValueError('Radio switch requires a boolean')
    # The durable intent precedes all radio changes.  A failed disable keeps
    # the conservative flag so owner repair loops cannot turn Wi-Fi back on.
    supervisor.save({'radio_enabled': value})
    ensure_ethernet()
    if value:
        # A radio-off boot made Wi-Fi keyfiles non-autoconnecting through the
        # normal channel owner.  Restore that owner's saved choices before NM
        # is allowed to acquire a station again.
        run('python3', '/opt/bmi30-network/communication_recovery.py', '--prepare', timeout=35)
        run('nmcli', 'connection', 'reload')
    run('nmcli', 'device', 'set', 'eth0', 'managed', 'yes', 'autoconnect', 'yes')
    run('rfkill', 'unblock' if value else 'block', 'wifi')
    run('nmcli', 'radio', 'wifi', 'on' if value else 'off')
    if value:
        restore_layout(run)


def restore_layout(run):
    """Complete skipped boot owners before Access repairs its owned AP.

    Starting an already active oneshot is idempotent.  On a radio-off boot,
    however, its ExecCondition skipped the layout and it remains inactive.
    The explicit ON action must then run the same verified owner, rather than
    letting Access invent an alternate physical interface arrangement.
    """
    for unit in ('bmi30-always-hotspot-prepare.service', 'bmi30-primary-ap.service'):
        if (UNIT_DIRECTORY / unit).is_file():
            run('systemctl', 'start', unit, timeout=150)
            break
    if (UNIT_DIRECTORY / 'bmi30-hotspot.service').is_file():
        run('systemctl', 'start', 'bmi30-hotspot.service', timeout=60)


def recovery_enabled(run, settings=None):
    """Called only for a new, locally validated K1 recovery generation."""
    path = SETTINGS if settings is None else Path(settings)
    payload = load(path)
    # A *new physical* K1 generation means restore communication, including
    # ending an old autonomous test.  Ordinary radio ON preserves that test.
    payload.update(radio_enabled=True, offline_mode=False)
    _atomic(path, (json.dumps(payload, ensure_ascii=False) + '\n').encode())
    run('rfkill', 'unblock', 'wifi')
    run('nmcli', 'radio', 'wifi', 'on')
    restore_layout(run)


def status(last_action, pending=False, portal=False):
    try:
        offline = load(SETTINGS).get('offline_mode', False)
    except (OSError, ValueError):
        offline = True
    return dict(status='radio-disabled', checked_at=time.time(), radio_enabled=False,
                ethernet_always_on=True, offline_mode=offline,
                ap=False, dns=False, dhcp_process=False, portal=bool(portal), clients=0,
                last_action=last_action, pending=bool(pending))


def prepare(run=_run, *, config=None, profiles=None, settings=None):
    changed = ensure_ethernet(config, profiles)
    if not enabled(settings):
        # This runs before NetworkManager at boot.  Unlike `ip link down`, a
        # kernel Wi-Fi soft block cannot be undone by an AP/STA repair loop.
        run('rfkill', 'block', 'wifi')
    return changed


def _replace_node(source, node, replacement):
    lines = source.decode().splitlines(keepends=True)
    lines[node.lineno - 1:node.end_lineno] = [replacement]
    result = ''.join(lines).encode()
    compile(result, 'radio-rendered.py', 'exec')
    return result


def render_network(source):
    """Guard the currently receipt-validated Network owner, at its own path."""
    tree = ast.parse(source)
    classes = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'Network']
    if len(classes) != 1 or b'import radio_access_policy' in source:
        raise ValueError('Unexpected Network owner')
    methods = [n for n in classes[0].body if isinstance(n, ast.FunctionDef) and n.name == 'permissions']
    if len(methods) != 1:
        raise ValueError('Unexpected Network permission method')
    node = methods[0]
    old = ast.get_source_segment(source.decode(), node)
    if ('channel_permissions' not in old or 'portal_config' not in old
            or len(node.args.args) != 1 or node.args.args[0].arg != 'self'):
        raise ValueError('Unknown Network permission contract')
    renamed = '    ' + old.replace('def permissions(', 'def _radio_previous_permissions(', 1) + '\n'
    # get_source_segment excludes indentation on only its first line.
    wrapper = '''
    def permissions(self):
        import radio_access_policy
        try:
            value = self._radio_previous_permissions()
        except (OSError, ValueError, TypeError):
            value = None
        return radio_access_policy.permissions(value)
'''
    return _replace_node(source, node, renamed + wrapper)


def render_communication(source):
    import hashlib
    if hashlib.sha256(source).hexdigest() not in COMM_PARENTS:
        raise ValueError('Unrecognized communication recovery owner')
    tree = ast.parse(source)
    functions = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    if not {'permissions', 'prepare_profiles', 'recover'} <= functions.keys() or b'import radio_access_policy' in source:
        raise ValueError('Unexpected communication recovery owner')
    node = functions['permissions']
    old = ast.get_source_segment(source.decode(), node)
    if 'channel_permissions' not in old or 'offline_mode' not in old:
        raise ValueError('Unknown communication permission contract')
    wrapper = '''
def permissions(config):
    import radio_access_policy
    try:
        value = _radio_previous_permissions(config)
    except (OSError, ValueError, TypeError):
        value = None
    return radio_access_policy.permissions(value)
'''
    result = _replace_node(source, node, old.replace('def permissions(', 'def _radio_previous_permissions(', 1) + '\n' + wrapper)
    old_branch = b"        if (channel == 'hotspot'"
    if old_branch in result:
        result = result.replace(old_branch, b"        if channel == 'ethernet':\n            new = 'true'\n        elif (channel == 'hotspot'", 1)
    else:
        old_branch = b'        if not allowed[channel]:\n'
        if result.count(old_branch) != 1:
            raise ValueError('Unknown communication profile permissions')
        result = result.replace(old_branch, b"        if channel == 'ethernet':\n            new = 'true'\n        elif not allowed[channel]:\n", 1)
    # Preserve the old recovery generation/idempotency checks.  Only a fresh
    # K1 event reaches this point, after the normal all-channel durable write.
    anchor = b"    atomic(config_path, json.dumps(config, ensure_ascii=False, indent=2) + '\\n')\n    prepare(config_path)"
    if result.count(anchor) != 1:
        raise ValueError('Unknown local recovery contract')
    result = result.replace(anchor, b"    atomic(config_path, json.dumps(config, ensure_ascii=False, indent=2) + '\\n')\n    import radio_access_policy\n    radio_access_policy.recovery_enabled(run)\n    prepare(config_path)")
    compile(result, 'communication_recovery.py', 'exec')
    return result


def render_portal(source):
    """Keep Ethernet unconditionally accessible and add the explicit radio UI."""
    text = source.decode()
    tree = ast.parse(text)
    assignment, = [n for n in tree.body if isinstance(n, ast.Assign)
                    and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)
                    and n.targets[0].id == 'BMI30_ACCESS_JS']
    javascript = ast.literal_eval(assignment.value)
    marker = "  const statuses = [...root.querySelectorAll('#bmi30-access-status,#bmi30-access-router-status')];"
    addition = '''  const radioSection = section('wifi', 'bmi30-radio-access',
    '<h3>Радиодоступ</h3>' +
    '<label><input id="bmi30-radio-enabled" type="checkbox"> Wi-Fi и беспроводной хотспот</label>' +
    '<p>Ethernet и портал по кабелю работают всегда.</p>');
  const radio = radioSection.querySelector('input');
'''
    if javascript.count(marker) != 1:
        raise ValueError('Unknown access portal UI')
    javascript = javascript.replace(marker, addition + marker)
    marker = '      power.checked = s.adaptive_power === true;'
    if javascript.count(marker) != 1:
        raise ValueError('Unknown access status UI')
    javascript = javascript.replace(marker, marker + '\n      radio.checked = s.radio_enabled !== false;')
    marker = '      let message = s.offline_mode ?'
    if javascript.count(marker) != 1:
        raise ValueError('Unknown access state message')
    javascript = javascript.replace(marker,
        "      let message = s.radio_enabled === false ? 'Радиодоступ выключен. Портал доступен по кабелю Ethernet.' : s.offline_mode ?")
    for previous in ('Автономный тест: автоматические подключения приостановлены.',
                     'Автономный тест: подключение к роутеру приостановлено.'):
        javascript = javascript.replace(previous,
            'Автономный тест: автоматические Wi-Fi-подключения приостановлены. Ethernet работает.')
    marker = "  power.addEventListener('change', () => action('power', power.checked));"
    addition = '''  radio.addEventListener('change', () => {
    if (!radio.checked && !confirm('Выключить радиодоступ? Wi-Fi и беспроводной хотспот станут недоступны. Останутся локальный доступ и портал по кабелю Ethernet.')) {
      radio.checked = true; return;
    }
    action('radio', radio.checked);
  });
'''
    if javascript.count(marker) != 1:
        raise ValueError('Unknown access controls UI')
    javascript = javascript.replace(marker, addition + marker)
    marker = "const buttons = [...root.querySelectorAll('[data-access]')];"
    if javascript.count(marker) != 1:
        raise ValueError('Unknown pending access controls')
    javascript = javascript.replace(marker, "const buttons = [...root.querySelectorAll('[data-access],#bmi30-radio-enabled')];")
    lines = text.splitlines(keepends=True)
    lines[assignment.lineno - 1:assignment.end_lineno] = ['BMI30_ACCESS_JS = ' + repr(javascript) + '\n']
    text = ''.join(lines)
    # Reject forged/stale Ethernet-off forms before saving anything.
    anchor = 'def apply_channel_permission(channel: str, enabled: bool) -> tuple[bool, str]:\n'
    if text.count(anchor) != 1:
        raise ValueError('Unknown portal channel permission API')
    text = text.replace(anchor, anchor + '    if channel == "ethernet" and not enabled:\n        return False, "Ethernet работает всегда и не может быть отключён."\n', 1)
    anchor = 'def save_channel_permission(channel: str, enabled: bool) -> None:\n'
    if text.count(anchor) != 1:
        raise ValueError('Unknown portal channel permission persistence')
    text = text.replace(anchor, anchor + '    if channel == "ethernet":\n        enabled = True\n', 1)
    old = '    return {key: bool(source.get(key, True)) for key in CHANNEL_KEYS}'
    if text.count(old) != 1:
        raise ValueError('Unknown portal channel status')
    text = text.replace(old, '    return {key: True if key == "ethernet" else bool(source.get(key, True)) for key in CHANNEL_KEYS}', 1)
    start = '<form method="post" action="portal-channel-config" class="channel-permission" title="Allow Ethernet access">'
    begin = text.find(start)
    end = text.find('</form>', begin)
    if begin < 0 or end < 0 or text.count(start) != 1:
        raise ValueError('Unknown Ethernet portal control')
    text = text[:begin] + '<span class="channel-permission" title="Ethernet работает всегда">Всегда включён</span>' + text[end + len('</form>'):]
    compile(text, 'hotspot_info_server.py', 'exec')
    return text.encode()


def main():
    parser = argparse.ArgumentParser()
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument('--require-radio', action='store_true')
    modes.add_argument('--prepare', action='store_true')
    args = parser.parse_args()
    if args.require_radio:
        raise SystemExit(0 if enabled() else 1)
    if os.geteuid() != 0:
        parser.error('Root is required')
    prepare()


if __name__ == '__main__':
    main()
