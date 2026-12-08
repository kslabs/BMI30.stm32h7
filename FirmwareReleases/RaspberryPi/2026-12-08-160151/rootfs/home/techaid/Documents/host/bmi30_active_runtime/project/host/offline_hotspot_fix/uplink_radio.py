"""Use the existing single-radio channel transaction for an advertised, enrolled relay."""
import ipaddress
import re
import time


def separate_subnets(local_ap, peer_ap):
    try:
        local = ipaddress.IPv4Interface(local_ap['address'])
        peer = ipaddress.IPv4Interface(peer_ap['address'])
        return not local.network.overlaps(peer.network)
    except (KeyError, ValueError):
        return False


def alternatives(local, choices):
    # A strong router can remain associated and have the best estimated radio
    # cost even after its WAN fails. The decision policy waits for confirmations.
    bssid = local.get('bssid', '').lower()
    if bssid and local.get('uplink') == 'wifi' and not local['internet'].get('ok'):
        return [row for row in choices if row['bssid'].lower() != bssid]
    return choices


def peer_window(agent, local, permissions, now):
    import access_policy
    import policy
    import station_window as station
    if (not station.standalone(local) or local['internet'].get('ok') or local['clients']
            or permissions.get('wifi', True) is not True or not agent.config.get('automatic')
            or agent.config.get('observe') or now < agent.hold_until or now - agent.session_start <= 90
            or access_policy.offline_mode() or access_policy.maintenance()):
        return set()
    with agent.lock:
        known = {(p.get('id'), p.get('ap_ssid')) for p in agent.config.get('peers', [])}
        known.update((key[3:], value.get('ssid')) for key, value in agent.secrets.items() if key.startswith('ap:'))
        peers = {node['ap']['bssid'].lower() for node in agent.records.nodes()
                 if policy.valid_path(node, local['id'])
                 and (node['id'], node.get('ap', {}).get('ssid')) in known
                 and separate_subnets(local['ap'], node['ap'])
                 and re.fullmatch(r'(?:[\da-fA-F]{2}:){5}[\da-fA-F]{2}', node.get('ap', {}).get('bssid', ''))}
    if not peers:
        return set()
    with station.locked() as state:
        if (state.get('channel_txn') or state.get('manual') or station.associated()
                or station.command('iw', 'dev', 'wlan0ap', 'station', 'dump')):
            return set()
        if state.get('peer_window_until', 0) > now and state.get('lease', 0) > now:
            return peers
        if now < state.get('peer_retry', 0) or station.acquisition_pending(state):
            return set()
        # A normal twelve-second scan cannot span the routing policy's three ticks.
        # A fresh advertised uplink permits one longer attempt every five minutes.
        state['peer_retry'] = now + station.AUTO_RETRY
        if station.acquire(state, 90, now) != 'acquiring':
            return set()
        state['peer_window_until'] = state['lease']
        agent.last_scan = 0
    return peers


def connect(adapter, old, choice, secret, verify_peer):
    import access_policy
    import network
    import station_window as station
    if (verify_peer is None or old.get('clients') or access_policy.offline_mode() or access_policy.maintenance()
            or station.command('iw', 'dev', adapter.ap, 'station', 'dump')):
        raise RuntimeError('Automatic peer connection deferred')
    with station.locked() as state:
        if (state.get('peer_window_until', 0) <= time.monotonic() or state.get('manual')
                or state.get('channel_txn') or station.acquisition_pending(state)):
            raise RuntimeError('The peer acquisition window is no longer available')
    txn = station.begin_connect(choice['ssid'], choice['bssid'], protected_primary=True)
    ticket = txn.get('ticket')
    if not ticket:
        raise RuntimeError('Local hotspot could not be protected')
    verified = False
    try:
        ident = (adapter.profile(choice, secret, protected_ap_uuid=old['ap_uuid'])
                 if hasattr(network, 'connection_uuid') else adapter.profile(choice, secret))
        network.run('nmcli', '--wait', '35', 'con', 'up', 'uuid', ident, 'ifname', adapter.sta, timeout=40)
        current = adapter.snapshot()
        if (current.get('station_uuid') != ident or current.get('bssid', '').lower() != choice['bssid'].lower() or current.get('iface') != adapter.sta
                or not current.get('gateway') or current['ap_uuid'] != old['ap_uuid']):
            raise RuntimeError('Selected peer link changed')
        verify_peer(current['gateway'])
        health = network.probe(adapter.sta)
        if not health['ok']:
            raise RuntimeError('Peer has no verified Internet')
        if not adapter.station_matches(current):
            raise RuntimeError('Peer link changed during the Internet check')
        verified = True
    finally:
        outcome = station.finish_connect(ticket, verified)
    if not outcome.get('ok'):
        raise RuntimeError('Hotspot and peer failed the final link check')
    return health


def patch(service, network):
    select = b'            choice = self.decision.choose(local, choices, now)'
    if service.count(select) != 1:
        raise ValueError('Unrecognized route selection')
    service = service.replace(select, b"""            import uplink_radio
            choice = self.decision.choose(local, uplink_radio.alternatives(local, choices), now)""")
    # These two legacy images are the ones managed by the offline station owner.
    # AlwaysHotspot has its own independent STA policy and network actuator.
    if b'keep_ap = station_window.standalone(old)' not in network:
        return service, network
    line = re.compile(rb"(?m)^        local\[(['\"])visible\1\] = self\.network\.visible\(rescan=rescan and permissions\.get\((['\"])wifi\2, True\)\)$")
    match, = line.finditer(service)
    setup = b"""        import uplink_radio
        peer_bssids = uplink_radio.peer_window(self, local, permissions, now)
        if peer_bssids and not self.last_scan:
            rescan = True
"""
    service = service[:match.start()] + setup + service[match.start():]
    original = b"if row.get('freq') == ap_freq]"
    if service.count(original) != 1:
        raise ValueError('Unrecognized standalone radio filter')
    service = service.replace(original, b"if row.get('freq') == ap_freq or row.get('bssid','').lower() in peer_bssids]")
    dispatch = b'        if choice and can_switch:\n            self.execute(choice)'
    if service.count(dispatch) != 1:
        raise ValueError('Unrecognized automatic route dispatch')
    service = service.replace(dispatch, b"""        if choice and can_switch:
            if choice.get('kind') == 'relay' and choice['bssid'].lower() in peer_bssids:
                choice = dict(choice, peer_window=True)
            self.execute(choice)""")
    after = b'        keep_ap = station_window.standalone(old)\n'
    if network.count(after) != 1:
        raise ValueError('Unrecognized network actuator')
    network = network.replace(after, after + b"""        if (keep_ap and choice.get('peer_window') and choice.get('kind') == 'relay' and verify_peer is not None
                and commit and require_internet):
            import uplink_radio
            return uplink_radio.connect(self, old, choice, secret, verify_peer)
""")
    return service, network
