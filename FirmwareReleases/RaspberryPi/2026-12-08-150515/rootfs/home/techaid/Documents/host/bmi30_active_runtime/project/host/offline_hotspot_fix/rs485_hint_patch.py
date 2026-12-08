"""Extend the pinned USB owner with an optional low-priority discovery poll."""
from hashlib import sha256
import re


STREAM = 'project/host/usb_vendor/usb_stream.py'
PARENT_STREAM = 'aafe8faa0d04824e0374a784d7ed58b819a63b8d5fa117b8eb967700cbcc8945'


def patch_core(members):
    source = members[STREAM]
    if sha256(source).hexdigest() != PARENT_STREAM:
        raise ValueError('Unrecognized USB owner in 123500')
    start = b'        stop_event.wait(min(0.5, interval))\n'
    poll = b'                self.poll_rs485_sensors()\n'
    if source.count(start) != 1 or source.count(poll) != 1:
        raise ValueError('Missing USB owner sensor poll')
    source = source.replace(start, b'''        try:
            from .rs485_hint import OwnerHints
            network_hints = OwnerHints()
        except Exception:
            network_hints = None
''' + start)
    source = source.replace(poll, poll + b'''                if network_hints is not None:
                    network_hints.step(self)
''')
    compile(source, STREAM, 'exec')
    members[STREAM] = source


def patch_status(service, network):
    """Expose the actual AP radio state and Wi-Fi service policy for the USB owner."""
    send = re.compile(rb'(?m)^            network\.atomic\((["\'])/run/bmi30-network/status\.json\1, json\.dumps\(self\.state\), (?:420|0o644)\)$')
    matches = list(send.finditer(service))
    if len(matches) != 1:
        raise ValueError('Missing successful network status publication')
    start = matches[0].start()
    service = service[:start] + (
        b"            self.state['rs485_wifi_enabled'] = (self.transports.allows('wifi')\n"
        b"                                                and permissions.get('wifi', True) is True)\n"
    ) + service[start:]
    ap = b'                "ap": {"ssid": apssid, "bssid": get(apinfo, r"addr ([0-9a-f:]+)").lower(),\n'
    if network.count(ap) != 1:
        raise ValueError('Missing AP snapshot')
    network = network.replace(ap, ap + (
        b'                       "rs485_ap_observed": bool(re.search(r"(?m)^\\s*type AP\\s*$", apinfo)),\n'
        b'                       "rs485_ap_channel": int(get(apinfo, r"(?m)^\\s*channel (\\d+)", "0")),\n'
    ))
    compile(service, 'service.py', 'exec')
    compile(network, 'network.py', 'exec')
    return service, network
