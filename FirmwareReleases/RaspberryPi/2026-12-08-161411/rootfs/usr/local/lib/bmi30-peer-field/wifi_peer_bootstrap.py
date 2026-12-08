"""Re-establish an enrolled BMI30 IP service group on a single Wi-Fi radio."""
from collections import Counter
import ipaddress
import json
import logging
import re
import time


LOG = logging.getLogger(__name__)
IDENTITY = re.compile(r'BMI30-[A-Z0-9-]{1,50}\Z')
BSSID = re.compile(r'(?:[\da-f]{2}:){5}[\da-f]{2}\Z')
RETRY = 300
TTL = 75
MAX_PATH = 32


def catalog(agent):
    """Only configured APs and credentials previously accepted by the fleet."""
    peers = {}
    with agent.lock:
        for item in agent.config.get('peers', []):
            peers[item.get('id'), item.get('ap_ssid')] = (item.get('psk'), item.get('rs485_id'))
        for key, value in agent.secrets.items():
            peer = value.get('origin')
            if key == 'ap:' + str(peer):
                entry = peer, value.get('ssid')
                peers[entry] = value.get('psk'), peers.get(entry, (None, None))[1]
    return {(peer, ssid): rid for (peer, ssid), (psk, rid) in peers.items()
            if isinstance(peer, str) and IDENTITY.fullmatch(peer) and peer != agent.config['id']
            and isinstance(ssid, str) and 1 <= len(ssid.encode()) <= 32
            and isinstance(psk, str) and 8 <= len(psk) <= 64}


def bound_parent(agent, local, now):
    parent = getattr(agent, 'peer_parent', None)
    if (parent and now < parent['expires'] and local.get('ssid') == parent['ssid']
            and local.get('bssid', '').lower() == parent['bssid']):
        return parent
    return None


def advertise_path(agent, local):
    now = time.monotonic()
    parent = bound_parent(agent, local, now)
    if parent:
        local['service_path'] = [local['id'], *parent['path']]
        local['service_ttl'] = min(TTL, parent['expires'] - now)
    elif local.get('bssid') and any(ssid == local.get('ssid') for _, ssid in catalog(agent)):
        # A station on a peer AP with stale upstream information cannot advertise itself as a root.
        local.update(service_path=[], service_ttl=0)
    else:
        local.update(service_path=[local['id']], service_ttl=TTL)
    if not parent:
        agent.peer_parent = None


def ip_contact(agent, peer, address=None, node=None, ages=None, transit=0):
    # Received discovery beacons and Bluetooth records do not prove an IP link.
    # Tentative associations may still roll back, so they cannot refresh this timer.
    if not agent.switching and any(ident == peer for ident, _ in catalog(agent)):
        agent.peer_ip_seen = time.monotonic()
        mark_wan_report(agent, peer, node, ages, transit)
        local = getattr(agent, 'local', None) or {}
        if (node and local.get('bssid') and local.get('bssid') == node.get('ap', {}).get('bssid')
                and (peer, local.get('ssid')) in catalog(agent)):
            try:
                choice = dict(ssid=local['ssid'], bssid=local['bssid'], parent=peer)
                station = dict(local, iface=agent.network.sta, uplink='wifi')
                if station_gateway(agent.network) != address or not agent.network.station_matches(station):
                    return
                age = ages[peer] + transit
                signed_ap(local, choice, address, node, age)
                if node.get('internet', {}).get('ok'):
                    import policy
                    if not policy.valid_path(node, local['id']):
                        raise ValueError('Unusable upstream WAN topology')
                    node = dict(node, service_path=node['path'], service_ttl=TTL)
                lease = parent_lease(node, age, choice, address, local['id'])
                if not node.get('internet', {}).get('ok') and not smaller_root(lease['path'], local['id']):
                    raise ValueError('Offline root disappeared')
                agent.peer_parent = lease
            except (OSError, RuntimeError, ValueError, TypeError, KeyError):
                # Authentication still established an IP contact. A broken or expired
                # upstream chain cannot renew the authority advertised to children.
                agent.peer_parent = None
                agent.peer_ip_seen = float('-inf')


def gossip_targets(agent, targets):
    """Reserve one slot for the upstream gateway; rotate all remaining endpoints."""
    items = list(targets)
    if len(items) <= 4:
        return items
    gateway = (agent.local or {}).get('gateway')
    parent = bound_parent(agent, agent.local or {}, time.monotonic())
    if parent:
        gateway = parent['gateway']
    first = next((item for item in items if item[1] == gateway and (not parent or item[0] == parent['peer'])),
                 next((item for item in items if item[1] == gateway), None))
    ring = sorted((item for item in items if item != first), key=lambda item:(item[0] or '', item[1]))
    start = getattr(agent, 'peer_gossip_offset', 0) % len(ring)
    count = 3 if first else 4
    agent.peer_gossip_offset = start + count
    return ([first] if first else []) + (ring[start:] + ring[:start])[:count]


def ready(agent, local, now):
    import access_policy
    from transport_policy import allows
    return (not local['internet'].get('ok') and agent.offline >= 2
            and agent.config.get('automatic') and not agent.config.get('observe')
            and allows(agent, 'wifi') and agent.network.permissions().get('wifi', True) is True
            and not agent.switching and now >= agent.hold_until and now - agent.session_start > 90
            and (now >= getattr(agent, 'peer_ip_seen', float('-inf')) + TTL or bound_parent(agent, local, now))
            and local.get('ap', {}).get('ssid') and local['ap'].get('available', True)
            and not local.get('clients') and not access_policy.offline_mode()
            and not access_policy.maintenance() and not agent.network.remote_desktop_active())


def scan_window(agent, local, now, station):
    """Let the installed AP owner lend an idle station for one bounded scan."""
    if (local.get('bssid') or not ready(agent, local, now) or not catalog(agent)
            or now < getattr(agent, 'peer_scan_retry', 0)):
        return False
    if station is not None:
        with station.locked() as state:
            if (state.get('manual') or state.get('channel_txn') or station.associated()
                    or station.acquisition_pending(state)
                    or station.command('iw', 'dev', agent.network.ap, 'station', 'dump')):
                return False
            if min(state.get('peer_window_until', 0), state.get('lease', 0)) <= now:
                if station.acquire(state, 90, now) != 'acquiring':
                    return False
                state['peer_window_until'] = state['lease']
    else:
        import sta_policy
        owner = sta_policy.Backend()
        if not owner.eligible():
            return False
        with owner.owner():
            if (not owner.retry_seconds() or owner.manual_until() > now or owner.associated() or owner.clients() or owner.busy()
                    or owner.offline() or not owner.wifi_allowed() or not owner.ap_active()
                    or (owner.managed() and owner.up())):
                return False
            # The AlwaysHotspot access worker honours this shared acquisition lease.
            agent.peer_scan_until = now + 40
            owner.grant_manual(agent.peer_scan_until)
            owner.wake()
    agent.peer_scan_retry = now + RETRY
    return True


def ranked(agent, local, rows, now):
    entries = catalog(agent)
    nodes = agent.records.nodes() if hasattr(agent, 'records') else []
    current = bound_parent(agent, local, now)
    in_group = {n['id'] for n in nodes if isinstance(n.get('service_path'), list)
                and n['service_path'][-1:] == current['path'][-1:]} if current else set()
    bindings_by_peer = {}
    for (peer, _), rid in entries.items():
        if type(rid) is int and 0 <= rid <= 31:
            bindings_by_peer.setdefault(peer, set()).add(rid)
    for node in nodes:
        rid, age = node.get('rs485_id'), node.get('age_s')
        if type(rid) is int and 0 <= rid <= 31 and type(age) in (float, int) and 0 <= age < TTL:
            bindings_by_peer.setdefault(node['id'], set()).add(rid)
    bindings = Counter(rid for ids in bindings_by_peer.values() for rid in ids)
    last = getattr(agent, 'peer_attempts', {})
    options = []
    for row in rows:
        bssid = row.get('bssid', '').lower()
        if (not BSSID.fullmatch(bssid) or bssid in (local.get('bssid'), local['ap'].get('bssid'))
                or not row.get('freq') or not row.get('channel')):
            continue
        for (peer, ssid), rid in entries.items():
            if peer in in_group or ssid != row.get('ssid') or now < last.get((peer, bssid), float('-inf')) + RETRY:
                continue
            # Larger immutable hardware ID initiates an offline edge to a smaller one.
            # Reverse edges need either a verified WAN or a path to a smaller offline root.
            reverse = peer > local['id']
            if reverse and loss_age(agent, now) < LISTEN_SECONDS and not fresh_gateway(agent, peer, now):
                continue
            ids = bindings_by_peer.get(peer, set())
            rid = next(iter(ids)) if len(ids) == 1 else None
            options.append((peer, row, rid, reverse))
    hints = ()
    if options and getattr(agent, 'peer_bootstrap_failed', False):
        from rs485_hint import preferred_peer_ids
        hints = preferred_peer_ids()
    # An ambiguous bus address cannot select a hardware peer.
    def priority(item):
        peer, row, rid, reverse = item
        hint = hints.index(rid) if rid in hints and bindings[rid] == 1 else len(hints)
        return hint, reverse, peer, -row.get('signal', 0), row['bssid']
    return sorted(options, key=priority)


def station_gateway(adapter):
    import network
    routes = json.loads(network.run('ip', '-j', '-4', 'route', 'show', 'default', 'dev', adapter.sta))
    gateways = {row['gateway'] for row in routes if row.get('gateway') and row.get('dev') == adapter.sta}
    if len(gateways) != 1:
        raise RuntimeError('No unambiguous station gateway')
    gateway = str(ipaddress.IPv4Address(gateways.pop()))
    route = json.loads(network.run('ip', '-j', '-4', 'route', 'get', gateway))
    if len(route) != 1 or route[0].get('dev') != adapter.sta or route[0].get('gateway'):
        raise RuntimeError('Peer gateway is not directly reachable through the station')
    return gateway


def saved_ap_channel(adapter, old):
    import network
    names = ('802-11-wireless.band', '802-11-wireless.channel')
    fields = network.nm_fields('connection', old['ap_uuid'], names)
    band, channel = fields.get(names[0]), fields.get(names[1])
    frequency = adapter.current_ap_frequency()
    if band not in ('', '--', 'a', 'bg') or not isinstance(channel, str) or not channel.isdecimal() or not frequency:
        raise RuntimeError('Original hotspot channel settings unavailable')
    return '' if band == '--' else band, channel, frequency


def restore_ap_channel(old, saved):
    import network
    network.run('nmcli','con','modify','--temporary','uuid',old['ap_uuid'],
                'wifi.band',saved[0],'wifi.channel',saved[1])


def check_link(adapter, choice, ident, old):
    expected = dict(station_uuid=ident, iface=adapter.sta, uplink='wifi',
                    ssid=choice['ssid'], bssid=choice['bssid'].lower())
    if (time.monotonic() >= choice.get('service_expires', float('inf'))
            or not adapter.station_matches(expected) or adapter.active(adapter.ap) != old['ap_uuid']
            or adapter.current_ap_frequency() != choice['freq']):
        raise RuntimeError('Station or hotspot changed during peer authentication')


def signed_ap(local, choice, gateway, node, age):
    from uplink_radio import separate_subnets
    ap = node.get('ap', {})
    if (node.get('id') != choice['parent'] or type(age) not in (int, float)
            or not 0 <= age < TTL or ap.get('ssid') != choice['ssid']
            or ap.get('bssid', '').lower() != choice['bssid'].lower() or not ap.get('available', True)
            or not separate_subnets(local['ap'], ap) or str(ipaddress.IPv4Interface(ap['address']).ip) != gateway
            or node.get('bssid', '').lower() == local['ap'].get('bssid', '').lower()):
        raise RuntimeError('Signed peer identity, topology or hotspot does not match the selected station')


def parent_lease(node, age, choice, gateway, own):
    peer = choice['parent']
    path = node.get('service_path')
    ttl = node.get('service_ttl')
    if path is None and not node.get('bssid'):
        # A legacy Raspberry with a standalone hotspot can be a single-hop root.
        path, ttl = [peer], TTL
    if (not isinstance(path, list) or not 1 <= len(path) < MAX_PATH or path[0] != peer
            or any(not isinstance(ident,str) or not IDENTITY.fullmatch(ident) for ident in path)
            or len(path) != len(set(path)) or own in path or type(ttl) not in (float,int)
            or not age < ttl <= TTL):
        raise RuntimeError('Peer service path is missing, expired, cyclic or too long')
    return dict(peer=peer, ssid=choice['ssid'], bssid=choice['bssid'].lower(), gateway=gateway,
                path=list(path), expires=time.monotonic() + ttl - age)


def smaller_root(path, local_root):
    return path[-1] < local_root and path[-1] == min(path)


def verify_parent(agent, local, choice, gateway):
    import policy
    peer = choice['parent']
    started = time.monotonic()
    # A legacy parent reserves only a working WAN path. A freshly authenticated
    # offline path has its own independent proof and never becomes a WAN route.
    reply = agent.contact(gateway, peer, reserve=True)
    if not reply or reply.get('id') != peer:
        raise RuntimeError('Unexpected peer gateway')
    node = agent.protocol.verify(reply['self'])
    age = reply.get('record_ages', {}).get(peer)
    if type(age) in (float, int):
        age += time.monotonic() - started
    signed_ap(local, choice, gateway, node, age)
    wan = bool(node.get('internet', {}).get('ok'))
    if wan and not (reply.get('reserved') and policy.valid_path(node, local['id'])):
        raise RuntimeError('Peer Internet route is unusable or unreserved')
    # Keep legacy WAN interoperability. Here the verified WAN vector also
    # supplies a bounded topology when the old Raspberry has no service vector.
    if wan:
        node = dict(node, service_path=node['path'], service_ttl=TTL)
    lease = parent_lease(node, age, choice, gateway, local['id'])
    current = bound_parent(agent, local, time.monotonic())
    our_root = current['path'][-1] if current else local['id']
    if not wan and not smaller_root(lease['path'], our_root):
        raise RuntimeError('Offline association must reach a smaller root')
    return lease, wan


def attempt(agent, local, rows, resolve):
    now = time.monotonic()
    if not ready(agent, local, now) or agent.decision.pending:
        return
    options = ranked(agent, local, rows, now)
    if not options:
        agent.peer_bootstrap_failed = True
        return
    peer, row, _, _ = options[0]
    choice = dict(row, kind='service', parent=peer,
                  scan_lease=getattr(agent, 'peer_scan_until', 0))
    previous = getattr(agent, 'peer_attempts', {})
    agent.peer_attempts = {key: at for key, at in previous.items() if now - at < RETRY}
    agent.peer_attempts[peer, row['bssid'].lower()] = now
    ok = False
    failure = ''
    with agent.lock:
        if agent.switching or now < agent.hold_until:
            return
        agent.switching = True
    try:
        secret = resolve(agent, choice)
        lease = None
        def verify(gateway):
            nonlocal lease
            lease, wan = verify_parent(agent, local, choice, gateway)
            choice['service_expires'] = lease['expires']
            return wan
        agent.network.activate(choice, secret, verify, require_internet=False)
        agent.peer_parent = lease
        ok = True
    except Exception as exc:
        failure = failure_stage(exc)
        schedule_peer_retry(agent, local, choice, failure)
        LOG.info('Service association to %s deferred (%s)', peer, type(exc).__name__)
    finally:
        with agent.lock:
            agent.switching = False
            agent.peer_bootstrap_failed = not ok
            agent.history = (agent.history + [dict(at=time.time(), kind='service', parent=peer,
                                                   bssid=row['bssid'], ok=ok, stage=failure)])[-30:]


def check_always_window(choice):
    import sta_policy
    owner = sta_policy.Backend()
    with owner.owner():
        now = time.monotonic()
        if (choice.get('scan_lease', 0) <= now or owner.manual_until() != choice['scan_lease']
                or not owner.eligible() or owner.associated() or owner.busy() or owner.clients()
                or not owner.wifi_allowed() or owner.offline() or not owner.ap_active()):
            raise RuntimeError('Hotspot acquisition is owned by another request')


def standalone_connect(adapter, old, choice, secret, verify):
    """Use the field firmware's persistent AP-channel checkpoint and lease."""
    import access_policy
    import network
    import station_window as station
    now = time.monotonic()
    with station.locked() as state:
        if (min(state.get('peer_window_until', 0), state.get('lease', 0)) <= now or state.get('manual') or state.get('channel_txn')
                or station.associated() or station.acquisition_pending(state) or access_policy.maintenance()
                or access_policy.offline_mode() or station.command('iw', 'dev', adapter.ap, 'station', 'dump')):
            raise RuntimeError('Standalone hotspot is busy')
    txn = station.begin_connect(choice['ssid'], choice['bssid'], protected_primary=True)
    if not txn.get('ticket'):
        raise RuntimeError('Standalone hotspot checkpoint unavailable')
    ok = False
    try:
        ident = (adapter.profile(choice, secret, protected_ap_uuid=old['ap_uuid'])
                 if hasattr(network, 'connection_uuid') else adapter.profile(choice, secret))
        network.run('nmcli', '--wait', '35', 'con', 'up', 'uuid', ident, 'ifname', adapter.sta, timeout=40)
        check_link(adapter, choice, ident, old)
        wan = verify(station_gateway(adapter))
        health = network.probe(adapter.sta) if wan else {'ok': False}
        if wan and not health.get('ok'):
            raise RuntimeError('Peer Internet probe failed')
        check_link(adapter, choice, ident, old)
        ok = True
    finally:
        outcome = station.finish_connect(txn['ticket'], ok)
    if not outcome.get('ok'):
        raise RuntimeError('Standalone hotspot failed the final link check')
    return health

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
