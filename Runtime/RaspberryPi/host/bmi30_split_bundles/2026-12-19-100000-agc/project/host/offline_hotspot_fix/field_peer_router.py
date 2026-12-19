"""Short-lived router offers over authenticated peer exchanges.

Offers are not gossip credentials and never enter a catalog, journal or file.
Only a freshly authenticated direct-WAN peer may provide its live Wi-Fi uplink.
The normal AES-GCM envelope, challenge and request binding remain intact.
"""
import ast
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import time
import uuid

TTL = 60
RETRY = 300
ACCESS_SETTINGS = Path('/var/lib/bmi30-access/settings.json')
BUSY = Path('/run/bmi30-access/busy')
PREFIX = 'bmi30-peer-router:'
SERVICE_PARENTS = frozenset({
    '8e40b7711344c2659f9df650c7fe837b7638a0e810a433d7a033175b6eb9da74',
    '8d846a5c6806cd304eceb76bcbe7d94e3f903f0853e74f39f3f8d33d40afb189',
    '893989db36200221549a574652668b106a7e0bee84e7fc51aca74cb087ea57f4',
})
NETWORK_PARENTS = frozenset({
    '81b8bdcfb6fdd6598b6aa51ec98d6de17f0286485242f337e271fad7c143ec64',
    '5f097c01fbddd86b9d2e5b8f47f72f8151eeb7a350484fcd94623fa2d5864856',
    'd6b497a7360b2e32f4447ace0ba53fae411ff5231e6da2711c429a8a3aecc5c7',
})
PEER_PARENT = 'a0aea0232a65300065e7358a2334d1d1488b851f9226ea3bdf74f8753da6fdc0'
PEER_JOIN_PARENT = 'dcff3d1d72dc30b683af8b9e224e79790bf57f9e79f804b1dcad9ee830cbd8a6'
ID = re.compile(r'BMI30-[A-Z0-9-]{1,50}\Z')
BSSID = re.compile(r'(?:[\da-f]{2}:){5}[\da-f]{2}\Z')
REQUEST = re.compile(r'[a-f0-9]{32}\Z')


def owned_busy(path=BUSY, now=None):
    try:
        path = Path(path); info = path.lstat()
        age = (time.time() if now is None else now) - info.st_mtime
        return (stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
                and info.st_size <= 80 and 0 <= age < 120
                and re.fullmatch(PREFIX + r'[a-f0-9]{32}', path.read_text()) is not None)
    except (OSError, ValueError):
        return False


def _claim():
    token = PREFIX + uuid.uuid4().hex
    BUSY.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    descriptor = os.open(BUSY, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, 'w') as stream:
        stream.write(token); stream.flush(); os.fsync(stream.fileno())
    return token


def _release(token):
    try:
        if BUSY.read_text() == token:
            BUSY.unlink()
    except OSError:
        pass


def _holds(token):
    try:
        return owned_busy(BUSY) and BUSY.read_text() == token
    except OSError:
        return False


def _permitted(agent, *, own_busy=False, medium='wifi'):
    import access_policy
    import radio_access_policy
    from transport_policy import allows
    return (radio_access_policy.enabled() and not access_policy.offline_mode()
            and (own_busy or not access_policy.maintenance())
            and medium in ('wifi','bluetooth') and allows(agent, medium)
            and agent.network.permissions().get('wifi', True) is True
            and not agent.config.get('observe') and agent.config.get('automatic') is True)


def _parent(agent, local, now):
    from wifi_peer_bootstrap import bound_parent
    parent = bound_parent(agent, local, now)
    if (not parent or not ID.fullmatch(str(parent.get('peer', '')))
            or not BSSID.fullmatch(str(parent.get('bssid', '')))
            or not agent.network.station_matches(local)):
        return None
    return parent


def _access_revision(ssid):
    """Tie an offer for a forgotten SSID to the current local access settings."""
    import access_policy
    if not access_policy.forgotten(ssid):
        return None
    try:
        info = ACCESS_SETTINGS.stat()
    except OSError:
        return False
    return info.st_dev, info.st_ino, info.st_mtime_ns


def _allowed_receipt(offer):
    current = _access_revision(offer['ssid'])
    return current is not False and (current is None or current == offer.get('access_revision'))


def _remember_offer(agent, offer, now):
    # Called under the agent lock. Keep one current offer per authenticated
    # source; replacing a router on the donor supersedes its previous offer.
    offers = {key: value for key, value in getattr(agent, 'peer_router_offers', {}).items()
              if value['expires'] > now and key != offer['source']}
    if len(offers) >= 32:
        oldest = min(offers, key=lambda source: offers[source]['expires'])
        del offers[oldest]
    offers[offer['source']] = offer
    agent.peer_router_offers = offers


def _discard(agent,offer):
    with agent.lock:
        offers = getattr(agent, 'peer_router_offers', {})
        if offers.get(offer['source']) is offer:
            del offers[offer['source']]


def request(agent, address, expected, request_id, *, medium='wifi'):
    """Called in the existing authenticated contact() request preparation."""
    now = time.monotonic(); local = agent.local or {}
    parent = _parent(agent, local, now)
    target=expected or (parent['peer'] if parent and address==parent.get('gateway') else None)
    if (not _permitted(agent,medium=medium) or not ID.fullmatch(str(target or ''))
            or target==agent.config['id'] or not REQUEST.fullmatch(request_id)):
        return None
    with agent.lock:
        cached = getattr(agent, 'peer_router_offers', {}).get(target)
    bound=bool(parent and target==parent['peer'] and (medium=='bluetooth' or address==parent['gateway']))
    if (cached and cached.get('expires', 0) > now + 10 and _allowed_receipt(cached)
            and (not bound or cached.get('parent')==target)):
        return None
    return dict(version=1, recipient=agent.config['id'], parent=target, request_id=request_id)


def _live_profile(agent, local):
    import network
    state=getattr(agent,'state',{})
    observed=state.get('checked_mono')
    if (type(observed) not in (int,float) or not 0 <= time.monotonic()-observed < 30
            or state.get('routing_tick_ok') is False
            or not local.get('internet', {}).get('ok') or local.get('uplink') != 'wifi'
            or local.get('path') != [agent.config['id']] or local.get('parent')
            or local.get('ssid', '').upper().startswith('BMI30')
            or not agent.network.station_matches(local)
            or agent.network.current_ap_frequency() != local.get('freq')):
        return None
    ident = local.get('station_uuid')
    fields = network.nm_fields('connection', ident,
        ['connection.uuid', '802-11-wireless.mode', '802-11-wireless.ssid',
         '802-11-wireless-security.key-mgmt', '802-11-wireless-security.psk'], secrets=True)
    ssid = fields.get('802-11-wireless.ssid', '')
    psk = fields.get('802-11-wireless-security.psk', '')
    security = fields.get('802-11-wireless-security.key-mgmt')
    if (fields.get('connection.uuid') != ident or fields.get('802-11-wireless.mode') != 'infrastructure'
            or ssid != local.get('ssid') or not 1 <= len(ssid.encode()) <= 32
            or security not in ('wpa-psk', 'sae') or not isinstance(psk, str) or not 8 <= len(psk) <= 64
            or not agent.network.station_matches(local)):
        return None
    # This intentional opt-in exporter can read an active central RAM profile.
    # It does NOT change CredentialPolicy.accept/shared or remember_secret.
    return dict(ssid=ssid, psk=psk, security=security)


def respond(agent, incoming, reply, *, medium='wifi'):
    """Add only a requested, request-bound private offer to /exchange."""
    asked = incoming.get('router_offer_request')
    if not isinstance(asked, dict):
        return reply
    source = incoming.get('_source_id')
    if (asked.get('version') != 1 or asked.get('parent') != agent.config['id']
            or asked.get('recipient') != source or not ID.fullmatch(str(source or ''))
            or asked.get('request_id') != incoming.get('request_id')
            or not REQUEST.fullmatch(str(asked.get('request_id', '')))
            or agent.switching or not _permitted(agent,medium=medium)):
        return reply
    local = dict(agent.local or {})
    try:
        profile = _live_profile(agent, local)
    except Exception:
        return reply
    if profile is None:
        return reply
    # Revalidate the live observation after reading NM secrets.  No saved
    # inactive SSID, Ethernet uplink or chained relay can authorize an offer.
    current = agent.local or {}
    if any(current.get(key) != local.get(key) for key in ('station_uuid', 'ssid', 'bssid', 'freq', 'path')):
        return reply
    offer = dict(version=1, source=agent.config['id'], source_boot=agent.boot,
                 recipient=source, request_id=asked['request_id'], ttl=TTL,
                 bssid=local['bssid'], freq=local['freq'], **profile)
    return dict(reply, router_offer=offer)


def receive(agent, reply, asked, address, elapsed, *, medium='wifi'):
    """Ignore an invalid offer without breaking the existing healthy peer link."""
    now = time.monotonic(); local = agent.local or {}
    parent = _parent(agent, local, now)
    value = reply.get('router_offer')
    try:
        node=agent.protocol.verify(reply['self'])
        record_age=reply['record_ages'][node['id']]
        if (type(record_age) not in (int,float) or not math.isfinite(record_age)
                or not 0<=record_age+elapsed<30):
            return False
    except (ValueError,TypeError,KeyError):
        return False
    import peer_uplink_memory
    revision = _access_revision(node.get('ssid', ''))
    if revision is None:
        peer_uplink_memory.observe(agent,reply['self'],record_age,elapsed)
    if not isinstance(value,dict) or not isinstance(asked,dict):
        return False
    target=asked.get('parent')
    ttl = value.get('ttl'); ssid = value.get('ssid'); psk = value.get('psk'); freq = value.get('freq')
    if (not _permitted(agent,medium=medium) or not ID.fullmatch(str(target or ''))
            or target==agent.config['id'] or value.get('version') != 1 or value.get('source') != target
            or value.get('recipient') != agent.config['id'] or value.get('source_boot') != node.get('boot')
            or node.get('id') != target or node.get('path') != [target]
            or any(value.get(key) != node.get(key) for key in ('ssid','bssid','freq'))
            or node.get('parent') or not node.get('internet', {}).get('ok') or node.get('uplink') != 'wifi'
            or value.get('request_id') != asked.get('request_id') or reply.get('request_id') != asked.get('request_id')
            or type(ttl) is not int or not 1 <= ttl <= TTL or not math.isfinite(elapsed) or not 0 <= elapsed < 8
            or not isinstance(ssid, str) or not 1 <= len(ssid.encode()) <= 32 or ssid.upper().startswith('BMI30')
            or not isinstance(psk, str) or not 8 <= len(psk) <= 64 or value.get('security') not in ('wpa-psk', 'sae')
            or not BSSID.fullmatch(str(value.get('bssid', ''))) or type(freq) is not int or not 2400<=freq<=7125):
        return False
    bound=bool(parent and target==parent['peer'] and (medium=='bluetooth' or address==parent['gateway']))
    expires=min(parent['expires'],now+ttl-elapsed) if bound else now+ttl-elapsed
    if expires <= now or revision is False:
        return False
    cached=dict(value,expires=expires,parent=parent['peer'] if bound else None,parent_boot=node['boot'],
                medium=medium,access_revision=revision)
    with agent.lock:
        if agent.switching or not _permitted(agent,medium=medium):
            return False
        _remember_offer(agent,cached,now)
    if revision is None:
        peer_uplink_memory.observe(agent,reply['self'],record_age,elapsed,offer=value)
    return True


def _idle(agent, local, medium, *, own_busy=False):
    media = ('wifi', 'bluetooth') if medium is None else (medium,)
    if (not any(_permitted(agent, own_busy=own_busy, medium=item) for item in media)
            or agent.switching or local.get('clients')
            or agent.network.remote_desktop_active()):
        return False
    import network
    if network.run('iw', 'dev', agent.network.ap, 'station', 'dump', check=False):
        return False
    try:
        import sta_policy
        owner = sta_policy.Backend()
        if owner.eligible():
            with owner.owner():
                return owner.manual_until() <= time.monotonic() and not owner.clients()
        if getattr(agent.network,'_peer_router_layout',None)=='always':
            return False
    except ImportError:
        if getattr(agent.network,'_peer_router_layout',None)=='always':
            return False
    try:
        import station_window as station
        with station.locked() as state:
            now = time.monotonic()
            if (state.get('channel_txn') or (state.get('manual') and state.get('lease', 0) > now)):
                return False
    except ImportError:
        return False
    return True


def _lend(agent,local,token,medium):
    """Borrow only an idle unassociated station from its existing owner."""
    if local.get('bssid'):
        return None
    import network
    import station_window as station
    try:
        import sta_policy
        owner=sta_policy.Backend()
    except ImportError:
        owner=None
    layout=getattr(agent.network,'_peer_router_layout',None)
    if layout not in ('always','stock'):
        raise RuntimeError('Station owner layout is unavailable')
    code=network.nm_fields('device',agent.network.sta,['GENERAL.STATE']).get('GENERAL.STATE','').split(' ',1)[0]
    if code not in ('10','20','30'):
        raise RuntimeError('Station is already activating another router')
    if layout=='always':
        if not owner:raise RuntimeError('AlwaysHotspot owner proof is unavailable')
        with owner.owner():
            code=network.nm_fields('device',agent.network.sta,['GENERAL.STATE']).get('GENERAL.STATE','').split(' ',1)[0]
            if (not owner.eligible() or not _holds(token) or not _permitted(agent,own_busy=True,medium=medium) or owner.manual_until()>time.monotonic()
                    or code not in ('10','20','30')
                    or owner.associated() or owner.clients() or owner.offline() or not owner.wifi_allowed()
                    or not owner.ap_active() or owner.managed() or owner.up() or agent.network.remote_desktop_active()):
                raise RuntimeError('Station loan is owned by another operation')
            until=time.monotonic()+40
            owner.grant_manual(until)
            try:owner.wake()
            except Exception:
                if owner.manual_until()==until:owner.clear_manual()
                raise
            return dict(kind='always',until=until,owner=owner,sta=agent.network.sta)
    with station.locked() as state:
        code=network.nm_fields('device',agent.network.sta,['GENERAL.STATE']).get('GENERAL.STATE','').split(' ',1)[0]
        if (not _holds(token) or not _permitted(agent,own_busy=True,medium=medium) or state.get('manual')
                or code not in ('10','20','30')
                or state.get('channel_txn') or state.get('lease',0)>time.monotonic()
                or station.associated() or station.acquisition_pending(state)
                or agent.network.remote_desktop_active()):
            raise RuntimeError('Station loan is owned by another operation')
        old_managed=station.managed()
        if station.acquire(state,90,time.monotonic())!='acquiring':
            raise RuntimeError('Station owner refused a direct-router loan')
        state['peer_window_until']=state['lease']
        return dict(kind='stock',until=state['lease'],was_managed=old_managed,sta=agent.network.sta)


def _release_loan(loan):
    if not loan:return
    import network
    if loan['kind']=='always':
        owner=loan['owner']
        with owner.owner():
            code=network.nm_fields('device',loan['sta'],['GENERAL.STATE']).get('GENERAL.STATE','').split(' ',1)[0]
            if code not in ('10','20','30'):return
            if owner.manual_until()==loan['until'] and not owner.associated():
                owner.clear_manual();owner.quiet()
    else:
        import station_window as station
        with station.locked() as state:
            code=network.nm_fields('device',loan['sta'],['GENERAL.STATE']).get('GENERAL.STATE','').split(' ',1)[0]
            if code not in ('10','20','30'):return
            if (state.get('lease')==loan['until'] and state.get('peer_window_until')==loan['until']
                    and not state.get('manual') and not state.get('channel_txn') and not station.associated()):
                state.pop('lease',None);state.pop('peer_window_until',None)
                if not loan['was_managed']:station.quiet(state)


def _loan_idle(agent,local,loan,medium):
    if not loan:return _idle(agent,local,medium,own_busy=True)
    import network
    if (not _permitted(agent,own_busy=True,medium=medium) or agent.network.remote_desktop_active()
            or network.run('iw','dev',agent.network.ap,'station','dump',check=False)):
        return False
    if loan['kind']=='always':
        owner=loan['owner']
        with owner.owner():
            return (owner.eligible() and owner.manual_until()==loan['until'] and not owner.associated()
                    and not owner.clients() and not owner.offline() and owner.wifi_allowed() and owner.ap_active())
    import station_window as station
    with station.locked() as state:
        return (state.get('lease')==loan['until'] and state.get('peer_window_until')==loan['until']
                and not state.get('manual') and not state.get('channel_txn') and not station.associated())


def _choice(agent, local, offer):
    rows = agent.network.visible(rescan=False)
    row = next((row for row in rows if row.get('ssid') == offer['ssid']
                and row.get('bssid', '').lower() == offer['bssid'] and row.get('freq') == offer['freq']
                and type(row.get('channel')) is int and row['channel'] > 0), None)
    if row is None:
        return None
    import station_window as station
    observed=(time.clock_gettime(time.CLOCK_BOOTTIME) if hasattr(time,'CLOCK_BOOTTIME') else time.monotonic())
    try:fresh=station.select_bss(station.bss_rows(),offer['ssid'],offer['bssid'],offer['freq'],observed)
    except (RuntimeError,ValueError,OSError):return None
    if not fresh or fresh[2]!=offer['freq']:
        return None
    return dict(row, kind='direct', parent=None, peer_router_offer=uuid.uuid4().hex)


def _cleanup(agent):
    import network
    owned=set(getattr(agent,'peer_router_profiles',set()))
    # NM RAM connections can outlive a restarted worker.  Recover only our
    # exact private identities, never a saved router or a central profile.
    listing=network.run('nmcli','-t','-f','UUID,TYPE,NAME','connection','show',check=False)
    for line in listing.splitlines()[:256]:
        parts=line.split(':')
        if (len(parts)==3 and parts[1]=='802-11-wireless'
                and re.fullmatch(r'[a-f0-9-]{36}',parts[0])
                and re.fullmatch(r'BMI30-peer-router-[a-f0-9]{32}',parts[2])):
            owned.add(parts[0])
    agent.peer_router_profiles=owned
    for ident in list(owned):
        if agent.network.active(agent.network.sta) != ident:
            try:
                network.run('nmcli', 'connection', 'delete', 'uuid', ident, check=False)
            finally:
                agent.peer_router_profiles.discard(ident)


class SourceMetadataPending(RuntimeError):
    """A newer signed route is waiting for its full router observation."""


def _source_state(agent,offer):
    try:
        with agent.lock:
            record=agent.records.records[offer['source']]
            age=agent.records.ages()[offer['source']]
        node=agent.protocol.verify(record)
        if not (type(age) in (int,float) and 0<=age<30 and node.get('id')==offer['source']
                and node.get('boot')==offer['source_boot'] and node.get('path')==[offer['source']]
                and not node.get('parent') and isinstance(node.get('internet'),dict)
                and node['internet'].get('ok') is True):
            return 'invalid'
        if node.get('kind') == 'wan-route-v1':
            # A higher sequence can briefly replace a full source record. This
            # signed projection can revoke an offer, but cannot confirm the BSS.
            return 'pending'
        if node.get('uplink')=='wifi' and all(node.get(k)==offer.get(k) for k in ('ssid','bssid','freq')):
            return 'confirmed'
    except (ValueError,TypeError,KeyError):
        pass
    return 'invalid'


def _source_current(agent, offer):
    return _source_state(agent, offer) == 'confirmed'


def _known_peer_ap(agent, local):
    """A fresh, signed peer AP record also identifies a renamed service link."""
    bssid = str(local.get('bssid') or '').lower()
    if not BSSID.fullmatch(bssid):
        return False
    with agent.lock:
        records = list(agent.records.records.items())
        ages = agent.records.ages()
    for ident, record in records:
        age = ages.get(ident)
        if ident == agent.config['id'] or type(age) not in (int,float) or not 0 <= age < 30:
            continue
        try:
            node = agent.protocol.verify(record)
            ap = node.get('ap', {})
            if (node.get('id') == ident and str(ap.get('bssid') or '').lower() == bssid
                    and ap.get('ssid') == local.get('ssid')):
                return True
        except (ValueError,TypeError,KeyError):
            continue
    return False


def _retry_key(offer):
    # A fresh reply after an explicit Forget can retry an earlier failure.
    # Later writes to unrelated settings must not reset that cooldown.
    return offer['ssid'], offer['bssid'], offer.get('access_revision') is not None


def _ranked_offers(agent, now, tried):
    with agent.lock:
        offers = list(getattr(agent, 'peer_router_offers', {}).values())
    retries = getattr(agent, 'peer_router_retries', {})
    eligible = []
    for offer in offers:
        state = _source_state(agent, offer)
        if offer['expires'] <= now or not _allowed_receipt(offer) or state == 'invalid':
            _discard(agent, offer)
        elif (state == 'confirmed' and offer['source'] not in tried and retries.get(_retry_key(offer),0) <= now
              and _permitted(agent,medium=offer.get('medium','wifi'),own_busy=True)):
            eligible.append(offer)
    if len(eligible) < 2:
        return eligible
    import policy
    rows = agent.network.visible(rescan=False)
    costs = {(row['ssid'],row['bssid'].lower(),row['freq']): policy.radio_cost(row['signal'],row['freq'])
             for row in rows if row.get('bssid') and row.get('freq') and type(row.get('signal')) in (int,float)}
    return sorted(eligible,key=lambda o:(costs.get((o['ssid'],o['bssid'],o['freq']),math.inf),o['source']))


def _online_upgrade(agent, local, now):
    """Apply the usual routing stability rules to fresh direct-router candidates."""
    signal = local.get('signal')
    if type(signal) not in (int,float) or not 0 <= signal <= 100 or not local.get('freq'):
        return None
    import policy
    previous = getattr(agent,'peer_router_observation',None)
    if previous and previous[0] is local:
        return None              # Both calls from one routing tick see the same observation.
    agent.peer_router_observation = local, now
    shared = getattr(agent,'decision',None)
    decision = getattr(agent,'peer_router_decision',None)
    if decision is None:
        decision = policy.Decision(getattr(shared,'dwell',300), getattr(shared,'confirmations',3))
        agent.peer_router_decision = decision
    if previous and (now - previous[1] > TTL or previous[0].get('bssid') != local.get('bssid')):
        decision.pending, decision.count = None, 0
    decision.last_switch = max(decision.last_switch, getattr(shared,'last_switch',-decision.dwell))
    wan = policy.internet_cost(local['internet'])
    current = policy.radio_cost(signal,local['freq']) + wan
    rows = []
    for offer in _ranked_offers(agent,now,set()):
        row = _choice(agent,local,offer)
        if not row or row.get('signal',0) < 20 or row['bssid'] == local.get('bssid'):
            continue
        cost = policy.radio_cost(row['signal'],row['freq']) + wan
        if current - cost >= max(18,current * .25):
            rows.append(dict(row,cost=cost,offer=offer))
    rows.sort(key=lambda c:(c['cost'],c['bssid']))
    winner = decision.choose(dict(local,cost=current), rows, now)
    return winner['offer'] if winner else None


def promote(agent, local):
    """Try the best available authenticated direct router before the relay fallback."""
    now = time.monotonic()
    _cleanup(agent)
    with agent.lock:
        offers = getattr(agent, 'peer_router_offers', {})
        for key in [source for source, value in offers.items() if value['expires'] <= now]:
            del offers[key]
        if not offers:
            return False
    parent = _parent(agent, local, now)
    healthy = local.get('internet',{}).get('ok') is True
    if healthy and local.get('uplink') == 'ethernet':
        return False
    if (now < getattr(agent,'hold_until',0) or not _idle(agent,local,None)
            or not local.get('ap',{}).get('ssid') or local['ap'].get('available',True) is not True):
        return False
    if healthy and not parent:
        if not local.get('ssid') or not agent.network.station_matches(local):
            return False
        if not _known_peer_ap(agent,local):
            better = _online_upgrade(agent,local,now)
            return bool(better and _attempt_offer(agent,local,parent,better,now,set()))
    tried = set()
    while len(tried) < 32:
        ranked = _ranked_offers(agent,time.monotonic(),tried)
        if not ranked:
            return False
        offer = ranked[0]
        if _attempt_offer(agent,local,parent,offer,now,tried):
            return True
        tried.add(offer['source'])
    return False


def _already_on_router(adapter, local, offer):
    # A failed Internet check can coexist with a working association and DHCP
    # route. A different NM profile for this same BSS would drop both links.
    return (bool(local.get('gateway')) and local.get('ssid') == offer['ssid']
            and local.get('bssid') == offer['bssid'] and adapter.station_matches(local))


def _attempt_offer(agent, local, parent, offer, now, tried):
    medium = offer.get('medium', 'wifi')
    if _already_on_router(agent.network, local, offer):
        return False
    choice = _choice(agent, local, offer)
    try:
        token = _claim()
    except OSError:
        return False
    old_parent=dict(parent) if parent else None
    attempted=False;success=False;loan=None;waiting_for_source=False
    stage='activation'
    try:
        if (not _holds(token) or not _idle(agent, local, medium, own_busy=True)
                or _parent(agent, local, time.monotonic()) != parent):
            return False
        loan=_lend(agent,local,token,medium)
        if not _source_current(agent,offer):
            return False
        if not local.get('bssid'):
            import network
            code=network.nm_fields('device',agent.network.sta,['GENERAL.STATE']).get('GENERAL.STATE','').split(' ',1)[0]
            if code not in ('10','20','30') or agent.network.snapshot().get('bssid'):
                return False
        if choice is None:
            if now<getattr(agent,'peer_router_scan_retry',0):return False
            agent.peer_router_scan_retry=now+30
            # The direct loan precedes this scan. A parked STA must refresh
            # the offered router before the later peer-bootstrap scan can
            # claim the same radio and associate to a relay first.
            agent.network.visible(rescan=True)
            for attempt in range(8):
                if (not _holds(token) or not _permitted(agent,own_busy=True,medium=medium)
                        or not _source_current(agent,offer)):
                    return False
                if not local.get('bssid'):
                    code=network.nm_fields('device',agent.network.sta,['GENERAL.STATE']).get('GENERAL.STATE','').split(' ',1)[0]
                    if code not in ('10','20','30') or agent.network.snapshot().get('bssid'):return False
                choice=_choice(agent,local,offer)
                if choice is not None:break
                if attempt<7:time.sleep(.25)
            if choice is None:return False
            ranked = _ranked_offers(agent,time.monotonic(),tried)
            if not ranked or ranked[0] is not offer:
                return False
        if not _holds(token) or not _loan_idle(agent,local,loan,medium):return False
        # NM may have recovered the station while the candidate was scanned.
        if _already_on_router(agent.network, agent.network.snapshot(), offer):
            return False
        with agent.lock:
            if agent.switching:
                return False
            agent.switching = True
        attempted = True
        secret = {key:offer[key] for key in ('ssid', 'psk', 'security')}
        context = dict(token=choice['peer_router_offer'], expires=offer['expires'], offer=offer,
                       choice=choice, secret=secret, uuid=str(uuid.uuid4()), agent=agent, busy_token=token,
                       ap_uuid=local['ap_uuid'],ap_freq=agent.network.current_ap_frequency())
        agent.network._peer_router_activation = context
        def verify(_gateway):
            nonlocal stage
            stage='link-verification'
            current = agent.network.snapshot()
            if (not _holds(token) or not _allowed_receipt(offer) or not _permitted(agent,own_busy=True,medium=medium)
                    or current.get('ssid') != choice['ssid']
                    or current.get('bssid') != choice['bssid'] or not agent.network.station_matches(current)
                    or current.get('ap_uuid') != local.get('ap_uuid') or agent.network.current_ap_frequency()!=choice['freq']):
                raise RuntimeError('Router handoff lost ownership')
            stage='after-link-verification'
        health = agent.network.activate(choice, secret, verify)
        verify(None)
        if not health.get('ok'):
            stage='wan'
            raise RuntimeError('Router WAN validation failed')
        agent.peer_parent = None
        success = True
    except SourceMetadataPending:
        waiting_for_source = True
        agent.peer_parent = old_parent
    except Exception:
        agent.peer_parent = old_parent
    finally:
        agent.network.__dict__.pop('_peer_router_activation', None)
        with agent.lock:
            if attempted:
                agent.switching = False
            if attempted and not waiting_for_source:
                _discard(agent,offer)
                completed = time.monotonic()
                key = _retry_key(offer)
                retries = {k:t for k,t in getattr(agent,'peer_router_retries',{}).items()
                           if t > completed and k[:2] != key[:2]}
                if not success:
                    retries[key] = completed + RETRY
                agent.peer_router_retries = retries
                for decision in (getattr(agent,'decision',None),getattr(agent,'peer_router_decision',None)):
                    if callable(getattr(decision,'completed',None)):
                        decision.completed(choice,completed,success)
                agent.history = (agent.history + [dict(at=time.time(),kind='peer-router',source=offer['source'],
                                      parent=old_parent['peer'] if old_parent else None,ok=success,
                                      **({} if success else {'stage':stage}))])[-30:]
        try:_release_loan(loan)
        finally:
            _release(token)
            _cleanup(agent)
    return attempted and not waiting_for_source


def memory_profile(adapter, choice, secret):
    """Create only a RAM NM profile, never a keyfile or password argv.

    AddConnection2 flags 0x2|0x20 = in-memory + blocked autoconnect.
    https://www.networkmanager.dev/docs/api/latest/gdbus-org.freedesktop.NetworkManager.Settings.html
    """
    import radio_access_policy
    context = getattr(adapter, '_peer_router_activation', None)
    if (not context or context['token'] != choice.get('peer_router_offer') or context['secret'] is not secret
            or not _allowed_receipt(context['offer'])
            or time.monotonic() >= context['expires'] or not radio_access_policy.enabled() or not _holds(context['busy_token'])
            or not _permitted(context['agent'],own_busy=True,medium=context['offer'].get('medium','wifi'))
            or adapter.active(adapter.ap)!=context['ap_uuid'] or adapter.current_ap_frequency()!=context['ap_freq']):
        raise RuntimeError('Router offer is no longer authorized')
    source_state = _source_state(context['agent'], context['offer'])
    if source_state == 'pending':
        raise SourceMetadataPending('Full router observation pending')
    if source_state != 'confirmed':
        raise RuntimeError('Router offer is no longer authorized')
    import dbus
    settings = dbus.Dictionary({
        'connection': dbus.Dictionary({'id':'BMI30-peer-router-'+context['token'], 'uuid':context['uuid'],
            'type':'802-11-wireless', 'interface-name':adapter.sta, 'autoconnect':False}, signature='sv'),
        '802-11-wireless': dbus.Dictionary({'mode':'infrastructure', 'ssid':dbus.ByteArray(choice['ssid'].encode()),
            'bssid':dbus.ByteArray(bytes.fromhex(choice['bssid'].replace(':',''))),
            'band':'a' if choice['freq']>=4900 else 'bg', 'powersave':dbus.UInt32(2)}, signature='sv'),
        '802-11-wireless-security': dbus.Dictionary({'key-mgmt':secret['security'], 'psk':secret['psk']}, signature='sv'),
        'ipv4': dbus.Dictionary({'method':'auto', 'route-metric':dbus.UInt32(600)}, signature='sv'),
        'ipv6': dbus.Dictionary({'method':'disabled'}, signature='sv')}, signature='sa{sv}')
    bus = dbus.SystemBus()
    manager = dbus.Interface(bus.get_object('org.freedesktop.NetworkManager','/org/freedesktop/NetworkManager/Settings'),
                             'org.freedesktop.NetworkManager.Settings')
    manager.AddConnection2(settings, dbus.UInt32(0x2|0x20), dbus.Dictionary({},signature='sv'), timeout=8)
    agent = context['agent']
    agent.peer_router_profiles = getattr(agent, 'peer_router_profiles', set()) | {context['uuid']}
    return context['uuid']


def private_profile(adapter, ident):
    """Keep ephemeral offers outside every generic credential/cache writer."""
    if not ident:
        return False
    import network
    fields = network.nm_fields('connection', ident, ['connection.id'])
    return bool(re.fullmatch(r'BMI30-peer-router-[a-f0-9]{32}', fields.get('connection.id', '')))


def render_service(source):
    if hashlib.sha256(source).hexdigest() not in SERVICE_PARENTS:
        raise ValueError('Unrecognized service owner for router offer')
    result = source
    def rewrite(name, transform):
        nonlocal result
        tree=ast.parse(result)
        owner=next(node for node in tree.body if isinstance(node,ast.ClassDef) and node.name=='Agent')
        method=next(node for node in owner.body if isinstance(node,ast.FunctionDef) and node.name==name)
        start,end=method.lineno,method.end_lineno
        transform(method)
        ast.fix_missing_locations(method)
        lines=result.decode().splitlines(keepends=True)
        lines[start-1:end]=[''.join('    '+line+'\n' for line in ast.unparse(method).splitlines())]
        result=''.join(lines).encode()
    def exchange(method):
        returns=[node for node in ast.walk(method) if isinstance(node,ast.Return) and isinstance(node.value,ast.Dict)]
        if len(returns)!=1:raise ValueError('Unknown exchange reply contract')
        returns[0].value=ast.Call(func=ast.Attribute(value=ast.Name(id='peer_router_offer',ctx=ast.Load()),attr='respond',ctx=ast.Load()),
            args=[ast.Name(id='self',ctx=ast.Load()),ast.Name(id='incoming',ctx=ast.Load()),returns[0].value],keywords=[])
    def contact(method):
        assignments=[node for node in ast.walk(method) if isinstance(node,ast.Assign) and isinstance(node.value,ast.Dict)
                     and any(isinstance(target,ast.Name) and target.id=='body' for target in node.targets)]
        if len(assignments)!=1:raise ValueError('Unknown contact request contract')
        assignments[0].value.keys.append(ast.Constant(value='router_offer_request'))
        assignments[0].value.values.append(ast.parse('peer_router_offer.request(self,address,expected,request_id)',mode='eval').body)
    rewrite('exchange',exchange);rewrite('contact',contact)
    anchors = [
      (b'import wifi_peer_bootstrap as peer_bootstrap\n', b'import wifi_peer_bootstrap as peer_bootstrap\nimport peer_router_offer\n'),
      (b"            peer_bootstrap.ip_contact(self, sender['id'], address, sender, reply['record_ages'], elapsed)\n", b"            peer_bootstrap.ip_contact(self, sender['id'], address, sender, reply['record_ages'], elapsed)\n            peer_router_offer.receive(self,reply,body.get('router_offer_request'),address,elapsed)\n"),
      (b'        self.gossip()\n', b'        self.gossip()\n        if peer_router_offer.promote(self, local):\n            return\n'),
    ]
    for before, after in anchors:
        if result.count(before) != 1:
            raise ValueError('Unrecognized router offer service anchor')
        result = result.replace(before, after)
    probes=[b"        local['internet'] = network.probe(local['iface'])\n",b'        local["internet"] = network.probe(local["iface"])\n']
    probe=next((anchor for anchor in probes if result.count(anchor)==1),None)
    if probe is None:raise ValueError('Unknown early direct-router observation')
    result=result.replace(probe,probe+b'        if peer_router_offer.promote(self, local):\n            return\n')
    compile(result,'service.py','exec')
    return result


def render_network(source):
    digest=hashlib.sha256(source).hexdigest()
    if digest not in NETWORK_PARENTS:
        raise ValueError('Unrecognized radio-protected network owner')
    result = source
    # A future import must remain before ordinary imports.  The class boundary
    # is stable in all three verified adapters.
    marker = b'class Network:\n'
    if result.count(marker) != 1:
        raise ValueError('Unrecognized adapter class')
    layout='always' if digest=='d6b497a7360b2e32f4447ace0ba53fae411ff5231e6da2711c429a8a3aecc5c7' else 'stock'
    result = result.replace(marker,b'import peer_router_offer\n\n'+marker+('    _peer_router_layout = '+repr(layout)+'\n').encode())
    definitions = [b'    def profile(self, choice, secret, protected_ap_uuid=None):\n', b'    def profile(self, choice, secret):\n']
    definition = next((value for value in definitions if result.count(value)==1),None)
    if definition is None:
        raise ValueError('Unknown station profile method')
    result = result.replace(definition,definition+b"        if choice.get('peer_router_offer'):\n            return peer_router_offer.memory_profile(self,choice,secret)\n")
    result = result.replace(definition,definition+b"        if secret.get('uuid') and peer_router_offer.private_profile(self,secret['uuid']):\n            raise RuntimeError('Private router offers cannot become saved profiles')\n")
    # These are the two sources for profile_cache, own_secret and subsequent
    # generic profile writers.  Skip the RAM identity before reading its PSK.
    tree=ast.parse(result)
    owner=next(node for node in tree.body if isinstance(node,ast.ClassDef) and node.name=='Network')
    edits=[]
    for name in ('profiles','verified_profile'):
        method=next(node for node in owner.body if isinstance(node,ast.FunctionDef) and node.name==name)
        if name=='profiles':
            loop=next(node for node in method.body if isinstance(node,ast.For))
            assignment=loop.body[0]
            if not isinstance(assignment,ast.Assign) or not any(isinstance(n,ast.Name) and n.id=='ident' for n in ast.walk(assignment)):
                raise ValueError('Unknown profile enumeration contract')
            edits.append((assignment.end_lineno,"            if peer_router_offer.private_profile(self,ident):\n                continue\n"))
        else:
            assignment=next(node for node in method.body if isinstance(node,ast.Assign) and any(isinstance(n,ast.Name) and n.id=='ident' for n in node.targets))
            edits.append((assignment.end_lineno,"        if peer_router_offer.private_profile(self,ident):\n            return None\n"))
    lines=result.decode().splitlines(keepends=True)
    for line,addition in sorted(edits,reverse=True):
        lines[line:line]=[addition]
    result=''.join(lines).encode()
    before = b"        relay = choice.get('kind') == 'relay' and verify_peer is not None and commit and require_internet or service_link"
    after = b"        relay = (choice.get('kind') == 'relay' or bool(choice.get('peer_router_offer'))) and verify_peer is not None and commit and require_internet or service_link"
    if result.count(before)!=1:
        raise ValueError('Unknown same-channel handoff contract')
    result=result.replace(before,after)
    # A private offer may change the AP channel only inside this adapter's
    # existing two-device checkpoint. Both the change and restoration remain
    # temporary; the durable AP profile/UUID is not replaced.
    marker=b"        service_link = choice.get('kind') == 'service'\n"
    if result.count(marker)!=1:raise ValueError('Unknown private handoff boundary')
    result=result.replace(marker,marker+b"        private_router = bool(choice.get('peer_router_offer'))\n")
    reserve=b"        if keep_ap and not station_window.reserve_candidate(choice.get('freq')):"
    if reserve in result:
        result=result.replace(reserve,b"        if keep_ap and not private_router and not station_window.reserve_candidate(choice.get('freq')):")
    previous=b'        previous_channel = None\n'
    if result.count(previous)!=1:raise ValueError('Unknown AP channel checkpoint')
    result=result.replace(previous,b"        if private_router:\n            keep_ap = self.active(self.ap) == old['ap_uuid'] and self.current_ap_frequency() == choice['freq']\n"+previous)
    for before,after in [
      (b'        if service_link and not keep_ap:',b'        if (service_link or private_router) and not keep_ap:'),
      (b'if service_link else ()',b'if (service_link or private_router) else ()'),
      (b"        if relay and not keep_ap and old.get('bssid'):",b"        if relay and not keep_ap and (old.get('bssid') or private_router):")]:
        if result.count(before)!=1:raise ValueError('Unknown temporary AP channel contract')
        result=result.replace(before,after)
    wait=b'    def wait_restored(self, old):\n'
    if result.count(wait)!=1:
        raise ValueError('Unknown adapter rollback contract')
    result=result.replace(wait,wait+b"        import radio_access_policy\n        if not radio_access_policy.enabled():\n            return\n")
    compile(result,'network.py','exec')
    return result


def render_peer_bootstrap(source):
    digest=hashlib.sha256(source).hexdigest()
    if digest not in {PEER_PARENT, PEER_JOIN_PARENT}:
        raise ValueError('Unrecognized parent bootstrap')
    if digest==PEER_JOIN_PARENT:
        import peer_uplink_memory
        return peer_uplink_memory.render_peer_bootstrap(source)
    return source
