"""Verify and recover an active NetworkManager hotspot whose firmware BSS has stopped."""
import hashlib
from pathlib import Path


PARENTS = {
    ('df4d466d12a2bee373bcc20276b6d7381c298dfc565f5b8d254799fb81fefafa',
     'b4476e9ed9d18b0b0aa2cb4c73bbb57d0465e0b8fd63437cb9c2c12d23fc463d'),
    ('ffeb76c41fbbd68fb07fcb3f14d964834a1f11a07e46498e89461e7a65e35eef',
     '82c49780f6281205c24fda8725900c9def9ea8eb4298c0e4f5db747b07b4531a'),
    ('02a0d2f6c15bebb5d01841cd6e9748ab296b3c5ad642979b24e053517a18aebe',
     'b5bcf5f4dc91dc9260bdf9e85d6ae1c6531e44715b0305667d6a4aed2fc1e772'),
}
HELPER = 'e32833174779817204e2bb85747a9875d62809da22ebc3699b0e7920a03dcf4b'


def substitute(source, old, updated):
    if source.count(old) != 1:
        raise ValueError('Unexpected 191500 service connection path')
    return source.replace(old, updated)


def patch(service, network, helper):
    pair = tuple(hashlib.sha256(data).hexdigest() for data in (service, network))
    if pair not in PARENTS or hashlib.sha256(helper).hexdigest() != HELPER:
        raise ValueError('Unrecognized 191500 hotspot worker')
    station = b'station_window' if b'peer_bssids = set() if listener' in service else b'None'
    anchor = b'        local = self.network.snapshot()\n'
    if service.count(anchor) != 1:
        raise ValueError('Unexpected hotspot observer entry point')
    service = service.replace(anchor, anchor + b'        if peer_bootstrap.hotspot_tick(self, local, permissions, '
                              + station + b'):\n            local = self.network.snapshot()\n')
    state = b"            self.state['rs485_wifi_enabled'] ="
    if service.count(state) != 1:
        raise ValueError('Unexpected network status publisher')
    service = service.replace(state, b"            self.state['hotspot_radio'] = dict(self.hotspot_health)\n" + state)
    scan = b'    if not rescan:\n        return cached'
    if helper.count(scan) != 1:
        raise ValueError('Unexpected hotspot scan owner')
    helper = helper.replace(scan, b"    if not rescan or time.monotonic() < getattr(agent, 'hotspot_settle_until', 0):\n        return cached")
    # iproute2 suppresses the device in JSON when the show command has an
    # explicit dev filter. Keep the existing userspace dev and nexthop checks.
    helper = substitute(helper, b"'show', 'default', 'dev', adapter.sta", b"'show', 'default'")
    helper = substitute(helper, b'    frequency = adapter.current_ap_frequency()\n',
                        b"    frequency = (adapter.current_ap_frequency() if old.get('bssid')\n"
                        b"                 else peer_home_frequency(adapter,old,fields))\n")
    if station == b'None':
        network = substitute(network,b"and self.current_ap_frequency() == choice['freq'])",
                             b"and (self.current_ap_frequency() if old.get('bssid') else peer_bootstrap.saved_ap_channel(self,old)[2]) == choice['freq'])")
    start = helper.index(b'    now = time.monotonic()', helper.index(b'def standalone_connect('))
    end = helper.index(b"    if not txn.get('ticket'):", start)
    helper = helper[:start] + b'    txn = begin_peer_connect(station, adapter, old, choice)\n' + helper[end:]
    start = helper.index(b'    if (time.monotonic()', helper.index(b'def check_link('))
    end = helper.index(b'\n\ndef signed_ap(',start)
    helper = helper[:start] + b'    strict_radio_link(adapter, choice, ident, old, expected)\n' + helper[end:]
    helper = substitute(helper,b'        check_link(adapter, choice, ident, old)\n        wan = verify',
                        b'        await_radio_link(adapter, choice, ident, old)\n        wan = verify')
    network = substitute(network,b'                peer_bootstrap.check_link(self, choice, ident, old)\n                require_internet',
                         b'                peer_bootstrap.await_radio_link(self, choice, ident, old)\n                require_internet')
    helper = substitute(helper,b'    message = str(exc)\n',b'    message = str(exc)\n    if message in PEER_STAGES:\n        return PEER_STAGES[message][0]\n')
    helper = substitute(helper,b'schedule_peer_retry(agent, local, choice, failure)',
                        b'schedule_peer_retry(agent, local, choice, PEER_STAGES.get(str(exc), (failure, failure))[1])')
    helper = substitute(helper,b"peer, type(exc).__name__)",b"peer, failure)")
    helper = substitute(helper,b"    node = agent.protocol.verify(reply['self'])",
                        b"    try:\n        node = agent.protocol.verify(reply['self'])\n    except Exception as exc:\n        raise RuntimeError('Peer self signature invalid') from exc")
    marker = b'# BEGIN INSTALLED HOTSPOT GUARD\n'
    code = Path(__file__).read_bytes()
    if code.count(marker) != 1:
        raise ValueError('Unexpected hotspot guard source')
    helper += b'\n' + code.split(marker)[1]
    compile(service, 'service.py', 'exec')
    compile(network, 'network.py', 'exec')
    compile(helper, 'wifi_peer_bootstrap.py', 'exec')
    return service, network, helper


# BEGIN INSTALLED HOTSPOT GUARD
import contextlib
import json
import re
import struct
import subprocess
import time
from pathlib import Path


AP_GRACE = 25
AP_CONFIRM = 6
AP_COOLDOWN = 120
AP_LAYOUT = Path('/run/bmi30-radio-layout/status.json')
AP_LAST_ACTION = Path('/run/bmi30-network/hotspot-recovery.json')
NM_PATH = re.compile(r'/org/freedesktop/NetworkManager/ActiveConnection/\d+\Z')
PROFILE_UUID = re.compile(r'[\da-fA-F]{8}(?:-[\da-fA-F]{4}){3}-[\da-fA-F]{12}\Z')
PEER_STAGES = {
    'No unambiguous station gateway': ('station-default-gateway', 'gateway'),
    'Peer gateway is not directly reachable through the station': ('station-gateway-route', 'gateway'),
    'Peer station profile changed': ('station-profile','radio'),
    'Peer station BSSID or SSID changed': ('station-bssid-ssid','radio'),
    'Local hotspot profile changed': ('hotspot-profile','radio'),
    'Local hotspot is on a different channel': ('hotspot-channel','radio'),
    'Peer lease expired': ('lease-expired','topology'),
    'Peer home channel unavailable': ('hotspot-home-channel','radio'),
    'Peer target changed channel': ('target-channel','radio'),
    'Unexpected peer gateway': ('challenge-response','authentication'),
    'Peer self signature invalid': ('signature','authentication'),
    'Signed peer identity, topology or hotspot does not match the selected station': ('signed-ap','authentication'),
    'Peer service path is missing, expired, cyclic or too long': ('signed-path','topology'),
    'Offline association must reach a smaller root': ('root-order','topology'),
    'Peer Internet route is unusable or unreserved': ('wan-reservation','internet'),
    'Peer Internet probe failed': ('wan-probe','internet'),
    'Standalone hotspot failed the final link check': ('station-commit','radio'),
}


def strict_radio_link(adapter, choice, ident, old, expected):
    if time.monotonic() >= choice.get('service_expires', float('inf')):
        raise RuntimeError('Peer lease expired')
    if not adapter.station_matches(expected):
        if adapter.active(adapter.sta) != ident:
            raise RuntimeError('Peer station profile changed')
        raise RuntimeError('Peer station BSSID or SSID changed')
    if adapter.active(adapter.ap) != old['ap_uuid']:
        raise RuntimeError('Local hotspot profile changed')
    if adapter.current_ap_frequency() != choice['freq']:
        raise RuntimeError('Local hotspot is on a different channel')


def await_radio_link(adapter, choice, ident, old):
    # NM activation can precede publication of the final iw/DBus state.
    # The checkpoint is retained; only a complete match permits authentication.
    for attempt in range(9):
        try:
            return check_link(adapter, choice, ident, old)
        except RuntimeError as exc:
            if attempt == 8 or PEER_STAGES.get(str(exc),('',''))[1] != 'radio':
                raise
            time.sleep(.25)


def configured_frequency(role):
    channel = role.get('802-11-wireless.channel','')
    if not isinstance(channel,str) or not channel.isascii() or not channel.isdecimal():
        return 0
    channel = int(channel)
    band = role.get('802-11-wireless.band')
    if band == 'bg' and 1 <= channel <= 14:
        return 2484 if channel == 14 else 2407 + 5 * channel
    if band == 'a' and 1 <= channel <= 180:
        return 5000 + 5 * channel
    return 0


def peer_home_frequency(adapter, old, role):
    import network
    fixed = configured_frequency(role)
    if fixed:
        return fixed
    # For an automatic channel ask the AP's own supplicant, which reports its
    # BSS frequency even while the unassociated STA is scanning other channels.
    status = network.run('wpa_cli','-i',adapter.ap,'status')
    radio = dict(line.split('=',1) for line in status.splitlines() if '=' in line)
    if (radio.get('mode') == 'AP' and radio.get('wpa_state') == 'COMPLETED'
            and radio.get('ssid') == old['ap']['ssid']
            and radio.get('bssid','').lower() == old['ap']['bssid'].lower()):
        freq = radio.get('freq','')
        if freq.isascii() and freq.isdecimal() and 2400 < int(freq) <= 5900:
            return int(freq)
    raise RuntimeError('Peer home channel unavailable')


def begin_peer_connect(station, adapter, old, choice):
    """Reserve the existing station manager's checkpoint using the AP's home channel."""
    import access_policy
    import network
    import uuid
    with station.locked() as state:
        now = time.monotonic()
        if (min(state.get('peer_window_until',0),state.get('lease',0)) <= now
                or state.get('manual') or state.get('channel_txn') or station.associated()
                or station.acquisition_pending(state) or access_policy.maintenance() or access_policy.offline_mode()
                or station.permissions().get('wifi',True) is not True
                or station.command('iw','dev',adapter.ap,'station','dump')):
            raise RuntimeError('Standalone hotspot is busy')
        ident = station.active_ap()
        if ident != old.get('ap_uuid') or not PROFILE_UUID.fullmatch(ident or ''):
            raise RuntimeError('Local hotspot profile changed')
        role = network.nm_fields('connection',ident,['connection.interface-name','802-11-wireless.mode',
                                 '802-11-wireless.band','802-11-wireless.channel'])
        if role.get('802-11-wireless.mode') != 'ap' or role.get('connection.interface-name') != adapter.ap:
            raise RuntimeError('Local hotspot profile changed')
        home = peer_home_frequency(adapter,old,role)
        row = station.select_bss(station.bss_rows(),choice['ssid'],choice['bssid'],home,
                                 time.clock_gettime(time.CLOCK_BOOTTIME))
        if not row or row[2] != choice['freq']:
            raise RuntimeError('Peer target changed channel')
        moving = row[2] != home
        checkpoint = network.Checkpoint((adapter.sta,adapter.ap) if moving else (adapter.sta,),timeout=95)
        txn = dict(ticket=str(uuid.uuid4()), checkpoint=str(checkpoint.path), expires=now+85,
                   moving=moving, ap=ident, old_freq=home, freq=row[2], bssid=row[1], ssid=choice['ssid'],
                   old_band=role['802-11-wireless.band'], old_channel=role['802-11-wireless.channel'])
        state.update(channel_txn=txn, manual=True, lease=txn['expires'])
        station.save_state(state)
        if moving:
            try:
                station.apply_ap_channel(ident,row[2])
            except Exception:
                station.settle_channel(state,False)
                raise
        return txn


def firmware_payload(interface, body, size):
    header = struct.pack('<IiIII',262,size,20,0,0x14e46c77)
    out = subprocess.run(['iw','dev',interface,'vendor','recvbin','0x001018','0x1','-'],
                         input=header+body,capture_output=True,check=True,timeout=4).stdout
    fields = {}
    offset = 0
    while offset < len(out):
        length, key = struct.unpack_from('<HH',out,offset)
        if length < 4 or offset + length > len(out) or key in fields:
            raise ValueError('Bad firmware response')
        fields[key] = out[offset+4:offset+length]
        offset += (length+3) & ~3
    data = fields.get(2,b'')
    if fields.keys() != {1,2} or not 4 <= len(data) <= size or fields[1] != struct.pack('<H',len(data)):
        raise ValueError('Incomplete firmware response')
    return data


def live_ap_bss(interface):
    bss = struct.unpack_from('<I',firmware_payload(interface,b'bss\0'+struct.pack('<i',-1),32))[0]
    if bss not in (0,1):
        raise ValueError('Unknown BSS state')
    if bss:
        return 1, None
    counters = firmware_payload(interface,b'counters\0',1536)
    if len(counters) < 848 or struct.unpack_from('<HH',counters) != (10,848):
        raise ValueError('Unrecognized firmware beacon counters')
    return 0, struct.unpack_from('<I',counters,216)[0]


def role_fields(info):
    def field(name):
        found = re.search(r'^\s*' + name + r' (\S+)\s*$', info, re.M)
        if not found:
            raise ValueError('Incomplete Wi-Fi interface description')
        return found[1]
    return tuple(field(k) for k in ('wiphy','wdev','type','addr'))


def compatible_radio(adapter):
    import network
    if adapter.ap != 'wlan0ap' or adapter.sta != 'wlan0':
        return False
    layout = json.loads(AP_LAYOUT.read_bytes())
    if layout.get('ok') is not True or layout.get('layout') != 'primary-AP-virtual-STA':
        return False
    driver = network.run('ethtool','-i',adapter.ap).splitlines()
    return {'driver: brcmfmac','version: 7.45.16.144','firmware-version: 01-b677b91b'}.issubset(driver)


def hotspot_identity(adapter, local):
    import network
    ident = local.get('ap_uuid', '')
    if not isinstance(ident,str) or not PROFILE_UUID.fullmatch(ident) or not local.get('ap',{}).get('ssid'):
        return None
    ap = role_fields(network.run('iw','dev',adapter.ap,'info'))
    sta = role_fields(network.run('iw','dev',adapter.sta,'info'))
    if (ap[0] != sta[0] or ap[1] != '0x1' or ap[1] == sta[1] or ap[2] != 'AP'
            or sta[2] != 'managed' or ap[3].lower()!=local['ap'].get('bssid','').lower()):
        return None
    fields=['GENERAL.CON-UUID','GENERAL.CON-PATH','GENERAL.STATE']
    device=network.nm_fields('device',adapter.ap,fields)
    path=device.get('GENERAL.CON-PATH','')
    if (device.get('GENERAL.CON-UUID')!=ident or not NM_PATH.fullmatch(path)
            or device.get('GENERAL.STATE','').split(' ',1)[0]!='100'):
        return None
    profile=network.nm_fields('connection',ident,['connection.uuid','connection.interface-name',
                             '802-11-wireless.mode','802-11-wireless.ssid'])
    if (profile.get('connection.uuid')!=ident or profile.get('connection.interface-name')!=adapter.ap
            or profile.get('802-11-wireless.mode')!='ap'
            or profile.get('802-11-wireless.ssid')!=local['ap']['ssid']):
        return None
    link=network.nm_fields('device',adapter.sta,fields)
    state=link.get('GENERAL.STATE','').split(' ',1)[0]
    if state not in ('10','20','30','100'):
        return None
    return ident, path, ap[3].lower(), link.get('GENERAL.CON-PATH',''), state


def quiet_clients(adapter):
    import network
    dump = network.run('iw','dev',adapter.ap,'station','dump').strip()
    if not dump:
        return ()
    # brcmfmac can retain a station entry after the AP's own BSS has gone down.
    # An idle minute alone is insufficient: each byte counter must still match on
    # both observations and the final check immediately before NM activation.
    result = []
    for row in re.split(r'(?m)^Station ',dump)[1:]:
        mac=row.split()[0].lower()
        inactive=re.search(r'(?m)^\s*inactive time:\s*(\d+) ms\s*$',row)
        rx=re.search(r'(?m)^\s*rx bytes:\s*(\d+)\s*$',row)
        tx=re.search(r'(?m)^\s*tx bytes:\s*(\d+)\s*$',row)
        if not inactive or int(inactive[1])<60000 or not rx or not tx:
            return None
        result.append((mac,int(rx[1]),int(tx[1])))
    return tuple(sorted(result)) if result else None


def read_cooldown(now):
    try:
        data=json.loads(AP_LAST_ACTION.read_bytes())
        if data['boot'] == Path('/proc/sys/kernel/random/boot_id').read_text().strip():
            end=float(data['until'])
            if now < end <= now + AP_COOLDOWN + 1:
                return end
    except (OSError,ValueError,TypeError,KeyError):
        pass
    return 0


def save_cooldown(until):
    import network
    boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    network.atomic(AP_LAST_ACTION,json.dumps({'boot':boot,'until':until}),0o600)


@contextlib.contextmanager
def hotspot_owner(station):
    if station is not None:
        with station.locked() as state:
            now=time.monotonic()
            yield not (state.get('manual') or state.get('channel_txn') or state.get('lease',0)>now)
    else:
        import sta_policy
        owner=sta_policy.Backend()
        with owner.owner():
            yield not (owner.busy() or owner.manual_until()>time.monotonic())


def hotspot_tick(agent, local, permissions, station):
    """Reopen only a physically silent, intended AP with a stable NM owner."""
    import access_policy
    import network
    now=time.monotonic()
    if not hasattr(agent,'hotspot_health'):
        agent.hotspot_health={'state':'starting'}
        agent.hotspot_signature=None
        agent.hotspot_bad=None
        agent.hotspot_grace=now+AP_GRACE
        agent.hotspot_cooldown=read_cooldown(now)
        agent.hotspot_supported=None
        agent.hotspot_probe_at=0
    status=agent.hotspot_health
    try:
        if permissions.get('hotspot',True) is not True or access_policy.maintenance() or agent.switching:
            agent.hotspot_bad=None
            agent.hotspot_grace=now+AP_GRACE
            status['state']='disabled-or-busy'
            return False
        if agent.hotspot_supported is None or now>=agent.hotspot_probe_at:
            agent.hotspot_supported=compatible_radio(agent.network)
            agent.hotspot_probe_at=now+(300 if agent.hotspot_supported else 60)
        if not agent.hotspot_supported:
            status['state']='unsupported'
            return False
        identity=hotspot_identity(agent.network,local)
        if identity != agent.hotspot_signature:
            agent.hotspot_bad=None
            agent.hotspot_signature=identity
            agent.hotspot_grace=now+AP_GRACE
        if not identity or now < agent.hotspot_grace:
            status['state']='waiting-for-stable-ap'
            return False
        bss,count=live_ap_bss(agent.network.ap)
        status.pop('error_type',None)
        if bss:
            agent.hotspot_bad=None
            status['state']='up'
            return False
        if now < agent.hotspot_cooldown:
            agent.hotspot_bad=None
            status['state']='cooldown'
            return False
        clients=quiet_clients(agent.network)
        if clients is None:
            agent.hotspot_bad=None
            status['state']='clients-active'
            return False
        first=agent.hotspot_bad
        if first is None or first[1:] != (count,clients) or now-first[0]>90:
            agent.hotspot_bad=now,count,clients
            status['state']='checking-silent-bss'
            return False
        if now-first[0]<AP_CONFIRM:
            return False
        with hotspot_owner(station) as idle:
            if (not idle or access_policy.maintenance() or agent.network.permissions().get('hotspot',True) is not True
                    or hotspot_identity(agent.network,local)!=identity or quiet_clients(agent.network)!=clients
                    or live_ap_bss(agent.network.ap)!=(0,count)):
                agent.hotspot_bad=None
                agent.hotspot_grace=now+AP_GRACE
                status['state']='owner-or-radio-changed'
                return False
            agent.hotspot_bad=None
            agent.hotspot_cooldown=now+AP_COOLDOWN
            save_cooldown(agent.hotspot_cooldown)
            agent.hotspot_settle_until=now+40
            agent.hold_until=max(agent.hold_until,agent.hotspot_settle_until)
            status.update(state='reactivating',last_attempt_mono=now)
            network.run('nmcli','--wait','15','con','up','uuid',identity[0],'ifname',agent.network.ap,timeout=22)
        status['state']='awaiting-firmware-readback'
        return True
    except (OSError,RuntimeError,ValueError,TypeError,KeyError,struct.error,subprocess.SubprocessError) as exc:
        agent.hotspot_bad=None
        status['state']='recheck'
        status['error_type']=type(exc).__name__
        return False
