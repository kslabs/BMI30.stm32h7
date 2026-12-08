"""Transfer radio ownership to the installed BMI30 hotspot bootstrap on known images."""
import hashlib


IDENTITY_OCT = '796e309cda3493c1107b8c5708f89bbc5515d5355715ee775f49d1ba5f6eee07'
IDENTITY_NOV = '6a5564639e38211a0b18ac31e56c60cc0b39779fcdcc6c9d686cc585a165df97'
IDENTITY_FIXED = '2d99ece12ca6f83f63d2dac5275eadadd18fec26fb620d18ac9683c13c36b20c'


def fixed_identity(source):
    """Render the boot and first-boot identity script, preserving non-radio publishers."""
    fingerprint = hashlib.sha256(source).hexdigest()
    if fingerprint == IDENTITY_FIXED:
        return source
    if fingerprint not in (IDENTITY_OCT, IDENTITY_NOV):
        raise ValueError('Unrecognized network identity script')

    text = source.decode('utf-8')
    start = text.index('update_nm_hotspots() {\n')
    end = text.index('update_avahi_identity() {\n', start)
    text = text[:start] + text[end:]
    start = text.index('    local ssid=', text.index('restart_related_services() {\n'))
    end = text.index('    systemctl daemon-reload', start)
    text = text[:start] + text[end:]
    start = text.index('    if systemctl list-unit-files NetworkManager.service')
    end = text.index('    if systemctl list-unit-files avahi-daemon.service', start)
    text = text[:start] + text[end:]
    start = text.index('\n    if command -v nmcli', text.index('restart_related_services() {'))
    end = text.index('\n}\n\ncleanup_first_boot_service()', start)
    text = text[:start] + text[end:]
    # bmi30-hotspot.sh already derives the cloned default from the SoC serial
    # and preserves an explicitly configured name and the current AP password.
    text = text.replace('    update_hostapd_ssid "$common_name"\n'
                        '    update_nm_hotspots "$common_name"\n',
                        '    # bmi30-hotspot.service owns AP settings and activation.\n')
    text = text.replace('    sync_installed_hotspot_script\n'
                        '    restart_related_services "$common_name"\n',
                        '    restart_related_services\n')
    return text.encode('utf-8')


def once(text, before, after):
    if text.count(before) != 1:
        raise ValueError(f'Unrecognized source anchor {before[:60]!r}')
    return text.replace(before, after)


def fixed_hotspot(source, october):
    text = source.decode()
    if october:
        # A nearby BMI30 is also a legitimate infrastructure/relay profile.
        # Select the owned AP by mode or interface, never by SSID alone.
        text = once(text, 'if [[ "$connection_name" == "$CON" ]]; then',
                    'if [[ "$connection_name" == "$CON" && ( "$current_if" == "$WLAN_AP" || "$current_mode" == "ap" ) ]]; then')
        text = once(text, ' || "$lowered_name" == hotspot-bmi30.* || "$current_ssid" == BMI30.* || "$current_ssid" == BMI30-*', '')
        text = once(text, 'if nmcli con up "$CON"', 'if nmcli con up uuid "$1"')
        text = once(text, '    nmcli con up "$CON" >/dev/null', '    nmcli con up uuid "$1" >/dev/null')
        text = once(text, '    nmcli con add type wifi ifname "$WLAN_AP" con-name "$CON" ssid "$SSID"\n'
                          '    preserve_existing_password "$CON"\n'
                          '    apply_connection_settings "$CON"',
                    '    target_uuid="$(cat /proc/sys/kernel/random/uuid)"\n'
                    '    nmcli con add type wifi ifname "$WLAN_AP" con-name "$CON" ssid "$SSID" connection.uuid "$target_uuid"\n'
                    '    preserve_existing_password "$target_uuid"\n'
                    '    apply_connection_settings "$target_uuid"')
    text = once(text, 'nmcli dev set "$WLAN_AP" managed yes\n',
                'nmcli dev set "$WLAN_AP" managed yes\n'
                'python3 -B /opt/bmi30-network/station_window.py --bootstrap || echo "Station quieting deferred" >&2\n')
    start = text.index('detect_ap_band_and_channel() {')
    stop = text.index('\napply_connection_settings() {', start)
    text = text[:start] + '''detect_ap_band_and_channel() {
    local selection
    selection="$(python3 -B /opt/bmi30-network/station_window.py --radio)" || return 1
    read -r AP_BAND AP_CHAN STA_WAS_CONNECTED <<< "$selection"
}
''' + text[stop:]
    if october:
        retry = '    if [[ "$AP_BAND" == "bg" && "$AP_CHAN" == "6" ]]; then'
        text = once(text, retry, '    if [[ "$STA_WAS_CONNECTED" == "1" ]]; then return 1; fi\n' + retry)
    return text.encode()


def fixed_access(source):
    text = once(source.decode(), 'import access_policy\n', 'import access_policy\nimport station_window\n')
    # Access is the settings owner and already polls AP state every ten seconds.
    before = '        power_status = self.power.sample('
    radio_start = text.index("        freq = re.search(", text.index('    def repair_ap('))
    radio_stop = text.index('\n', text.index("        band = ", radio_start))
    text = text[:radio_start] + "        band, channel, _ = station_window.radio(link)\n" + text[radio_stop:]
    text = once(text, before,
                "        station_state = 'idle'\n"
                "        if allowed and ap_ok and not self.pending and not (RUNTIME/'busy').exists():\n"
                "            try:\n"
                "                auto = config.get('channel_permissions', {}).get('wifi', True) and not prefs.get('offline_mode', False)\n"
                "                station_state = station_window.update('tick', clients=len(stations), automatic=auto)\n"
                "            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:\n"
                "                station_state = type(exc).__name__\n" + before)
    text = once(text, "        atomic(RUNTIME/'status.json', self.status, 0o644)",
                "        self.status['station_state'] = station_state\n"
                "        atomic(RUNTIME/'status.json', self.status, 0o644)")
    for spaces in (8, 12):
        prefix = '\n' + ' ' * spaces
        line = prefix + "run('python3', '/opt/bmi30-network/communication_recovery.py', '--prepare')"
        text = once(text, line, prefix + "station_window.update('manual')" + line)
    before = "                elif self.path == '/prepare-connect':\n"
    text = once(text, "                        result = supervisor.prepare_connect(data.get('ssid'))",
                "                        result = supervisor.prepare_connect(data.get('ssid'))\n"
                "                        result['channel_handoff'] = bool(station_window.primary_layout())")
    text = once(text, before,
                "                elif self.path == '/begin-connect':\n"
                "                    with supervisor.lock:\n"
                "                        if supervisor.pending is not None or (RUNTIME/'busy').exists() or access_policy.offline_mode():\n"
                "                            raise ValueError('Station connection unavailable')\n"
                "                        result = station_window.begin_connect(data.get('ssid'), data.get('bssid', ''))\n"
                "                elif self.path == '/finish-connect':\n"
                "                    with supervisor.lock:\n"
                "                        result = station_window.finish_connect(data.get('ticket'), data.get('ok'))\n"
                "                elif self.path == '/prepare-scan':\n"
                "                    with supervisor.lock:\n"
                "                        if supervisor.pending is not None or (RUNTIME/'busy').exists():\n"
                "                            raise ValueError('Access action in progress')\n"
                "                        if access_policy.offline_mode():\n"
                "                            raise ValueError('Offline mode is enabled')\n"
                "                        result = {'ok': True, 'station_state': station_window.update('scan')}\n" + before)
    return text.encode()


def protected_access(source):
    text = once(source.decode(), 'import access_policy\n', 'import access_policy\nimport station_window\n')
    text = once(text, "        if allowed and now >= self.next_repair and not self.pending",
                "        channel_pending = station_window.channel_pending()\n"
                "        if allowed and not channel_pending and now >= self.next_repair and not self.pending")
    text = once(text, "self.sta_guard.tick(busy=(RUNTIME/'busy').exists(),pending=self.pending is not None)",
                "self.sta_guard.tick(busy=channel_pending or (RUNTIME/'busy').exists(),pending=self.pending is not None)")
    text = once(text, "                        result = supervisor.prepare_connect(data.get('ssid'))",
                "                        result = supervisor.prepare_connect(data.get('ssid'))\n"
                "                        result['channel_handoff'] = supervisor.sta_guard.backend.eligible()")
    before = "                elif self.path == '/prepare-connect':\n"
    text = once(text, before,
                "                elif self.path == '/begin-connect':\n"
                "                    with supervisor.lock:\n"
                "                        if supervisor.pending is not None or (RUNTIME/'busy').exists() or access_policy.offline_mode():\n"
                "                            raise ValueError('Station connection unavailable')\n"
                "                        result = station_window.begin_connect(data.get('ssid'), data.get('bssid', ''),\n"
                "                                                             protected_primary=supervisor.sta_guard.backend.eligible())\n"
                "                elif self.path == '/finish-connect':\n"
                "                    with supervisor.lock:\n"
                "                        result = station_window.finish_connect(data.get('ticket'), data.get('ok'))\n"
                "                elif self.path == '/prepare-scan':\n"
                "                    with supervisor.lock:\n"
                "                        if supervisor.pending is not None or (RUNTIME/'busy').exists() or access_policy.offline_mode():\n"
                "                            raise ValueError('Station scan is unavailable')\n"
                "                        allowed = json.loads(CONFIG.read_text()).get('channel_permissions', {})\n"
                "                        if not allowed.get('wifi', True):\n"
                "                            raise ValueError('Station Wi-Fi is disabled')\n"
                "                        result = supervisor.sta_guard.manual()\n"
                "                        if result.get('enabled') and result.get('state') != 'explicit-acquisition':\n"
                "                            raise ValueError('Station scan is unavailable')\n"
                "                        result = {'ok': True}\n" + before)
    return text.encode()


def fixed_network(source):
    text = once(source.decode(), '    def visible(self, rescan=False):\n',
                "    def visible(self, rescan=False):\n"
                "        if run('nmcli', '-g', 'GENERAL.NM-MANAGED', 'device', 'show', self.sta, check=False).strip() == 'no':\n"
                "            return []\n")
    text = once(text, '        old = self.snapshot()\n',
                '        import station_window\n'
                '        old = self.snapshot()\n'
                '        keep_ap = station_window.standalone(old)\n'
                "        if keep_ap and not station_window.reserve_candidate(choice.get('freq')):\n"
                "            raise RuntimeError('Standalone AP is busy or uses a different channel')\n")
    start = text.index('    def activate(')
    stop = text.index('    def wait_restored(', start)
    function = text[start:stop]
    function = once(function, 'Checkpoint((self.sta, self.ap))',
                    'Checkpoint((self.sta,) if keep_ap else (self.sta, self.ap))')
    down = function.index('            run("nmcli", "--wait", "10", "con", "down"')
    up = function.index('            run("nmcli", "--wait", "35", "con", "up"', down)
    modify = function.index('            run("nmcli", "con", "modify"', up)
    current = function.index('            current = self.snapshot()', modify)
    def only_if_migrating(block):
        return '            if not keep_ap:\n' + ''.join('    ' + line for line in block.splitlines(keepends=True))
    function = (function[:down] + only_if_migrating(function[down:up]) + function[up:modify] +
                only_if_migrating(function[modify:current]) + function[current:])
    function = once(function, '            current = self.snapshot()\n',
                    '            current = self.snapshot()\n'
                    "            if keep_ap and (old['ap_uuid'] != current['ap_uuid'] or "
                    "station_window.channel_frequency() != choice['freq']):\n"
                    "                raise RuntimeError('AP changed during station acquisition')\n")
    text = text[:start] + function + text[stop:]
    return text.encode()


def fixed_service(source):
    text = once(source.decode(), 'import access_policy\n', 'import access_policy\nimport station_window\n')
    before = '        if rescan:\n            self.last_scan = now\n'
    text = once(text, before, before +
                "        if station_window.standalone(local) and local['visible']:\n"
                "            ap_freq = station_window.channel_frequency()\n"
                "            local['visible'] = [row for row in local['visible'] if row.get('freq') == ap_freq]\n")
    legacy = '        if self.legacy_recovery.active.maybe_visit(local):'
    if legacy in text:
        text = once(text, legacy, '        if not station_window.standalone(local) and self.legacy_recovery.active.maybe_visit(local):')
    return text.encode()
