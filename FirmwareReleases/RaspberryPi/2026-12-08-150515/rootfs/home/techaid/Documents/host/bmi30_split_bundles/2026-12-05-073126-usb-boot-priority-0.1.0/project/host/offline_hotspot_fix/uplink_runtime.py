"""Start the network service for the selected detector release and its OS image."""
import os
import ipaddress
import json
from pathlib import Path
import re
import sys
import types


def selected(root):
    host = Path(root) / 'home/techaid/Documents/host'
    try:
        env = (host / 'bmi30_split_active_version.env').read_text()
        names = re.findall(r'^BMI30_SPLIT_BUNDLE_ID=([A-Za-z0-9._-]+)$', env, re.M)
        if len(names) != 1 or names[0] in ('.', '..'):
            return False
        marker = host / 'bmi30_split_bundles' / names[0] / 'project/host/offline_hotspot_fix/uplink_overlay.py'
        return marker.is_file()
    except OSError:
        return False


def hotspot_cidr(root):
    root = Path(root)
    if selected(root):
        for name, key in (('var/lib/bmi30-access/retained-ap.json', 'cidr'), ('etc/bmi30-network/config.json', 'ap_address')):
            try:
                address = ipaddress.IPv4Interface(json.loads((root / name).read_bytes())[key])
                if address.network.prefixlen == 24 and address.ip.is_private and address.ip not in (
                        address.network.network_address, address.network.broadcast_address):
                    return str(address)
            except (OSError, ValueError, KeyError, TypeError):
                continue
    return '10.42.0.1/24'


def main():
    if sys.argv[1:] == ['--hotspot-cidr']:
        print(hotspot_cidr('/'))
        return
    system = Path('/opt/bmi30-network')
    entry = system / 'service.py'
    if not selected('/'):
        os.execv(sys.executable, [sys.executable, str(entry), *sys.argv[1:]])
    installed = Path(__file__).resolve().parent
    sys.argv[0] = str(entry)
    sys.path[:0] = [str(installed), str(system)]
    # Older network servers use __file__ to locate the matching stock HTML.
    module = types.ModuleType('__main__')
    module.__file__ = str(entry)
    sys.modules['__main__'] = module
    exec(compile((installed / 'service.py').read_bytes(), str(entry), 'exec'), vars(module))


if __name__ == '__main__':
    main()
