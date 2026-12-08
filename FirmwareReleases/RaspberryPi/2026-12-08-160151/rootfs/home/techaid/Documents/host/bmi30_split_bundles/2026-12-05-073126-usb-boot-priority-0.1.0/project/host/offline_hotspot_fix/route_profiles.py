"""Adapt supported NetworkManager images to bind verified router profiles to the live STA."""
import hashlib


LEGACY = {
    ('487b19b820d6994ad3f6d34ea97d5b3dff3800524c1cdaee15d14dde87706b95',
     '8e3aad85681c022f35a81f1361956991e3fcab0f47e24eda6d0fd9f5da3dbeb4'),
    ('59df2960b267deaa21abeb85098c146ac929eaf612b9d56efc911790260fff73',
     '03da5c3f43d3eaca48196a3ae0df1480a28e7e869e49e5fc557c663214e73f11'),
}
GENERIC = {
    ('6b9a0ef7ea855cd5cbee4764a823a1830cf31b1bfaeb1d1548afa520b931edc8',
     'a6611b5a155107a940e3300af8643bbe61c70f9698641822d33489981e03d449'),
    ('c1439b8528f6c2527394d10aa56aa18c23e306a5297e82a08ae9a42f7896dd06',
     'b840d6231808006ef82901b5defe4b9ef983bbd2eae4204d20a68ee3c0c4ea7d'),
    ('6b9a0ef7ea855cd5cbee4764a823a1830cf31b1bfaeb1d1548afa520b931edc8',
     '6ea14771b5e223ae41b50ff26ccad8e68beffd890f5b512ab42a01384bbca46a'),
}


def once(text, before, after):
    if text.count(before) != 1:
        raise ValueError('Unrecognized router profile source anchor')
    return text.replace(before, after)


LIVE_METHODS = r'''    def station_matches(self, local):
        ident = local.get('station_uuid')
        bssid = local.get('bssid', '')
        if not (local.get('uplink') == 'wifi' and local.get('iface') == self.sta
                and re.fullmatch(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', ident or '')
                and re.fullmatch(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}', bssid)):
            return False
        link = run('iw', 'dev', self.sta, 'link', check=False)
        address = re.search(r'^Connected to ([0-9a-fA-F:]+) ', link)
        ssid = re.search(r'^\s*SSID: (.*)$', link, re.M)
        return bool(address and address[1].lower() == bssid and ssid
                    and ssid[1] == local.get('ssid') and self.active(self.sta) == ident)

    def verified_profile(self, local):
        if (not local.get('internet', {}).get('ok') or local.get('path') != [local.get('id')]
                or not self.station_matches(local)):
            return None
        ident = local['station_uuid']
        fields = nm_fields('connection', ident, ['connection.id', 'connection.uuid',
            '802-11-wireless.mode', '802-11-wireless.ssid', '802-11-wireless-security.key-mgmt',
            '802-11-wireless-security.psk'], secrets=True)
        name = fields.get('connection.id', '')
        ssid = fields.get('802-11-wireless.ssid', '')
        security = fields.get('802-11-wireless-security.key-mgmt', '')
        psk = fields.get('802-11-wireless-security.psk', '')
        if (not name or fields.get('connection.uuid') != ident or fields.get('802-11-wireless.mode') != 'infrastructure'
                or not ssid or ssid != local['ssid'] or ssid.upper().startswith('BMI30')
                or security not in ('wpa-psk', 'sae') or not 8 <= len(psk) <= 64
                or PROFILE_EXCLUDED or not self.station_matches(local)):
            return None
        return dict(uuid=ident, ssid=ssid, security=security, psk=psk)

'''

ROUTER_SECRET = '''    def router_secret(self, ssid):
        saved = self.profile_cache.get(ssid)
        confirmed = getattr(self, '_verified_router', None)
        if confirmed and confirmed['ssid'] == ssid and self.network.station_matches(self.local or {}):
            return confirmed
        # A previously confirmed peer can supply the updated key for this exact
        # SSID even when a stale local copy remains configured.
        shared = self.secrets.get('wifi:' + ssid)
        if shared and shared.get('ssid') == ssid and SHARED_ALLOWED:
            return shared
        if saved:
            return saved
        raise RuntimeError('Router credentials are unavailable')

'''

SELF_FILTER = '''    def merge_peer_records(self, records, ages=None, transit=0):
        peers = [r for r in records if isinstance(r, dict) and isinstance(r.get('data'), dict)
                 and r['data'].get('id') != self.config['id']]
        self.records.merge(peers, ages, transit)

'''


def patch(service_bytes, network_bytes):
    pair = tuple(hashlib.sha256(data).hexdigest() for data in (service_bytes, network_bytes))
    if pair not in LEGACY | GENERIC:
        raise ValueError('Unsupported network service and adapter pair')
    legacy = pair in LEGACY
    service, network = (data.decode('utf-8') for data in (service_bytes, network_bytes))
    excluded = "name.startswith('bmi30-net-')" if legacy else "central_wifi_runtime.central_profile(name)"
    methods = LIVE_METHODS.replace('PROFILE_EXCLUDED', excluded)
    network = once(network, '    def profiles(self):', methods + '    def profiles(self):')
    router_secret = ROUTER_SECRET.replace(' and SHARED_ALLOWED', '' if legacy else
                                         " and self.credential_policy.accept('wifi:' + ssid)")
    if legacy:
        service = once(service, '    def exchange(self, incoming, source, transit=0):',
                       SELF_FILTER + '    def exchange(self, incoming, source, transit=0):')
        for arg in ('[incoming["self"]]', 'reply.get("records",'):
            service = once(service, 'self.records.merge(' + arg, 'self.merge_peer_records(' + arg)
        service = once(service, '    def execute(self, choice):', router_secret + '    def execute(self, choice):')
        service = once(service, 'self.profile_cache.get(choice["ssid"]) or self.secrets["wifi:" + choice["ssid"]]',
                       'self.router_secret(choice["ssid"])')
        network = once(network, '        result = {}\n        names = [', '        result = {}\n        ranks = {}\n        active = self.active(self.sta)\n        names = [')
        network = once(network, '"802-11-wireless-security.key-mgmt", "802-11-wireless-security.psk"]',
                       '"802-11-wireless-security.key-mgmt", "802-11-wireless-security.psk", "connection.autoconnect-priority"]')
        network = once(network, '            if 8 <= len(psk) <= 64:\n                result[ssid]',
                       '''            if 8 <= len(psk) <= 64:
                try:
                    priority = int(p.get('connection.autoconnect-priority', '0'))
                except ValueError:
                    priority = 0
                rank = (ident == active, priority, ident)
                if ssid in ranks and rank <= ranks[ssid]:
                    continue
                ranks[ssid] = rank
                result[ssid]''')
        cache = 'if now - self.last_profiles > 60 or not self.profile_cache:'
        service = once(service, cache, "if now - self.last_profiles > 60 or not self.profile_cache or getattr(self, 'profile_station_uuid', None) != local['station_uuid']:")
        service = once(service, '            self.last_profiles = now', "            self.last_profiles = now\n            self.profile_station_uuid = local['station_uuid']")
    else:
        start = service.index('    def router_secret(self, ssid):')
        end = service.index('    def execute(self, choice):', start)
        service = service[:start] + router_secret + service[end:]
    start = service.index('            if local[', service.index('self.own_secret(', service.index('    def tick(self):')))
    end = service.index('        self.publish(local)', start)
    if service[start:end].count('self.own_secret(') != 1:
        raise ValueError('Unexpected Wi-Fi publication in routing tick')
    publication = '''            self._verified_router = None
            if PROFILE_ALLOWED and not access_policy.forgotten(local['ssid']):
                confirmed = self.network.verified_profile(local)
                if confirmed:
                    self._verified_router = confirmed
                    self.own_secret('wifi:' + confirmed['ssid'], confirmed)
'''
    publication = publication.replace('PROFILE_ALLOWED and ', '' if legacy else
                                      "self.credential_policy.accept('wifi:' + local['ssid']) and ")
    service = service[:start] + publication + service[end:]
    network = once(network, '            if commit:\n                checkpoint.commit()', '''            if require_internet and (current.get('station_uuid') != ident
                    or current.get('ssid') != choice['ssid'] or not self.station_matches(current)):
                raise RuntimeError('Selected Wi-Fi link changed during verification')
            if commit:
                checkpoint.commit()''')
    for data, name in ((service, 'service.py'), (network, 'network.py')):
        compile(data, name, 'exec')
    return service.encode(), network.encode()
