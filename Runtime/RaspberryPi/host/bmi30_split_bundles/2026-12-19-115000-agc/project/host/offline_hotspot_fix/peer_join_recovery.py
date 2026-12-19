"""Hand an idle station to an already visible, enrolled service peer."""
from hashlib import sha256
from pathlib import Path


PARENTS = {
    ('c9b4f77ddcf530c3b6cf454d60a2eacf90c1085dcfdd5d822c24443d6f345c5f','d9050d347b97f61a8f81bc221594305484139f3911b9addf770e7c5763e8fbec'),
    ('32c58bc3c6f9f9dc9d9e05cb5ece4e3dd2335b367458d81c2c80342b758b18f1','d86f935da321cf8717d7c75a392629cd6bf76c10344fe0a5039d55102a12d982'),
    ('78134ac515beeaa186872795b9af16ac5ef7a03cc21f66c99284c14ad8d3ee90','0ba6211514f9846a19157a7941715cad1b8f4ff6a126d5fd3c8d1d31727ab1c6'),
}
PARENT_HELPER = 'ec8f6029ed44ea66cc1f62b76576b2498c352e02cd26a41cbb86552930341b1f'


def patch(service,network,helper):
    pair = tuple(sha256(data).hexdigest() for data in (service,network))
    if pair not in PARENTS or sha256(helper).hexdigest() != PARENT_HELPER:
        raise ValueError('Unrecognized 194500 worker')
    station = b'station_window' if b'hotspot_tick(self, local, permissions, station_window)' in service else b'None'
    call = b'peer_bootstrap.attempt(self, local, bootstrap_visible, _wan_relay_secret)'
    args = b'def attempt(agent, local, rows, resolve):'
    hook = b'    peer, row, _, _ = options[0]\n'
    if service.count(call)!=1 or helper.count(args)!=1 or helper.count(hook)!=1:
        raise ValueError('Unrecognized peer candidate dispatch')
    service = service.replace(call,call[:-1] + b', ' + station + b')')
    helper = helper.replace(args,args[:-2]+b', station=None):')
    helper = helper.replace(hook,hook+b'    if not join_window(agent, local, peer, row, station):\n        return\n')
    marker = b'# BEGIN INSTALLED PEER JOIN POLICY\n'
    data = Path(__file__).read_bytes()
    if data.count(marker)!=1:
        raise ValueError('Unexpected peer join source')
    helper += b'\n' + data.split(marker)[1]
    compile(service,'service.py','exec')
    compile(helper,'wifi_peer_bootstrap.py','exec')
    return service,network,helper


# BEGIN INSTALLED PEER JOIN POLICY
def join_reason(agent, stage):
    if getattr(agent,'peer_join_reason',None)!=stage:
        LOG.info('Peer station acquisition: %s',stage)
    agent.peer_join_reason=stage
    return stage=='ready'


def join_state(agent, local, station, peer, row):
    """Make a bounded loan only for a fresh pinned BSS, after direct NM is idle."""
    import access_policy
    import network
    now=time.monotonic()
    adapter=agent.network
    if not ready(agent,local,now) or agent.switching or now<agent.hold_until or agent.decision.pending:
        return 'policy-busy'
    if (getattr(agent,'hotspot_supported',False) and live_ap_bss(adapter.ap)[0]!=1):
        return 'own-hotspot-recovering'
    with station.locked() as state:
        if (state.get('manual') or state.get('channel_txn') or access_policy.maintenance()
                or access_policy.offline_mode() or station.permissions().get('wifi',True) is not True
                or station.command('iw','dev',adapter.ap,'station','dump')):
            return 'manual-or-ap-client'
        if station.associated():
            return 'station-connected'
        # Never mistake an expired grace timer for an idle activation. NM owns
        # the physical device from PREPARE through ACTIVATED, even after 50 s.
        nm=network.nm_fields('device',adapter.sta,['GENERAL.STATE']).get('GENERAL.STATE','').split(' ',1)[0]
        if nm in ('40','50','60','70','80','90','100') or station.acquisition_pending(state):
            return 'waiting-for-router'
        if nm not in ('10','20','30') or station.active_ap()!=local.get('ap_uuid'):
            return 'radio-changing'
        left=min(state.get('peer_window_until',0),state.get('lease',0))-now
        if left>=8:
            return 'ready'
        key=peer,row['bssid'].lower()
        if now-getattr(agent,'peer_join_loan_at',{}).get(key,float('-inf'))<60:
            return 'waiting-for-peer-window'
        # The stale cached row used for ranking cannot authorize another radio
        # window. Revalidate NM's timestamp, SSID, BSSID and channel first.
        fresh=station.select_bss(station.bss_rows(),row['ssid'],row['bssid'],row['freq'],
                                 time.clock_gettime(time.CLOCK_BOOTTIME))
        if not fresh or fresh[2]!=row['freq']:
            return 'peer-no-longer-visible'
        loans=getattr(agent,'peer_join_loan_at',{})
        agent.peer_join_loan_at={k:t for k,t in loans.items() if now-t<60}
        agent.peer_join_loan_at[key]=now
        if station.acquire(state,40,now)!='acquiring':
            return 'station-owned-elsewhere'
        state['peer_window_until']=state['lease']
        LOG.info('Peer station acquisition: renewed own window')
        return 'ready'


def join_window(agent,local,peer,row,station):
    if station is None or local.get('bssid'):
        return True
    try:
        # Wait across the observed last seconds of an ordinary router attempt.
        # No owner lock is held during sleep. An accepted router/portal/client
        # wins immediately. A deferred candidate keeps its original retry.
        for sample in range(13):
            stage=join_state(agent,local,station,peer,row)
            if stage!='waiting-for-router' or sample==12:
                return join_reason(agent,stage)
            join_reason(agent,stage)
            time.sleep(1)
    except (OSError,ValueError,TypeError,RuntimeError,subprocess.SubprocessError):
        return join_reason(agent,'radio-read-failed')
