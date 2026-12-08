"""Preserve an active same-channel AP when the station moves to an authenticated relay."""
import hashlib


PRIMARY = {
    '4715c74cf4f3425aa1fd9c2aa418b19f0a54cc5e09127db6df841a2432133e28',
    '7b62115650ab90ad3785beb3448ebde42a18951dbf839a96f373bc4d20d17a42',
}
ALWAYS = '8fa457024eea9813e586f92fcf3e4208289c61dd7f031f2ac0edaaf2135d93ce'

METHODS = r'''    def current_ap_frequency(self):
        info = run('iw', 'dev', self.ap, 'info', check=False)
        if not re.search(r'^\s*type AP\s*$', info, re.M):
            return 0
        match = re.search(r'^\s*channel \d+ \((\d+) MHz\)', info, re.M)
        return int(match[1]) if match else 0

    def wait_for_relay_station(self, choice, ident):
        # Bringing up the AP on another channel can briefly disassociate the STA.
        # Two observations of the selected connection precede the usual full
        # snapshot, parent authentication and bound WAN probe.
        expected = dict(station_uuid=ident, iface=self.sta, uplink='wifi',
                        ssid=choice['ssid'], bssid=choice['bssid'].lower())
        deadline = time.monotonic() + 12
        seen = False
        while time.monotonic() < deadline:
            matches = self.station_matches(expected)
            if matches and seen:
                return
            seen = matches
            time.sleep(.5)
        raise RuntimeError('Selected relay station did not reassociate before the deadline')

'''

CHECK = '''        relay = choice.get('kind') == 'relay' and verify_peer is not None and commit and require_internet
        if relay and old.get('bssid') and (old.get('clients') or
                'Station ' in run('iw', 'dev', self.ap, 'station', 'dump')):
            raise RuntimeError('AP clients are using the radio')
        same_channel_relay = bool(relay and old.get('bssid') and old.get('ap', {}).get('ssid')
                and old.get('ap_uuid') not in ('', '--', None) and choice.get('freq', 0) > 0
                and old.get('freq') == choice['freq'] and self.current_ap_frequency() == choice['freq']
                and self.active(self.ap) == old['ap_uuid'] and self.station_matches(old))
'''


def once(source, old, new):
    if source.count(old) != 1:
        raise ValueError('Unrecognized relay handoff source anchor')
    return source.replace(old,new)


def patch(network: bytes) -> bytes:
    digest = hashlib.sha256(network).hexdigest()
    if digest not in PRIMARY and digest != ALWAYS:
        raise ValueError('Unsupported installed network adapter for relay handoff')
    text = network.decode()
    start = text.index('    def activate(self, choice, secret,')
    end = text.index('    def wait_restored(self, old):',start)
    body = text[start:end]
    original = '        old = self.snapshot()\n'
    body = once(body, original, original + CHECK)
    if digest in PRIMARY:
        reserve = "            raise RuntimeError('Standalone AP is busy or uses a different channel')\n"
        body = once(body, reserve, reserve + '        keep_ap = keep_ap or same_channel_relay\n')
    else:
        cp = '        checkpoint = Checkpoint((self.sta, self.ap))'
        body = once(body, cp, '        keep_ap = same_channel_relay\n        checkpoint = Checkpoint((self.sta,) if keep_ap else (self.sta, self.ap))')
        down = body.index('            run("nmcli", "--wait", "10", "con", "down"')
        up = body.index('            run("nmcli", "--wait", "35", "con", "up"',down)
        change = body.index('            run("nmcli", "con", "modify"',up)
        current = body.index('            current = self.snapshot()',change)
        def guarded(lines):
            return '            if not keep_ap:\n' + ''.join('    '+s for s in lines.splitlines(True))
        body = body[:down]+guarded(body[down:up])+body[up:change]+guarded(body[change:current])+body[current:]
    current = '            current = self.snapshot()\n'
    checks = '''            if relay and not keep_ap and old.get('bssid'):
                self.wait_for_relay_station(choice, ident)
''' + current + '''            if same_channel_relay and (current.get('ap_uuid') != old['ap_uuid']
                    or self.current_ap_frequency() != choice['freq']):
                raise RuntimeError('AP changed during station handoff')
'''
    body = once(body,current,checks)
    result=(text[:start]+METHODS+body+text[end:]).encode()
    compile(result,'network.py','exec')
    return result
