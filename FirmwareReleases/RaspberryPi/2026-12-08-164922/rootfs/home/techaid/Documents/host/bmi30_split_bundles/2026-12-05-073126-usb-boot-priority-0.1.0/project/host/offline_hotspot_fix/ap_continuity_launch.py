"""Use the network worker for the selected detector release and its OS."""
import os
from pathlib import Path
import re
import sys
import types


def selected(root):
    host = Path(root) / 'home/techaid/Documents/host'
    try:
        names = re.findall(r'^BMI30_SPLIT_BUNDLE_ID=([A-Za-z0-9._-]+)$',
                           (host / 'bmi30_split_active_version.env').read_text(), re.M)
        if len(names) == 1 and names[0] not in ('.', '..'):
            return (host / 'bmi30_split_bundles' / names[0] /
                    'project/host/offline_hotspot_fix/ap_continuity_install.py').is_file()
    except OSError:
        pass
    return False


def main():
    system = Path('/opt/bmi30-network')
    base = Path('/usr/local/lib/bmi30-uplink')
    handoff = Path('/usr/local/lib/bmi30-uplink-handoff')
    peer = Path('/usr/local/lib/bmi30-peer-bootstrap')
    field = Path('/usr/local/lib/bmi30-peer-field')
    guard = Path('/usr/local/lib/bmi30-peer-field-update')
    join = Path('/usr/local/lib/bmi30-peer-join')
    if not selected('/') or sys.argv[1:] == ['--hotspot-cidr']:
        for path in (join / 'peer_join_launch.py', guard / 'field_update_launch.py', field / 'field_launch.py', peer / 'peer_launch.py', handoff / 'launch.py', base / 'uplink_runtime.py', system / 'service.py'):
            if path.is_file():
                flags = '-B' if path.parent == system else '-IB'
                os.execv(sys.executable, [sys.executable, flags, str(path), *sys.argv[1:]])
        raise RuntimeError('Previous network worker unavailable')
    installed = Path(__file__).resolve().parent
    sys.path[:0] = [str(installed), str(join), str(guard), str(field), str(peer), str(handoff), str(base), str(system)]
    # The stock service locates web assets relative to its original OS path.
    entry = str(system / 'service.py')
    sys.argv[0] = entry
    module = types.ModuleType('__main__')
    module.__file__ = entry
    sys.modules['__main__'] = module
    exec(compile((installed / 'service.py').read_bytes(), entry, 'exec'), vars(module))


if __name__ == '__main__':
    main()
