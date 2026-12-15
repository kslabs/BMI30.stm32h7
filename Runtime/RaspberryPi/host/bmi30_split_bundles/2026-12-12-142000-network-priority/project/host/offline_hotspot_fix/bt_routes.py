"""Extend the authenticated service probe without changing the RFCOMM message types."""


SERVICE = '''
import ipaddress
import re
import urllib.error
from freshness import Receipts


def _wan_projection(data):
    """Produce the only fields that may cross the Bluetooth routing boundary."""
    ident = data['id']
    if not isinstance(ident, str) or not ID.fullmatch(ident):
        raise ValueError('Invalid route identity')
    boot, seq = data['boot'], data['seq']
    if not isinstance(boot, str) or not 1 <= len(boot) <= 64 or type(seq) is not int or seq < 0:
        raise ValueError('Invalid route generation')
    ok = data['internet']['ok']
    path = data['path']
    if (type(ok) is not bool or not isinstance(path, list) or len(path) > 4
            or any(not isinstance(node, str) or not ID.fullmatch(node) for node in path)
            or len(path) != len(set(path)) or (path and (not ok or path[0] != ident))):
        raise ValueError('Invalid route path')
    cost = data['cost']
    if type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0:
        raise ValueError('Invalid route cost')
    ap = data['ap']
    public = {}
    if ap and ap.get('available', True) and ap.get('ssid') and ap.get('bssid'):
        ssid, bssid = ap['ssid'], ap['bssid']
        address = ipaddress.IPv4Interface(ap['address'])
        if (not isinstance(ssid, str) or not 1 <= len(ssid.encode()) <= 32
                or not isinstance(bssid, str) or not re.fullmatch(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}', bssid.lower())
                or not address.ip.is_private or address.ip.is_loopback or address.ip.is_multicast
                or address.ip in (address.network.network_address, address.network.broadcast_address)):
            raise ValueError('Invalid access point')
        public = {'ssid': ssid, 'bssid': bssid.lower(), 'address': str(address)}
    return {'kind': 'wan-route-v1', 'id': ident, 'boot': boot, 'seq': seq, 'internet': {'ok': ok},
            'path': list(path), 'parent': path[1] if len(path) > 1 else None, 'cost': cost, 'ap': public}


def _wan_publish(protocol, local):
    # Keep the original IP telemetry. Bind a small independently verifiable
    # route record to its origin, so other stations can forward it unchanged.
    try:
        hint = protocol.sign(_wan_projection(local))
    except (ValueError, KeyError, TypeError, AttributeError):
        return protocol.sign(local)
    return protocol.sign(dict(local, wan_route=hint))


def _wan_record(protocol, record):
    data = protocol.verify(record)
    if data != _wan_projection(data) or set(record) != {'data', 'version', 'mac'}:
        raise ValueError('Non-routing fields in route record')
    return data


class _WanRecords(Records):
    def merge(self, records, ages=None, transit=0):
        super().merge(records, ages, transit)
        # A compact update can precede its full IP telemetry at the same
        # sequence. Enrich the stored record without renewing its original TTL.
        for record in records:
            if not isinstance(record, dict):
                continue
            data = record.get('data')
            if not isinstance(data, dict) or not isinstance(data.get('id'), str):
                continue
            ident = data['id']
            previous = self.records.get(ident)
            if (previous and previous['data'].get('kind') == 'wan-route-v1'
                    and data.get('wan_route') == previous and self.receipts.fresh(ident)
                    and (data.get('boot'), data.get('seq')) == (previous['data']['boot'], previous['data']['seq'])):
                try:
                    self.protocol.verify(record)
                except (KeyError, ValueError, TypeError):
                    continue
                self.records[ident] = record


def _wan_probe(agent, session, token):
    body = {'kind': 'probe', 'token': token, 'wan_route_version': 1}
    now = time.monotonic()
    request = getattr(session, 'wan_request', None)
    if (not request or now - request[1] >= 4
            or now - getattr(session, 'wan_sent', -1000) < 4):
        return body
    with agent.lock:
        ages = agent.records.ages()
        own = agent.config['id']
        identities = sorted(set(ages) - {own, session.peer})
        if identities:
            offset = getattr(session, 'wan_offset', 0) % len(identities)
            identities = identities[offset:] + identities[:offset]
            session.wan_offset = offset + 7
        entries = []
        for ident in [own] + identities[:7]:
            outer = agent.records.records.get(ident)
            if not outer or ident not in ages:
                continue
            data = outer['data']
            hint = outer if data.get('kind') == 'wan-route-v1' else data.get('wan_route')
            if not hint:
                continue
            try:
                route = _wan_record(agent.protocol, hint)
                if (route['id'] != ident or (route['boot'], route['seq']) != (data.get('boot'), data.get('seq'))
                        or session.peer in route['path']):
                    continue
            except (KeyError, ValueError, TypeError, AttributeError):
                continue
            entries.append([hint, ages[ident]])
    session.wan_sent = now
    if entries:
        body['wan_routes'] = {'echo': request[0], 'entries': entries}
    return body


def _wan_receive(agent, session, body):
    if type(body.get('wan_route_version')) is not int or body['wan_route_version'] != 1:
        return
    session.wan_request = session.subscriber
    envelope = body.get('wan_routes')
    if not isinstance(envelope, dict):
        return
    entries = envelope.get('entries')
    if not isinstance(entries, list) or len(entries) > 8:
        return
    try:
        transit = agent.group.challenges.elapsed(envelope.get('echo'), 'group', session.peer, consume=False)
    except (ValueError, TypeError):
        return
    own = agent.config['id']
    with agent.lock:
        for entry in entries:
            try:
                record, carried_age = entry
                data = _wan_record(agent.protocol, record)
                if data['id'] == own or own in data['path']:
                    continue
                relative_age = age(carried_age)
                agent.records.merge([record], {data['id']: relative_age}, transit)
                if data['id'] == session.peer:
                    if not hasattr(session, 'wan_direct_receipts'):
                        session.wan_direct_receipts = Receipts(100, 1)
                    if session.wan_direct_receipts.put(record, relative_age + transit):
                        previous = getattr(session, 'wan_direct', (0,))
                        now = time.monotonic()
                        session.wan_direct = (previous[0] + 1, data['seq'], now, relative_age + transit)
            except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
                continue


def _wan_relay_secret(agent, choice):
    parent, ssid = choice['parent'], choice['ssid']
    learned = agent.secrets.get('ap:' + parent, {})
    if learned.get('ssid') == ssid and learned.get('origin') == parent and learned.get('psk'):
        return learned
    for peer in agent.config.get('peers', []):
        if peer.get('id') == parent and peer.get('ap_ssid') == ssid and peer.get('psk'):
            return {'ssid': ssid, 'security': 'wpa-psk', 'psk': peer['psk']}
    raise RuntimeError('No locally authorized access point credential for this peer')


def _wan_reserve(agent, parent):
    # The previously observed address may have disappeared together with the
    # old LAN. A reachable peer's rejection remains binding.
    with agent.lock:
        matches = [(seen, address) for (ident, address), seen in agent.peers.items() if ident == parent]
    if matches:
        try:
            reply = agent.contact(max(matches)[1], parent, reserve=True)
        except urllib.error.HTTPError:
            raise
        except OSError:
            return
        if not reply['reserved']:
            raise RuntimeError('Parent is changing its route')
'''


def _once(source, old, new):
    if source.count(old) != 1:
        raise ValueError('Unrecognized network route integration point: ' + old[:75])
    return source.replace(old, new)


def patch(bluetooth_bytes, service_bytes):
    bluetooth = bluetooth_bytes.decode()
    service = service_bytes.decode()
    bluetooth = _once(bluetooth, '            self.subscriber = (token, time.monotonic())',
                      '            self.subscriber = (token, time.monotonic())\n'
                      '            self.agent.wan_receive(self, body)')
    bluetooth = _once(bluetooth, "self.send({'kind': 'probe', 'token': token})",
                      'self.send(self.agent.wan_probe(self, token))')
    bluetooth = _once(bluetooth, '    def enqueue(self, body):',
                      "    def wan_status(self):\n"
                      "        sample = getattr(self, 'wan_direct', None)\n"
                      "        if sample is None:\n"
                      "            return {'wan_route_count': 0, 'wan_route_seq': None, 'wan_route_age_s': None}\n"
                      "        count, seq, received, carried_age = sample\n"
                      "        return {'wan_route_count': count, 'wan_route_seq': seq,\n"
                      "                'wan_route_age_s': round(carried_age + time.monotonic() - received, 2)}\n\n"
                      "    def enqueue(self, body):")
    bluetooth = _once(bluetooth, "{'id': s.peer, 'address': s.address} for s in self.links.values()",
                      "{'id': s.peer, 'address': s.address, **s.wan_status()} for s in self.links.values()")
    service = _once(service, 'class Agent:\n', SERVICE + '\n\nclass Agent:\n'
                    '    wan_probe = _wan_probe\n    wan_receive = _wan_receive\n')
    service = _once(service, 'self.records = Records(self.protocol)', 'self.records = _WanRecords(self.protocol)')
    service = _once(service, '            record = self.protocol.sign(local)',
                    '            record = _wan_publish(self.protocol, local)')
    marker = '                secret = self.secrets['
    start = service.index(marker, service.index('    def execute(self, choice):'))
    end = service.index('                def verify(gateway):', start)
    original = service[start:end]
    if ('ap:' not in original.splitlines()[0] or 'reserve=True' not in original
            or original.count('self.contact') != 1 or 'Parent is changing its route' not in original):
        raise ValueError('Unrecognized preliminary route reservation')
    service = _once(service, original, '                secret = _wan_relay_secret(self, choice)\n'
                    '                _wan_reserve(self, parent)\n')
    # The existing callback authenticates the newly assigned gateway after
    # association, requires a valid fresh path and reserve, and runs before commit.
    callback = service[service.index('                def verify(gateway):', start):
                       service.index('                health = self.network.activate(choice, secret, verify)', start)]
    if ('self.contact(gateway, parent, reserve=True)' not in callback or 'policy.valid_path' not in callback
            or 'reserved' not in callback):
        raise ValueError('Missing post-association gateway check')
    return bluetooth.encode(), service.encode()
