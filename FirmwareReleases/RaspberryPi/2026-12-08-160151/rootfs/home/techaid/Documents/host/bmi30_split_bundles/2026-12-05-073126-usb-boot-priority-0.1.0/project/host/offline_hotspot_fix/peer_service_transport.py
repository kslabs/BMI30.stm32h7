"""Restore the full service transport choice after the Wi-Fi-only field release.

This renders the immutable preloaded peer policy, not the unused /opt copy.
An absent preference enables both channels; an explicit operator choice stays.
"""
from hashlib import sha256


PARENT = 'e9c3b0f682bd38fb86f8ce53e1130767857c24a209abd0159691c7927a9156ba'
RESTORED = 'b73007d1b089d8739fbdad9354ff949e93f9dc2a09a7f95d2ca43e963fe29187'


def render(source: bytes) -> bytes:
    if not isinstance(source, bytes) or sha256(source).hexdigest() != PARENT:
        raise ValueError('Unrecognized 213000 service transport policy')
    edits = (
        (b"MODES = {'wifi': ('wifi',), 'off': ()}",
         b"MODES = {'both': ('wifi', 'bluetooth'), 'wifi': ('wifi',),\n"
         b"         'bluetooth': ('bluetooth',), 'off': ()}"),
        (b"'wifi', 'initial', ''", b"'both', 'initial', ''"),
        (b"            if isinstance(value, dict):\n"
         b"                value['mode'] = {'both': 'wifi', 'bluetooth': 'off'}.get(value.get('mode'), value.get('mode'))\n", b''),
        (b'Choose Wi-Fi or off', b'Choose Wi-Fi, Bluetooth, both or off'),
        (b"return medium == 'wifi' and (selection is None or selection.allows(medium))",
         b'return selection is None or selection.allows(medium)'),
    )
    for before, after in edits:
        if source.count(before) != 1:
            raise ValueError('Unexpected service transport policy layout')
        source = source.replace(before, after)
    if sha256(source).hexdigest() != RESTORED:
        raise ValueError('Restored service transport policy differs from verified owner')
    compile(source, 'transport_policy.py', 'exec')
    return source
