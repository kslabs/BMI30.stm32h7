"""Give an idle AlwaysHotspot station a current, bounded service-join lease.

The immutable 213000 helper already renews stock station windows. Its
AlwaysHotspot branch skipped that preflight while activation still demanded
the exact live shared lease. Render only that missing platform branch.
"""
from hashlib import sha256


PARENTS = frozenset({
    'a0aea0232a65300065e7358a2334d1d1488b851f9226ea3bdf74f8753da6fdc0',
})


POLICY = '''
def always_join_state(agent, local, peer, row):
    import access_policy
    import network
    import sta_policy
    import station_window as observations
    now = time.monotonic()
    if not ready(agent, local, now) or agent.decision.pending:
        return 'policy-busy'
    if access_policy.preferences().get('radio_enabled', True) is not True:
        return 'radio-disabled'
    if (getattr(agent, 'hotspot_supported', False)
            and live_ap_bss(agent.network.ap)[0] != 1):
        return 'own-hotspot-recovering'
    owner = sta_policy.Backend()
    if not owner.eligible():
        return 'radio-changing'
    with owner.owner():
        if not owner.retry_seconds():
            return 'policy-busy'
        # Re-read physical/operator state under the same owner used by Access.
        # Never borrow an automatic router activation or another manual lease.
        if (owner.busy() or owner.clients() or owner.offline() or not owner.wifi_allowed()
                or not owner.ap_active() or agent.network.remote_desktop_active()
                or access_policy.preferences().get('radio_enabled', True) is not True):
            return 'manual-or-ap-client'
        if owner.associated():
            return 'station-connected'
        state = network.nm_fields('device', agent.network.sta, ['GENERAL.STATE'])
        state = state.get('GENERAL.STATE', '').split(' ', 1)[0]
        if state in ('40', '50', '60', '70', '80', '90', '100'):
            return 'waiting-for-router'
        if state not in ('10', '20', '30'):
            return 'radio-changing'
        lease = owner.manual_until()
        ours = lease > now and lease == getattr(agent, 'peer_scan_until', 0)
        if lease > now and not ours:
            return 'manual-or-ap-client'
        if not ours and (owner.managed() or owner.up()):
            return 'radio-changing'
        # Ranking can use a cached SSID, but a new radio loan requires NM's
        # fresh exact BSSID, frequency and observation timestamp. This also
        # permits a freshly cached BSS when no scan lease was ever acquired.
        fresh = observations.select_bss(observations.bss_rows(), row['ssid'], row['bssid'],
                                        row['freq'], time.clock_gettime(time.CLOCK_BOOTTIME))
        if not fresh or fresh[2] != row['freq']:
            return 'peer-no-longer-visible'
        # NM may spend 35 seconds activating the profile. A nearly expired
        # scan loan is not a join loan: Access could park the unassociated STA
        # while NM is still authenticating. Give the join its full owner budget.
        if ours and lease - now >= 40:
            return 'ready'
        key = peer, row['bssid'].lower()
        previous = getattr(agent, 'peer_always_join_loan_at', {})
        if not ours and now - previous.get(key, float('-inf')) < 60:
            return 'waiting-for-peer-window'
        until = now + 40
        owner.grant_manual(until)
        agent.peer_scan_until = until
        try:
            owner.wake()
        except Exception:
            # Only our exact new lease may be cleared after a failed wake.
            if owner.manual_until() == until:
                owner.clear_manual()
            agent.peer_scan_until = 0
            raise
        agent.peer_always_join_loan_at = {k: stamp for k, stamp in previous.items() if now - stamp < 60}
        agent.peer_always_join_loan_at[key] = now
        return 'ready'


def always_join_window(agent, local, peer, row):
    try:
        return join_reason(agent, always_join_state(agent, local, peer, row))
    except (OSError, ValueError, TypeError, RuntimeError, subprocess.SubprocessError):
        return join_reason(agent, 'radio-read-failed')
'''


def render(source: bytes) -> bytes:
    if not isinstance(source, bytes) or sha256(source).hexdigest() not in PARENTS:
        raise ValueError('Unrecognized 213000 peer bootstrap helper')
    before = b'''def join_window(agent,local,peer,row,station):
    if station is None or local.get('bssid'):
        return True
'''
    after = b'''def join_window(agent,local,peer,row,station):
    if local.get('bssid'):
        return True
    if station is None:
        return always_join_window(agent, local, peer, row)
'''
    if source.count(before) != 1:
        raise ValueError('Unexpected AlwaysHotspot join preflight')
    result = source.replace(before, after) + POLICY.encode()
    compile(result, 'wifi_peer_bootstrap.py', 'exec')
    return result
