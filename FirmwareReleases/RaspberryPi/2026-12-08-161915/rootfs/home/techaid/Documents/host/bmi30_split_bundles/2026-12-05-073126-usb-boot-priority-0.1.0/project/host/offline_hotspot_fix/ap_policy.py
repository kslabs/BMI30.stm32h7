"""Always-on AP file preparation. No subprocesses, RF commands or key logging.

An existing own AP has priority. A portable operator seed carries credentials,
not a claim that its source owner's identity belongs to the current board.
"""
from __future__ import annotations
import argparse
import configparser
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tempfile
import uuid

POLICY='etc/bmi30-hotspot-policy/config.json'
IMAGE='etc/bmi30-usb-recovery-image.json'
PROFILES='etc/NetworkManager/system-connections'
SEED='var/lib/bmi30-usb-hotspot-seed'
STATUS='var/lib/bmi30-hotspot-policy/prepared.json'
PERMISSIONS=('home/techaid/Documents/host/bmi30_config.json','etc/bmi30/portal_config.json',
             'usr/local/bin/host/bmi30_config.json')
STATION_MARKER='etc/bmi30-usb-known-station-only'
OLD_DROPIN='etc/systemd/system/bmi30-hotspot.service.d/07-bmi30-known-station-only.conf'
OLD_DROPIN_BYTES=b'[Unit]\nConditionPathExists=!/etc/bmi30-usb-known-station-only\n'

class PolicyError(RuntimeError): pass

def _need(value,code):
    if not value: raise PolicyError(code)

def _serial(value):
    _need(isinstance(value,str) and re.fullmatch('[0-9a-fA-F]{16}',value)
          and int(value,16)!=0,'physical_serial_required')
    return value.lower()

def _hostname(value):return 'BMI30-'+_serial(value)[-9:].upper()

def _root(root):
    root=Path(root)
    _need(root.is_absolute() and root.is_dir() and not root.is_symlink(),'explicit_target_root_required')
    return root

def _path(root,relative):
    parts=list(PurePosixPath(str(relative).lstrip('/')).parts);resolved=[];links=0
    while parts:
        part=parts.pop(0)
        if part in ('','.'):continue
        if part=='..':
            _need(bool(resolved),'target_path_escape');resolved.pop();continue
        candidate=root.joinpath(*resolved,part)
        if candidate.is_symlink():
            links+=1;_need(links<=24,'target_symlink_loop')
            target=PurePosixPath(os.readlink(candidate))
            if target.is_absolute():resolved=[]
            parts=list(target.parts[1:] if target.is_absolute() else target.parts)+parts
        else:resolved.append(part)
    return root.joinpath(*resolved)

def _raw(root,relative,*,private=False,optional=False):
    path=_path(root,relative)
    if not path.exists():
        _need(optional,'required_file_missing');return None
    info=path.lstat();_need(stat.S_ISREG(info.st_mode),'regular_file_required')
    if private:_need(info.st_uid==0 and stat.S_IMODE(info.st_mode)==0o600,'private_seed_permissions')
    return path.read_bytes()

def _json(root,relative,*,optional=False):
    raw=_raw(root,relative,optional=optional)
    if raw is None:return None
    try:value=json.loads(raw)
    except (ValueError,UnicodeError) as error:raise PolicyError('invalid_JSON') from error
    _need(isinstance(value,dict),'JSON_object_required');return value

def _atomic(root,relative,raw,mode=0o600):
    path=_path(root,relative);old=path.stat() if path.exists() else None
    if old is not None:
        _need(stat.S_ISREG(old.st_mode),'refuse_nonregular_target')
        if path.read_bytes()==raw:return False
    path.parent.mkdir(parents=True,exist_ok=True)
    fd,temp=tempfile.mkstemp(prefix='.'+path.name+'.',dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as output:
            output.write(raw);output.flush();os.fsync(output.fileno())
        os.chmod(temp,stat.S_IMODE(old.st_mode) if old else mode)
        os.chown(temp,old.st_uid if old else 0,old.st_gid if old else 0)
        os.replace(temp,path)
        fd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(fd)
        finally:os.close(fd)
    finally:
        if os.path.exists(temp):os.unlink(temp)
    return True

def _write_json(root,relative,value,mode=0o600):
    return _atomic(root,relative,(json.dumps(value,sort_keys=True,indent=2)+'\n').encode(),mode)

def hotspot_required(root='/'):
    root=_root(root);path=_path(root,POLICY)
    if not path.exists():return False
    info=path.stat();_need(info.st_uid==0 and not info.st_mode&0o022,'untrusted_policy_config')
    cfg=_json(root,POLICY);_need(type(cfg.get('enabled')) is bool,'explicit_policy_enabled_flag_required')
    return cfg['enabled']

def required():return hotspot_required('/')

def standalone_radio(root='/'):
    """Return the owned non-DFS standalone radio without executing a command."""
    root=_root(root);_need(hotspot_required(root),'always_hotspot_policy_not_enabled')
    cfg=_json(root,POLICY);band=cfg.get('standalone_band','a');channel=cfg.get('standalone_channel',36)
    _need(type(band) is str and type(channel) is int and
          ((band=='bg' and 1<=channel<=13) or
           (band=='a' and channel in (36,40,44,48,149,153,157,161,165))),
          'invalid_standalone_radio')
    return band,channel

def _image(root,image):
    current=_json(root,IMAGE,optional=True)
    if current is None:
        _need(image is None,'portable_image_missing');return
    _need(isinstance(image,dict) and current.get('format')==2
        and current.get('mode')=='portable-emergency','explicit_portable_image_pins_required')
    for key in ('root_partuuid','boot_partuuid'):
        value=image.get(key)
        _need(isinstance(value,str) and re.fullmatch('[0-9a-fA-F-]{8,64}',value)
              and current.get(key)==value,'portable_image_partition_changed')
    _need(image['root_partuuid']!=image['boot_partuuid'],'distinct_portable_partitions_required')

def _owned_identity(root,serial):
    # A first-boot personalizer may already have rewritten hostname before AP
    # preparation. That does not turn a donor AP into this USB board's own AP.
    adoption=_json(root,'var/lib/bmi30-usb-adoption.json',optional=True) or {}
    if _path(root,IMAGE).exists():
        return adoption.get('stage')=='adopted' and adoption.get('physical_serial')==serial
    name=_raw(root,'etc/hostname',optional=True)
    if name is not None and name.decode(errors='replace').strip().upper() in (_hostname(serial),'BMI30-'+serial.upper()):return True
    return adoption.get('stage')=='adopted' and adoption.get('physical_serial')==serial

def _profile(raw):
    parser=configparser.ConfigParser(interpolation=None,strict=True);parser.optionxform=str
    try:parser.read_string(raw.decode())
    except (UnicodeError,configparser.Error) as error:raise PolicyError('invalid_AP_profile') from error
    section='wifi' if parser.has_section('wifi') else '802-11-wireless'
    security='wifi-security' if parser.has_section('wifi-security') else '802-11-wireless-security'
    _need(parser.get('connection','type',fallback='') in ('wifi','802-11-wireless')
        and parser.get(section,'mode',fallback='')=='ap','AP_profile_required')
    _need(parser.get(security,'key-mgmt',fallback='') in ('wpa-psk','sae'),'saved_AP_PSK_required')
    password=parser.get(security,'psk',fallback='')
    _need(8<=len(password)<=63 or (len(password)==64 and re.fullmatch('[0-9a-fA-F]{64}',password)),
          'valid_saved_AP_PSK_required')
    try:uuid.UUID(parser.get('connection','uuid'))
    except (ValueError,configparser.Error) as error:raise PolicyError('valid_AP_UUID_required') from error
    try:address=ipaddress.IPv4Interface(parser.get('ipv4','address1').split(',')[0])
    except (ValueError,configparser.Error) as error:raise PolicyError('saved_private_AP_CIDR_required') from error
    _need(address.ip.is_private and not any((address.ip.is_loopback,address.ip.is_link_local,
        address.ip.is_multicast,address.ip.is_unspecified)) and address.network.prefixlen<=30
        and address.ip not in (address.network.network_address,address.network.broadcast_address),
        'saved_private_AP_CIDR_required')
    return parser,section,security,str(address)

def _profiles(root):
    folder=_path(root,PROFILES)
    if not folder.is_dir():return []
    output=[]
    for path in sorted(folder.iterdir()):
        _need(not path.is_symlink(),'profile_symlink_refused')
        if not path.is_file():continue
        raw=path.read_bytes()
        try:parser,section,security,cidr=_profile(raw)
        except PolicyError:
            # Do not leave an insecure AP as an autoconnect candidate while
            # silently creating a second profile from a secure seed.
            probe=configparser.ConfigParser(interpolation=None,strict=False)
            try:
                probe.read_string(raw.decode())
                if any(probe.get(section,'mode',fallback='')=='ap'
                       for section in ('wifi','802-11-wireless')):
                    raise PolicyError('existing_AP_security_or_address_invalid')
            except (UnicodeError,configparser.Error):pass
            continue
        output.append((path.relative_to(root).as_posix(),raw,parser,section,cidr))
    return output

def _choose(root,serial,preferred_uuid=None):
    candidates=_profiles(root)
    if not _owned_identity(root,serial):
        candidates=[p for p in candidates if p[2].get(p[3],'ssid',fallback='').upper() in (_hostname(serial),'BMI30-'+serial.upper())]
    if preferred_uuid:
        selected=[p for p in candidates if p[2].get('connection','uuid')==preferred_uuid]
        _need(len(selected)==1,'preferred_own_AP_not_found');return selected[0]
    preferred=[p for p in candidates if p[2].get(p[3],'ssid',fallback='').upper()==_hostname(serial)]
    if len(preferred)==1:return preferred[0]
    _need(len(candidates)<=1,'ambiguous_own_AP_profile')
    return candidates[0] if candidates else None

def provision_seed(target_root,source_root,source_owner,*,image,preferred_uuid=None):
    target_root=_root(target_root);source_root=_root(source_root);owner=_serial(source_owner)
    _image(target_root,image);_need(_owned_identity(source_root,owner),'seed_source_owner_unverified')
    candidate=_choose(source_root,owner,preferred_uuid);_need(candidate is not None,'own_source_AP_required')
    _,_,parser,section,_=candidate
    parser['connection']['uuid']=str(uuid.uuid4())
    parser['connection']['interface-name']='wlan0ap'
    for key in ('permissions','master','slave-type','stable-id'):parser['connection'].pop(key,None)
    for key in ('mac-address','cloned-mac-address','bssid','mac-address-blacklist'):parser[section].pop(key,None)
    output=io.StringIO();parser.write(output,space_around_delimiters=False);raw=output.getvalue().encode()
    directory=_path(target_root,SEED);directory.mkdir(parents=True,exist_ok=True);directory.chmod(0o700)
    _need(directory.stat().st_uid==0,'root_owned_seed_directory_required')
    _atomic(target_root,SEED+'/profile.nmconnection',raw)
    metadata={'schema':1,'credential_scope':'operator-provisioned-removable-medium',
        'source_owner':owner,'profile_sha256':hashlib.sha256(raw).hexdigest()}
    _write_json(target_root,SEED+'/provenance.json',metadata)
    return {'ok':True,'operator_seed_prepared':True,'source_owner_recorded':True,'credentials_exposed':False}

def _seed(root):
    raw=_raw(root,SEED+'/profile.nmconnection',private=True,optional=True)
    if raw is None:return None
    metadata=json.loads(_raw(root,SEED+'/provenance.json',private=True))
    _need(metadata.get('schema')==1 and metadata.get('credential_scope')=='operator-provisioned-removable-medium'
        and _serial(metadata.get('source_owner')) and hashlib.sha256(raw).hexdigest()==metadata.get('profile_sha256'),
        'operator_seed_provenance_invalid')
    _profile(raw);return raw

def prepare_files(root,actual_serial,*,image=None,source_root=None,source_owner=None,preferred_uuid=None):
    root=_root(root);actual=_serial(actual_serial);_image(root,image)
    _need(hotspot_required(root),'always_hotspot_policy_not_enabled')
    radio=standalone_radio(root)
    selected=_choose(root,actual,preferred_uuid)
    origin='existing-own-AP';new=False
    if selected is None and source_root is not None and source_owner==actual:
        source_root=_root(source_root)
        _need(_owned_identity(source_root,actual),'own_AP_source_identity_mismatch')
        source=_choose(source_root,actual)
        if source is not None:
            selected=(PROFILES+'/bmi30-always-hotspot.nmconnection',source[1],None,None,None)
            origin='verified-own-source-AP';new=True
    if selected is None:
        raw=_seed(root);_need(raw is not None,'secure_existing_or_operator_AP_credentials_required')
        selected=(PROFILES+'/bmi30-always-hotspot.nmconnection',raw,None,None,None)
        origin='operator-provisioned-usb-seed';new=True
    relative,raw,_,_,_=selected;parser,section,_,cidr=_profile(raw)
    if new:
        # A new target uses the owned standalone policy; existing own radio
        # settings remain untouched by this filesystem-only preparation.
        parser[section]['band']=radio[0];parser[section]['channel']=str(radio[1])
    if new and origin!='operator-provisioned-usb-seed':parser['connection']['uuid']=str(uuid.uuid4())
    ssid=parser.get(section,'ssid',fallback='');_need(bool(ssid),'saved_AP_SSID_required')
    if re.fullmatch('BMI30-(?:[0-9a-fA-F]{9}|[0-9a-fA-F]{16})',ssid,re.I):ssid=_hostname(actual)
    parser[section]['ssid']=ssid;parser[section]['mode']='ap'
    for key in ('mac-address','cloned-mac-address','bssid','mac-address-blacklist'):parser[section].pop(key,None)
    parser['connection']['id']=ssid
    parser['connection']['interface-name']='wlan0ap';parser['connection']['autoconnect']='false'
    parser['ipv4']['method']='shared';parser['ipv4']['address1']=cidr
    if not parser.has_section('ipv6'):parser.add_section('ipv6')
    parser['ipv6']['method']='disabled'
    cfg=_json(root,'etc/bmi30-network/config.json');cfg['id']=_hostname(actual);cfg['ap_address']=cidr
    configured=cfg.get('portal_config')
    _need(not configured or str(configured).lstrip('/') in PERMISSIONS,'unexpected_permission_path')
    permission_paths={PERMISSIONS[0]}
    if configured:permission_paths.add(str(configured).lstrip('/'))
    permission_paths.update(path for path in PERMISSIONS if _path(root,path).is_file())
    permissions=[]
    for path in sorted(permission_paths):
        payload=_json(root,path,optional=True) or {};saved=payload.get('channel_permissions',{})
        _need(isinstance(saved,dict),'invalid_channel_permissions')
        payload['channel_permissions']={**saved,'hotspot':True}
        access=payload.get('hotspot_access',{})
        _need(isinstance(access,dict),'invalid_hotspot_metadata')
        payload['hotspot_access']={**access,'ssid':ssid};permissions.append((path,payload))
    # Validate legacy owned removal before the first write; keep other drop-ins.
    for path,expected in ((STATION_MARKER,b'known-station-only\n'),(OLD_DROPIN,OLD_DROPIN_BYTES)):
        old=_raw(root,path,optional=True);_need(old is None or old==expected,'legacy_station_guard_changed')
    output=io.StringIO();parser.write(output,space_around_delimiters=False)
    changed=_atomic(root,relative,output.getvalue().encode())
    _write_json(root,'etc/bmi30-network/config.json',cfg)
    _write_json(root,'var/lib/bmi30-access/retained-ap.json',{'cidr':cidr})
    for path,payload in permissions:_write_json(root,path,payload)
    for path in (STATION_MARKER,OLD_DROPIN):
        target=_path(root,path)
        if target.exists():target.unlink()
    summary={'schema':1,'network_mode':'always-hotspot','hotspot_enabled':True,'always_on':True,
        'hotspot_ssid':ssid,'hotspot_ip':str(ipaddress.IPv4Interface(cidr).ip),
        'credential_source':origin,'AP_profile_changed':changed,'STA_profile_or_password_writes':False,
        'network_commands_executed':False,'AP_UUID_preserved':not new}
    _write_json(root,STATUS,summary)
    return {'ok':True,**summary}

def _live_image_guard(image):
    rows={}
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        left=line.split(' - ',1)[0].split();rows[left[4]]=left[2]
    disks=[]
    for point,key in (('/','root_partuuid'),('/boot/firmware','boot_partuuid')):
        _need(point in rows,'portable_mount_missing')
        info=os.stat('/dev/disk/by-partuuid/'+image[key]);major_minor=str(os.major(info.st_rdev))+':'+str(os.minor(info.st_rdev))
        _need(rows[point]==major_minor,'portable_live_partition_mismatch')
        path=(Path('/sys/dev/block')/major_minor).resolve();disk=path.parent if (path/'partition').exists() else path
        _need(any(part.startswith('usb') for part in disk.parts),'portable_live_disk_not_USB');disks.append(disk)
    _need(disks[0]==disks[1],'portable_live_root_boot_different_disks')

def prepare(root='/',actual_serial=None,**kwargs):
    root=_root(root)
    if actual_serial is None:
        _need(root==Path('/'),'offline_actual_serial_required')
        actual_serial=Path('/proc/device-tree/serial-number').read_text().strip('\0\n ')
        image=_json(root,IMAGE,optional=True)
        if image is not None:_live_image_guard(image);kwargs['image']=image
    return prepare_files(root,actual_serial,**kwargs)

def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--prepare',action='store_true',required=True)
    parser.parse_args()
    try:print(json.dumps(prepare(),sort_keys=True));return 0
    except Exception as error:
        print(json.dumps({'ok':False,'error_type':type(error).__name__,'error_code':str(error) if isinstance(error,PolicyError) else 'AP_preparation_failed'}));return 1

if __name__=='__main__':raise SystemExit(main())
