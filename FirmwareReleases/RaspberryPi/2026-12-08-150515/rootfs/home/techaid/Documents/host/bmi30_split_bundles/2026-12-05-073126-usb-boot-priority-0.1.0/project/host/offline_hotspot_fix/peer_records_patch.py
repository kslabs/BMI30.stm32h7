"""Keep full station scans local and bound the radio summary in signed fleet records."""


_SUMMARY = b'''def _peer_radio_summary(rows):
    # The remote network page displays BMI30 SSID, signal and frequency.
    # Keep one observation per SSID/frequency and at most one site's 32 radios.
    strongest = {}
    for row in rows:
        ssid = row.get('ssid')
        signal, freq = row.get('signal'), row.get('freq')
        if (not isinstance(ssid, str) or not ssid.startswith('BMI30') or len(ssid.encode()) > 32
                or type(signal) is not int or not 0 <= signal <= 100
                or type(freq) is not int or not 0 < freq < 100000):
            continue
        key = ssid, freq
        if signal > strongest.get(key, -1):
            strongest[key] = signal
    order = sorted(strongest, key=lambda key: (-strongest[key], key))
    return [dict(ssid=ssid, freq=freq, signal=strongest[ssid, freq]) for ssid, freq in order[:32]]


'''


def patch_service(service: bytes) -> bytes:
    definition = b'def _wan_publish(protocol, local):\n'
    call = b'            record = _wan_publish(self.protocol, local)\n'
    if service.count(definition) != 1 or service.count(call) != 1 or b'def _peer_radio_summary(' in service:
        raise ValueError('Unrecognized service record publisher')
    service = service.replace(definition, _SUMMARY + definition)
    return service.replace(call, b'''            advertised = dict(local, visible=_peer_radio_summary(local.get('visible', ())))
            record = _wan_publish(self.protocol, advertised)
''')
