"""Recognize the installed Wi-Fi owner before integrating the offline AP correction."""
import hashlib
from pathlib import Path
import stat
from typing import NamedTuple

import offline_hotspot as patch
from offline_hotspot import fixed_identity, IDENTITY_FIXED, IDENTITY_OCT, IDENTITY_NOV

NAME = 'bmi30-offline-hotspot-fix'
VERSION = '0.1.0'
HOTSPOT = 'usr/local/bin/bmi30-hotspot.sh'
ACCESS = 'opt/bmi30-network/access.py'
NETWORK = 'opt/bmi30-network/network.py'
SERVICE = 'opt/bmi30-network/service.py'
HELPER = 'opt/bmi30-network/station_window.py'
SYSTEM = 'usr/local/lib/bmi30-offline-hotspot-fix/'
PRIMARY_FILES = ('ap_policy.py', 'radio_layout.py', 'primary_ap.py')
EARLY_UNIT = 'etc/systemd/system/bmi30-primary-ap.service'
NM_ORDER = 'etc/systemd/system/NetworkManager.service.d/90-bmi30-primary-ap.conf'
IDENTITY = 'usr/local/sbin/bmi30-refresh-network-identity.sh'
FIRST_BOOT = 'home/techaid/Documents/utilities/refresh_network_identity.sh'
UNIT = 'etc/systemd/system/bmi30-refresh-network-identity.service'
IDENTITY_UNIT_SHA = '1b06858f84e8b6256a181ac9b3d3c6b03d75c5e2e4aba9dddfe29186f2f1198f'
PROTECTED_IDENTITY = '7ffdff1897aeb93c86f48233bbce16f4847ade07402cba3948816edb33846a22'

# The detector runtime and the Wi-Fi system payload are independently versioned.
OWNERS = {
    'network-0.2.4': {
        SERVICE: '487b19b820d6994ad3f6d34ea97d5b3dff3800524c1cdaee15d14dde87706b95',
        UNIT: IDENTITY_UNIT_SHA,
        IDENTITY: IDENTITY_OCT,
        HOTSPOT: '9c4c772f65d622021ac70d9e0d5545d4aff5171ff9930280999b2c638d646694',
        ACCESS: '9404f324730055a0cc4771bebd9d1e6afe2e6e2e328e8852123c655618f50246',
        NETWORK: '8e3aad85681c022f35a81f1361956991e3fcab0f47e24eda6d0fd9f5da3dbeb4',
    },
    'network-0.2.11': {
        SERVICE: '6b9a0ef7ea855cd5cbee4764a823a1830cf31b1bfaeb1d1548afa520b931edc8',
        UNIT: IDENTITY_UNIT_SHA,
        IDENTITY: IDENTITY_NOV,
        HOTSPOT: 'd5fb2c13114dbe71c6bcaa12e3737886638ebf79b45d3a5dc4774ed413309571',
        ACCESS: 'bd1a0974917b5af9b62ff5fe5a8772554ee32e2c412c31c7091d3348418f511d',
        NETWORK: 'a6611b5a155107a940e3300af8643bbe61c70f9698641822d33489981e03d449',
    },
    'always-hotspot-0.1.2': {
        IDENTITY: PROTECTED_IDENTITY,
        UNIT: IDENTITY_UNIT_SHA,
        'opt/bmi30-network/ap_policy.py': 'e2b6bd11edcc94f23251a84c06433561dfcec3ce0764d7b61503a6333152cb0b',
        HOTSPOT: 'a3c687513aeb30fe634760e487665f2c8c1e6be6b532f19ade04449a495a500c',
        ACCESS: '255473489390c48242b87f448a8797c73888883818e9f2d753ab15e0a47050fc',
        NETWORK: '6ea14771b5e223ae41b50ff26ccad8e68beffd890f5b512ab42a01384bbca46a',
        'opt/bmi30-network/radio_layout.py': '9221cfbdf03f15bbdbe1fadbf334aaf8b242e39f42a88c794025ce074993e436',
        'opt/bmi30-network/sta_policy.py': '60478588c4df981d785d02b4682a0d4e0d2d4fa549873d0511307de53e36fc4e',
        'etc/systemd/system/bmi30-always-hotspot-prepare.service': '98466090da204676c810f0b07b4b0396e423fe2d62bac609ee4e1cb802b1f171',
        'etc/systemd/system/bmi30-hotspot.service': '609270f3afa70f00da41cacc1128ee565c23e3bc463a84e823996817f30054b2',
    },
}

DESTINATIONS = (HELPER, IDENTITY, FIRST_BOOT, ACCESS, NETWORK, SERVICE, HOTSPOT,
                *(SYSTEM + name for name in PRIMARY_FILES), EARLY_UNIT, NM_ORDER)

UNIT_CONTENT = b'''[Unit]
Description=Prepare the primary CM5 Wi-Fi interface for the local BMI30 access point
After=local-fs.target bmi30-usb-adopt.service
Before=bmi30-channel-policy.service NetworkManager.service bmi30-hotspot.service
RequiresMountsFor=/home/techaid/Documents/host

[Service]
Type=oneshot
UMask=0077
ExecStart=/usr/bin/python3 -IB /usr/local/lib/bmi30-offline-hotspot-fix/primary_ap.py --prepare
RemainAfterExit=yes
TimeoutStartSec=90
'''
ORDER_CONTENT = b'''[Unit]
Wants=bmi30-primary-ap.service
After=bmi30-primary-ap.service

[Service]
ExecStartPost=-/usr/bin/python3 -IB /usr/local/lib/bmi30-offline-hotspot-fix/primary_ap.py --initial-station
'''


class PlannedFile(NamedTuple):
    content: bytes
    mode: int
    original_sha: str | None


def file_hash(root, rel):
    p = root / rel
    if p.resolve() != p or not p.is_file():
        return None
    return hashlib.sha256(p.read_bytes()).hexdigest()


def identify(root):
    for scheme, hashes in OWNERS.items():
        if all(owner_matches(root, rel, expected) for rel, expected in hashes.items()):
            return scheme
    raise ValueError('Unrecognized Wi-Fi system components')


def owner_matches(root, rel, expected):
    seen = file_hash(root, rel)
    if rel == IDENTITY and expected in (IDENTITY_OCT, IDENTITY_NOV, PROTECTED_IDENTITY):
        return seen in (expected, IDENTITY_FIXED)
    return seen == expected


def plan(root):
    scheme = identify(root)
    identities = (IDENTITY_OCT, IDENTITY_NOV, IDENTITY_FIXED, PROTECTED_IDENTITY)

    def rendered(rel, transform):
        source = root / rel
        if source.resolve() != source or not source.is_file():
            raise ValueError(f'Unexpected component path: {rel}')
        raw = source.read_bytes()
        fingerprint = hashlib.sha256(raw).hexdigest()
        allowed = identities if rel == FIRST_BOOT else (OWNERS[scheme][rel],)
        if rel == IDENTITY:
            allowed = (*allowed, IDENTITY_FIXED)
        if fingerprint not in allowed:
            raise ValueError(f'System file changed while planning: {rel}')
        return PlannedFile(transform(raw), stat.S_IMODE(source.stat().st_mode), fingerprint)

    package = Path(__file__).resolve().parent
    if scheme == 'always-hotspot-0.1.2':
        if (root / HELPER).exists() or (root / HELPER).is_symlink():
            raise ValueError(f'Component file already exists without its installation receipt: {HELPER}')
        plans = {HELPER: PlannedFile((package/'station_window.py').read_bytes(), 0o644, None),
                 ACCESS: rendered(ACCESS, patch.protected_access)}
        path = root / FIRST_BOOT
        if path.exists() or path.is_symlink():
            fingerprint = file_hash(root, FIRST_BOOT)
            if fingerprint not in (IDENTITY_OCT, IDENTITY_NOV, IDENTITY_FIXED, PROTECTED_IDENTITY):
                raise ValueError('Unrecognized first-boot identity script')
            # A cloned disk can run the optional one-shot helper independently
            # of the ordinary service. Its --install-service must also preserve
            # this image's original AlwaysHotspot-aware identity owner.
            primary = rendered(IDENTITY, lambda raw: raw)
            if fingerprint != primary.original_sha:
                plans[FIRST_BOOT] = rendered(FIRST_BOOT, lambda _: primary.content)
        return scheme, plans
    new = {HELPER: (package / 'station_window.py').read_bytes(), EARLY_UNIT: UNIT_CONTENT, NM_ORDER: ORDER_CONTENT}
    new.update({SYSTEM + name: (package / name).read_bytes() for name in PRIMARY_FILES})
    for rel in new:
        if (root / rel).exists() or (root / rel).is_symlink():
            raise ValueError(f'Component file already exists without its installation receipt: {rel}')
    # Install dependencies first and publish the boot ordering drop-in last.
    files = {rel: PlannedFile(data, 0o644, None) for rel, data in new.items() if rel != NM_ORDER}
    for rel in (IDENTITY, FIRST_BOOT):
        path = root / rel
        if rel == FIRST_BOOT and not path.exists() and not path.is_symlink():
            continue
        files[rel] = rendered(rel, fixed_identity)
    files[HOTSPOT] = rendered(HOTSPOT, lambda data: patch.fixed_hotspot(data, scheme == 'network-0.2.4'))
    files[ACCESS] = rendered(ACCESS, patch.fixed_access)
    files[NETWORK] = rendered(NETWORK, patch.fixed_network)
    files[SERVICE] = rendered(SERVICE, patch.fixed_service)
    files[NM_ORDER] = PlannedFile(ORDER_CONTENT, 0o644, None)
    return scheme, files
