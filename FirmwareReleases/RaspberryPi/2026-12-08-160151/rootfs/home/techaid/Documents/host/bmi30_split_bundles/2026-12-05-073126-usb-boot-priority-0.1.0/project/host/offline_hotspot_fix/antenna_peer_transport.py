"""Keep sensor/audio protection without blocking antenna repair on a group link."""
from hashlib import sha256

PARENT='026100f624b76651a0a77708b7c1005e35e25666d0824a8837ccae6893407c18'
DAEMON='opt/bmi30-antenna-auto/daemon.py'
UNIT='bmi30-antenna-auto.service'

POLICY=r'''
def _bmi30_service_bt_addresses(status_path=Path('/run/bmi30-network/status.json'),
                                 settings_path=Path('/var/lib/bmi30-access/settings.json')):
    # This file is written only after the network owner authenticates Session.
    # Unknown, stale, writable or incomplete data keeps the original guard.
    def read(path, absent=None):
        try:
            flags=os.O_RDONLY|getattr(os,'O_NOFOLLOW',0)|getattr(os,'O_NONBLOCK',0)
            with os.fdopen(os.open(path,flags),'rb') as stream:
                info=os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid!=0 or info.st_mode&0o022
                        or info.st_size>2*1024*1024):
                    return None
                value=json.loads(stream.read(2*1024*1024+1))
                return value if isinstance(value,dict) else None
        except FileNotFoundError:
            return absent
        except (OSError,ValueError,TypeError):
            return None
    prefs=read(settings_path,{})
    if prefs is None or prefs.get('radio_enabled',True) is not True:
        return set()
    state=read(status_path)
    if not state or state.get('routing_tick_ok') is not True or state.get('stale',False):
        return set()
    stamp=state.get('checked_mono')
    if type(stamp) not in (int,float) or not math.isfinite(stamp) or not 0<=time.monotonic()-stamp<60:
        return set()
    bluetooth=state.get('bluetooth')
    if not isinstance(bluetooth,dict) or bluetooth.get('enabled') is not True:
        return set()
    peers=bluetooth.get('peers')
    if not isinstance(peers,list) or len(peers)>4:
        return set()
    addresses=set();identities=set()
    for peer in peers:
        if not isinstance(peer,dict):return set()
        identity=peer.get('id');address=peer.get('address')
        if (not isinstance(identity,str) or not re.fullmatch(r'BMI30-[A-Z0-9-]{1,50}',identity)
                or not isinstance(address,str) or not re.fullmatch(r'(?:[\da-fA-F]{2}:){5}[\da-fA-F]{2}',address)
                or identity in identities or address.upper() in addresses):
            return set()
        identities.add(identity);addresses.add(address.upper())
    return addresses


def _bmi30_other_bt_profiles(objects):
    # A peer can also have a GATT or audio use.  Preserve that protection even
    # when the same controller address has an authenticated RFCOMM group link.
    protected=set()
    for interfaces in objects.values():
        gatt=interfaces.get('org.bluez.GattService1')
        if isinstance(gatt,Mapping) and gatt.get('Device'):
            protected.add(str(gatt['Device']))
        audio=interfaces.get('org.bluez.MediaTransport1')
        if isinstance(audio,Mapping) and audio.get('Device'):
            protected.add(str(audio['Device']))
    return protected


'''


def render(source):
    if not isinstance(source,bytes) or sha256(source).hexdigest()!=PARENT:
        raise ValueError('Unrecognized AntennaAuto 0.1.3 owner')
    marker=b'def bluez_connected_count():\n'
    if source.count(marker)!=1:raise ValueError('Unexpected Bluetooth probe owner')
    start=source.index(marker);end=source.index(b'\n\nclass Probe:',start)
    body=source[start:end]
    replacements=(
        (b'    count = 0\n',b'    service_addresses = _bmi30_service_bt_addresses()\n    other_profiles = _bmi30_other_bt_profiles(objects)\n    count = 0\n'),
        (b'    for interfaces in objects.values():\n',b'    for device_path, interfaces in objects.items():\n'),
        (b'        count += int(bool(connected))\n',b"        address = str(properties.get('Address', '')).upper()\n"
         b"        count += int(bool(connected) and (address not in service_addresses or str(device_path) in other_profiles))\n"),
    )
    for before,after in replacements:
        if body.count(before)!=1:raise ValueError('Unexpected Bluetooth guard layout')
        body=body.replace(before,after)
    result=source[:start]+POLICY.encode()+body+source[end:]
    compile(result,'daemon.py','exec')
    return result
