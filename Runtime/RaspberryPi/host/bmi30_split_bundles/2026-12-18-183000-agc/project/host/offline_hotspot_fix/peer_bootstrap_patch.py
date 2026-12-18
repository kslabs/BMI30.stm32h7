"""Extend the three exact 123500 field adapters with enrolled offline IP discovery."""
import hashlib
import re


PARENTS = {
    ('0f17fb283976985c1b8dee74b9ed5fb8083ee6bc21bbbddfcf20cb77ee720cf7',
     '557c1b45b6bff518c1a963e765bb799d4ef526c44990e8a88e315de6c0a67989'),
    ('85ae36280a1c7b62010c93e84ff05f40e82609c36c113b58ff05d5fa8d958fd8',
     'c460f3679aae32595801bc7ab97f6561c40cffe22c868f62a3087bb4766f0548'),
    ('39c66031cf79d7ba7486f0b3f3584c9d0e604707399cf3b941f416f32ef28172',
     '54f687ce429dc1637a19337990bf2df2d213d1f6a4eec3fcf6ed1fee72810a52'),
}


def once(text, old, new):
    if text.count(old) != 1:
        raise ValueError('Unrecognized 123500 service bootstrap anchor')
    return text.replace(old, new)


def patch(service: bytes, network: bytes):
    if tuple(hashlib.sha256(data).hexdigest() for data in (service, network)) not in PARENTS:
        raise ValueError('Unknown peer bootstrap source pairing')
    s, n = service.decode(), network.decode()
    s = once(s, 'class Agent:', 'import wifi_peer_bootstrap as peer_bootstrap\n\nclass Agent:')
    start = s.index('    def contact(')
    end = s.index('    def rpc(', start)
    contact = once(s[start:end], '            return reply', "            peer_bootstrap.ip_contact(self, sender['id'], address, sender, reply['record_ages'], elapsed)\n            return reply")
    s = s[:start] + contact + s[end:]
    publish = '    def publish(self, local):\n'
    s = once(s, publish, publish + '        peer_bootstrap.advertise_path(self, local)\n')
    s = once(s, 'list(targets)[:128]', 'peer_bootstrap.gossip_targets(self, targets)')
    station = 'station_window' if 'peer_bssids = uplink_radio.peer_window' in s else 'None'
    row, = re.findall(r"(?m)^        local\[[^\n]+?\] = self\.network\.visible\(rescan=rescan[^\n]+$", s)
    s = once(s, row, row + "\n        bootstrap_visible = local['visible']")
    s = once(s, '        self.gossip()\n', '        self.gossip()\n'
             + f'        if peer_bootstrap.scan_window(self, local, time.monotonic(), {station}):\n'
             + '            bootstrap_visible = self.network.visible(rescan=True)\n')
    # Keep normal router and validated relay choices ahead of offline bootstrap.
    # The legacy one-shot visit restored the STA even after successful authentication.
    s = once(s, '            self.visit_peer(local)', '            peer_bootstrap.attempt(self, local, bootstrap_visible, _wan_relay_secret)')

    start = n.index('    def activate(self, choice, secret,')
    end = n.index('    def wait_restored(self, old):', start)
    body = n[start:end]
    original = "        relay = choice.get('kind') == 'relay' and verify_peer is not None and commit and require_internet"
    setup = """        import wifi_peer_bootstrap as peer_bootstrap
        service_link = choice.get('kind') == 'service'
        if service_link:
            import access_policy
            if (not commit or verify_peer is None or require_internet is not False
                    or not old.get('ap', {}).get('ssid') or old.get('ap_uuid') in ('', '--', None)
                    or old.get('clients') or 'Station ' in run('iw', 'dev', self.ap, 'station', 'dump')
                    or self.remote_desktop_active() or access_policy.offline_mode() or access_policy.maintenance()
                    or self.permissions().get('wifi', True) is not True):
                raise RuntimeError('Hotspot is busy or peer connection is disabled')
"""
    body = once(body, original, setup + original + ' or service_link')
    if station != 'None':
        anchor = '        keep_ap = station_window.standalone(old)\n'
        body = once(body, anchor, anchor + """        if keep_ap and service_link:
            return peer_bootstrap.standalone_connect(self, old, choice, secret, verify_peer)
""")
    else:
        anchor = '        keep_ap = same_channel_relay'
        body = once(body, anchor, """        if service_link and not old.get('bssid'):
            peer_bootstrap.check_always_window(choice)
""" + anchor + """ or bool(service_link and self.active(self.ap) == old['ap_uuid']
                and self.current_ap_frequency() == choice['freq'])""")
    verify = '            if verify_peer:\n                verify_peer(current["gateway"])'
    body = once(body, verify, """            if service_link:
                peer_bootstrap.check_link(self, choice, ident, old)
                require_internet = verify_peer(peer_bootstrap.station_gateway(self))
            elif verify_peer:
                verify_peer(current["gateway"])""")
    body = once(body, '            health = probe(self.sta)', "            health = probe(self.sta) if require_internet or not service_link else {'ok': False}")
    cp = '        checkpoint = Checkpoint((self.sta,) if keep_ap else (self.sta, self.ap))'
    body = once(body, cp, """        previous_channel = None
        if service_link and not keep_ap:
            previous_channel = peer_bootstrap.saved_ap_channel(self, old)
""" + cp)
    modify = 'run("nmcli", "con", "modify", "uuid", old["ap_uuid"], "wifi.band",'
    body = once(body, modify, 'run("nmcli", "con", "modify", *(("--temporary",) if service_link else ()), "uuid", old["ap_uuid"], "wifi.band",')
    rollback = '            if not finalized:\n                checkpoint.rollback()'
    body = once(body, rollback, """            if not finalized:
                try:
                    if previous_channel:
                        peer_bootstrap.restore_ap_channel(old, previous_channel)
                finally:
                    checkpoint.rollback()""")
    wait = '                self.wait_restored(old)\n            raise'
    body = once(body, wait, """                self.wait_restored(old)
                if previous_channel and self.current_ap_frequency() != previous_channel[2]:
                    raise RuntimeError('Hotspot channel did not return after peer rollback')
            raise""")
    body = once(body, '            if commit:\n', """            if service_link:
                peer_bootstrap.check_link(self, choice, ident, old)
            if commit:
""")
    n = n[:start] + body + n[end:]
    for data, name in ((n, 'network.py'), (s, 'service.py')):
        compile(data, name, 'exec')
    return s.encode(), n.encode()
