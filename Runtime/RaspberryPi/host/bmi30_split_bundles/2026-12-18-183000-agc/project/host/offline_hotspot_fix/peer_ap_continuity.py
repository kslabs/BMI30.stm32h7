"""Verify the AP's own hardware state independently of automatic STA scans."""
from hashlib import sha256
from pathlib import Path


PARENTS = {
    ('46584c8531090dfc84a235a069f2a8daf5e295cbd37485c5c0b58a0af939e04c', 'd9050d347b97f61a8f81bc221594305484139f3911b9addf770e7c5763e8fbec'),
    ('bee8ebb3db7c48f8b1407dd4cf668f1812aabb42796785c764d7ab5a5a7155c5', 'd86f935da321cf8717d7c75a392629cd6bf76c10344fe0a5039d55102a12d982'),
    ('384e1b572def17fe0f1094a0f2336a556fcf44e5bec4970e756209224288dbce', '0ba6211514f9846a19157a7941715cad1b8f4ff6a126d5fd3c8d1d31727ab1c6'),
}
PARENT_HELPER = '69c6b736b78f83f86bf3009934052881cccaad8ca0461a9d8f9a49907dc09585'


def replace(source, old, updated):
    if source.count(old)!=1:
        raise ValueError('Unrecognized 201500 AP observer')
    return source.replace(old,updated)


def patch(service,network,helper):
    if tuple(sha256(data).hexdigest() for data in (service,network)) not in PARENTS or sha256(helper).hexdigest()!=PARENT_HELPER:
        raise ValueError('Unknown 201500 service path')
    station=b'station_window' if b'hotspot_tick(self, local, permissions, station_window)' in service else b'None'
    anchor=b'            bootstrap_visible = peer_bootstrap.field_visible(self, local, True, '+station+b')'
    service=replace(service,anchor,b'            peer_bootstrap.check_woken_hotspot(self,local,permissions,'+station+b')\n'+anchor)
    if station!=b'None':
        anchor=b'        if peer_bssids and not self.last_scan:\n'
        service=replace(service,anchor,anchor+b'            peer_bootstrap.check_woken_hotspot(self,local,permissions,station_window)\n')
    helper=replace(helper,b'        if identity != agent.hotspot_signature:',
                   b"""        ap_identity=identity[:3] if identity else None
        # A newly associated station still receives its normal settling grace.
        # A scan on the idle virtual interface has no new association to protect.
        connection=identity[3] if identity and identity[4]=='100' else None
        changed_station=connection != getattr(agent,'hotspot_station_connection',None)
        agent.hotspot_station_connection=connection
        if ap_identity != agent.hotspot_signature or changed_station:""")
    helper=replace(helper,b'            agent.hotspot_signature=identity',b'            agent.hotspot_signature=ap_identity')
    helper=replace(helper,b"    if state not in ('10','20','30','100'):",b"    if state not in ('10','20','30','40','50','60','70','80','90','100'):")
    helper=replace(helper,b'        bss,count=live_ap_bss(agent.network.ap)',
                   b"""        if identity[4] not in ('10','20','30','100'):
            status['state']='station-activating'
            return False
        bss,count=live_ap_bss(agent.network.ap)""")
    helper=replace(helper,b'        with hotspot_owner(station) as idle:',
                   b'        with continuity_owner(agent,station,identity,clients) as idle:')
    marker=b'# BEGIN INSTALLED AP CONTINUITY\n'
    source=Path(__file__).read_bytes()
    if source.count(marker)!=1:
        raise ValueError('Unexpected AP continuity source')
    helper+=b'\n'+source.split(marker)[1]
    compile(service,'service.py','exec')
    compile(helper,'wifi_peer_bootstrap.py','exec')
    return service,network,helper


# BEGIN INSTALLED AP CONTINUITY
import contextlib
import time


def idle_peer_station(agent,identity,clients):
    # The final comparison in hotspot_tick also re-reads both NM devices, AP
    # stations, firmware BSS and beacon count, while the owner lock is held.
    return (not clients and identity[4]=='30' and identity[3] in ('','--','/')
            and not agent.switching and not agent.network.remote_desktop_active())


@contextlib.contextmanager
def continuity_owner(agent,station,identity,clients):
    if station is not None:
        with station.locked() as state:
            now=time.monotonic()
            lease=state.get('lease',0)
            if state.get('manual') or state.get('channel_txn'):
                yield False
            elif lease<=now:
                yield True
            else:
                yield (lease==state.get('peer_window_until') and idle_peer_station(agent,identity,clients)
                       and not station.associated() and not station.acquisition_pending(state)
                       and not station.command('iw','dev',agent.network.ap,'station','dump'))
    else:
        import sta_policy
        owner=sta_policy.Backend()
        with owner.owner():
            end=owner.manual_until()
            if owner.busy():
                yield False
            elif end<=time.monotonic():
                yield True
            else:
                yield (end==getattr(agent,'peer_scan_until',None) and idle_peer_station(agent,identity,clients)
                       and not owner.associated() and not owner.clients())


def check_woken_hotspot(agent,local,permissions,station):
    """On the known shared PHY, check the owning AP after lending its idle STA."""
    if not getattr(agent,'hotspot_supported',False) or permissions.get('hotspot',True) is not True:
        return
    # The driver tears the BSS down asynchronously when the virtual interface
    # attaches. An already healthy AP pays a single read and no confirmation wait.
    time.sleep(.35)
    hotspot_tick(agent,local,permissions,station)
    sample=getattr(agent,'hotspot_bad',None)
    if sample and agent.hotspot_health.get('state')=='checking-silent-bss' and not sample[2]:
        # No station manager lock is held while confirming a second physical
        # sample. An operator, client, or router acquisition can still win.
        delay=AP_CONFIRM-(time.monotonic()-sample[0])
        if delay>0:
            time.sleep(delay+.02)
        hotspot_tick(agent,local,permissions,station)
