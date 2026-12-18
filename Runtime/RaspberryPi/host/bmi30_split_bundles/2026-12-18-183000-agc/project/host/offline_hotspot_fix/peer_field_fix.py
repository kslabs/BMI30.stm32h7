"""Correct the two-way association race observed on the pinned 181500 field adapters."""
import hashlib
import re


PARENTS = {
    ('718459877cae72aabff84b948bbfe732dffd73f54f3a1d5cda9aded9a26c115f',
     '62406b9c4bf153d91e05458d4c8f22130344dd19a1c0c62885c8a9d3a1fb2107'),
    ('ff58e5b303e9415a011f2c5af903d22516e46ec3e7327893b7eb2b36effc4e3f',
     '3ea123b46be709d4a9bd9c546647bafe611d0a11f821f6527da8e3380f4e727f'),
    ('8755a22efdf7ab479188e1b6b1afb347f0ee065a92ed466d3fd6eea8d2df5e9e',
     'f2bd77fbb88b3cd27c4327c716b08da2340e89530cd1d3b872601e2e7e75531a'),
}
HELPER = 'c39f3e61cca3a2501afa24579ef8f2b9143baa9f5aa03b0a652a70933a5c169e'


def once(source, old, updated):
    if source.count(old) != 1:
        raise ValueError('Unexpected 181500 field handoff source')
    return source.replace(old, updated)


FIELD_POLICY = '''
LISTEN_SECONDS = 180


def mark_wan_report(agent, peer, node, ages, transit):
    if not node or not ages or not node.get('internet', {}).get('ok'):
        return
    age = ages.get(peer)
    if type(age) not in (int, float) or not 0 <= age < TTL:
        return
    if not hasattr(agent, 'peer_wan_reports'):
        agent.peer_wan_reports = {}
    now = time.monotonic()
    agent.peer_wan_reports = {key: when for key, when in agent.peer_wan_reports.items() if now - when < TTL}
    agent.peer_wan_reports[peer] = now - age - transit


def fresh_gateway(agent, peer, now):
    stamp = getattr(agent, 'peer_wan_reports', {}).get(peer, float('-inf'))
    loss = getattr(agent, 'peer_lost_since', None)
    return loss is not None and stamp >= loss and now - stamp < TTL


def loss_age(agent, now):
    # A worker can have been running for months when a site router disappears.
    # Working IP sessions inside the offline group must not prolong this hold.
    lost = getattr(agent, 'peer_lost_since', None)
    return now - (lost if lost is not None else now)


def release_listen(agent, station):
    if station is not None and getattr(agent, 'field_retry_held', None) is not False:
        with station.locked() as state:
            until = state.pop('field_listen_until', None)
            saved = state.pop('field_previous_retry', None)
            if until is not None and state.get('next_retry') == until:
                if saved is None:
                    state.pop('next_retry', None)
                else:
                    state['next_retry'] = saved
    agent.field_retry_held = False


def recovery_tick(agent, local, permissions, now, station):
    from transport_policy import allows
    import access_policy
    if local['internet'].get('ok'):
        agent.peer_lost_since = None
        release_listen(agent, station)
        return False
    if getattr(agent, 'peer_lost_since', None) is None:
        agent.peer_lost_since = now
        # A previous outage's radio cooldown must not consume this one.
        agent.peer_scan_retry = 0
        agent.peer_attempts = {}
        agent.peer_early_retries = set()
        agent.peer_narrow_scan = None
        agent.peer_full_retry = 0
    if (loss_age(agent, now) >= LISTEN_SECONDS or agent.config.get('observe')
            or not agent.config.get('automatic') or permissions.get('wifi', True) is not True
            or not allows(agent, 'wifi') or access_policy.offline_mode() or access_policy.maintenance()
            or not local.get('ap', {}).get('ssid') or not local['ap'].get('available', True)):
        release_listen(agent, station)
        return False
    enrolled = catalog(agent)
    if not enrolled:
        release_listen(agent, station)
        return False
    peers = {ident for ident, _ in enrolled}
    recent = getattr(agent, 'peer_radio_neighbors', {})
    # A partner may be authorized exclusively through ap:<id> in the shared catalog.
    # Prefer the visible/authenticated neighborhood over absent installation inventory.
    with agent.lock:
        for node in agent.records.nodes():
            peer, age = node.get('id'), node.get('age_s')
            if peer in peers and type(age) in (float,int) and 0 <= age < TTL:
                recent[peer] = now - age
    recent = {peer: seen for peer, seen in recent.items() if peer in peers and now - seen < LISTEN_SECONDS + TTL}
    agent.peer_radio_neighbors = recent
    relevant = set(recent) or peers
    listener = local['id'] < min(relevant) and not any(fresh_gateway(agent, p, now) for p in relevant)
    if listener and station is not None and not local.get('bssid'):
        # Coordinate with the independent access service using its existing station lock.
        # It may keep a manual lease, a channel transaction or an in-progress router
        # association. Only its idle automatic scanning is held on the AP channel.
        with station.locked() as state:
            if not (state.get('manual') or state.get('channel_txn') or station.associated()
                    or station.acquisition_pending(state)):
                until = agent.peer_lost_since + LISTEN_SECONDS
                if state.get('next_retry', 0) < until:
                    state['field_previous_retry'] = state.get('next_retry')
                    state['field_listen_until'] = state['next_retry'] = until
                    agent.field_retry_held = True
                state.pop('lease', None)
                state.pop('peer_window_until', None)
                station.quiet(state)
    if not listener:
        release_listen(agent, station)
    return listener


def field_choices(agent, local, choices, now, listener):
    if local['internet'].get('ok') or loss_age(agent, now) >= LISTEN_SECONDS:
        return choices
    # A valid, recent signed WAN advertisement can predate simultaneous router loss.
    # In that case the primary station authenticates the AP through ordinary bootstrap.
    return [c for c in choices if (fresh_gateway(agent, c.get('parent'), now) if c.get('kind') == 'relay'
                                   else not (listener and not local.get('bssid')))]


def field_neighbors(agent, rows, now):
    entries = catalog(agent)
    ssids = {r.get('ssid') for r in rows}
    recent = getattr(agent, 'peer_radio_neighbors', {})
    for peer, ssid in entries:
        if ssid in ssids:
            recent[peer] = now
    agent.peer_radio_neighbors = recent


def field_visible(agent, local, rescan, station):
    import access_policy
    import network
    adapter = agent.network
    cached = adapter.visible(rescan=False)
    if not rescan:
        return cached
    if not local.get('ap', {}).get('ssid'):
        return adapter.visible(rescan=True)
    if (local['internet'].get('ok') and local.get('bssid') or local.get('clients')
            or access_policy.maintenance() or access_policy.offline_mode()
            or adapter.remote_desktop_active()
            or network.run('iw','dev',adapter.ap,'station','dump').strip()):
        return cached
    if network.run('nmcli','-g','GENERAL.NM-MANAGED','device','show',adapter.sta).strip() != 'yes':
        return cached
    if station is not None:
        with station.locked() as state:
            if state.get('manual') or state.get('channel_txn') or station.acquisition_pending(state):
                return cached
    radio = network.nm_fields('connection', local['ap_uuid'], ['802-11-wireless.band','802-11-wireless.channel'])
    band, ch = radio.get('802-11-wireless.band'), radio.get('802-11-wireless.channel','')
    ch = int(ch) if isinstance(ch,str) and ch.isdecimal() else 0
    if band == 'a' and 1 <= ch <= 180:
        freq = 5000 + 5*ch
    elif band == 'bg' and 1 <= ch <= 14:
        freq = 2484 if ch == 14 else 2407 + 5*ch
    else:
        freq = adapter.current_ap_frequency()
    enrolled = {ssid for _, ssid in catalog(agent)}
    def has_local_peer(rows):
        matching = [r for r in rows if r.get('freq') == freq and r.get('ssid') in enrolled]
        if not matching or station is None:
            return bool(matching)
        bss = station.bss_rows()
        observed = time.clock_gettime(time.CLOCK_BOOTTIME)
        return any(station.select_bss(bss, r['ssid'], r['bssid'], freq, observed) for r in matching)
    if has_local_peer(cached):
        return cached
    now = time.monotonic()
    first = getattr(agent, 'peer_narrow_scan', None)
    if freq and (first is None or now - first > RETRY):
        agent.peer_narrow_scan = now
        # Ask the supplicant for an observation on the existing AP channel.
        # TYPE=ONLY prevents this observation from selecting a different network.
        try:
            reply = network.run('wpa_cli','-i',adapter.sta,'scan','TYPE=ONLY','freq='+str(freq),check=False)
        except OSError:
            reply = ''
        if reply.strip() == 'OK':
            for _ in range(4):
                time.sleep(.25)
                cached = adapter.visible(rescan=False)
                if has_local_peer(cached):
                    return cached
        agent.peer_scan_retry = min(getattr(agent, 'peer_scan_retry', now), now + 30)
        return cached
    if first is not None and now - first < 25:
        return cached
    # A missing/different-channel peer still gets one bounded full search, with
    # the client state re-read immediately before leaving the channel.
    if (now >= getattr(agent, 'peer_full_retry', 0)
            and not network.run('iw','dev',adapter.ap,'station','dump').strip()):
        agent.peer_full_retry = now + RETRY
        return adapter.visible(rescan=True)
    return cached


def failure_stage(exc):
    # Public status must not include subprocess stderr, SSIDs, paths or credentials.
    message = str(exc)
    if message.startswith('nmcli failed'):
        return 'nm-activation'
    if 'gateway' in message.lower():
        return 'gateway'
    if 'Internet' in message or 'WAN' in message:
        return 'internet'
    if 'Signed' in message or 'peer identity' in message or 'Wrong' in message:
        return 'authentication'
    if 'path' in message or 'root' in message:
        return 'topology'
    if 'hotspot' in message.lower() or 'checkpoint' in message:
        return 'radio'
    return 'verification'


def schedule_peer_retry(agent, local, choice, stage):
    # Once per candidate and outage, a failed primary can try again after the
    # listener has finished an already-running router association. Any further
    # failure uses the original five-minute cooldown.
    now = time.monotonic()
    key = choice['parent'], choice['bssid'].lower()
    used = getattr(agent, 'peer_early_retries', set())
    if (choice['parent'] < local['id'] and key not in used and loss_age(agent, now) < LISTEN_SECONDS - 55
            and stage in ('nm-activation', 'gateway', 'radio', 'verification')):
        retry = now + 35
        used.add(key)
        agent.peer_early_retries = used
        agent.peer_attempts[key] = retry - RETRY
        agent.peer_scan_retry = min(getattr(agent, 'peer_scan_retry', retry), retry)
'''


def patch_helper(source):
    if hashlib.sha256(source).hexdigest() != HELPER:
        raise ValueError('Unknown 181500 Wi-Fi bootstrap helper')
    text = source.decode() + FIELD_POLICY
    old = "        agent.peer_ip_seen = time.monotonic()"
    text = once(text, old, old + "\n        mark_wan_report(agent, peer, node, ages, transit)")
    text = once(text, 'if reverse and now - agent.session_start < 180:',
                'if reverse and loss_age(agent, now) < LISTEN_SECONDS and not fresh_gateway(agent, peer, now):')
    win = "state.get('peer_window_until', 0) <= now"
    if text.count(win) != 2:
        raise ValueError('Missing field station acquisition lease checks')
    text = text.replace(win, "min(state.get('peer_window_until', 0), state.get('lease', 0)) <= now")
    start = text.index('def attempt(')
    end = text.index('def check_always_window', start)
    body = text[start:end]
    body = once(body, '    ok = False\n', "    ok = False\n    failure = ''\n")
    body = once(body, '    except Exception as exc:\n', '    except Exception as exc:\n        failure = failure_stage(exc)\n'
                '        schedule_peer_retry(agent, local, choice, failure)\n')
    body = once(body, "bssid=row['bssid'], ok=ok)", "bssid=row['bssid'], ok=ok, stage=failure)")
    text = text[:start] + body + text[end:]
    compile(text, 'wifi_peer_bootstrap.py', 'exec')
    return text.encode()


def patch(service, network):
    if tuple(hashlib.sha256(data).hexdigest() for data in (service, network)) not in PARENTS:
        raise ValueError('Unknown 181500 installed network worker')
    s = service.decode()
    old = '        peer_bssids = uplink_radio.peer_window(self, local, permissions, now)'
    station = 'station_window' if old in s else 'None'
    line, = re.findall(r'(?m)^        rescan = now - self\.last_scan[^\n]+',s)
    setup = f'        listener = peer_bootstrap.recovery_tick(self, local, permissions, now, {station})\n'
    s = once(s, line, setup + line + ' and not listener')
    if old in s:
        s = once(s, old, old.replace('= uplink_radio.', '= set() if listener else uplink_radio.'))
    expr, = re.findall(r"self\.network\.visible\(rescan=rescan and permissions\.get\(['\"]wifi['\"], True\)\)", s)
    s = once(s, expr, f"peer_bootstrap.field_visible(self, local, rescan and permissions.get('wifi', True), {station})")
    s = once(s, 'bootstrap_visible = self.network.visible(rescan=True)',
             f'bootstrap_visible = peer_bootstrap.field_visible(self, local, True, {station})')
    line = "        bootstrap_visible = local['visible']"
    s = once(s, line, line + '\n        if rescan:\n            peer_bootstrap.field_neighbors(self, bootstrap_visible, now)')
    s = once(s, '        if peer_bootstrap.scan_window(', '        if not listener and peer_bootstrap.scan_window(')
    line = '            choice = self.decision.choose(local, uplink_radio.alternatives(local, choices), now)'
    s = once(s, line, '            choices = peer_bootstrap.field_choices(self, local, choices, now, listener)\n' + line)
    s = once(s, '        elif can_switch and self.offline >= 3:', '        elif not listener and can_switch and self.offline >= 3:')
    s = s.replace(' and self.legacy_recovery.active.maybe_visit(local):',
                  ' and not listener and self.legacy_recovery.active.maybe_visit(local):')
    s = s.replace('        if self.legacy_recovery.active.maybe_visit(local):',
                  '        if not listener and self.legacy_recovery.active.maybe_visit(local):')
    n = network.decode()
    start = n.index('    def profile(')
    end = n.index('    def ',start+9)
    body = n[start:end]
    anchor = '        text = "\\n".join('
    body = once(body, anchor, """        if choice.get('kind') == 'service':
            data['wifi']['channel'] = str(choice['channel'])
""" + anchor)
    n = n[:start] + body + n[end:]
    compile(s, 'service.py', 'exec')
    compile(n, 'network.py', 'exec')
    return s.encode(), n.encode()
