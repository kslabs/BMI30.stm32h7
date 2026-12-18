"""Build, validate and stage a BMI30 system supplement. Never execute archive members."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tarfile
import zipfile


CRITICAL = ('bmi30-agent.service', 'bmi30-tunnel.service', 'bmi30-network.service',
            'bmi30-antenna-auto.service', 'bmi30-hotspot-info.service', 'bmi30-core.service',
            'bmi30-access.service', 'bmi30-scope-rtc.service', 'bmi30-central-wifi.service',
            'bmi30-communication-recovery.service', 'bmi30-channel-policy.service')
EXTRA = ('etc/systemd/system/bmi30-antenna-auto.service.d/zzzz-bmi30-antenna-portable.conf',
         'etc/systemd/system/bmi30-network.service.d/zzzzzzz-bmi30-bt-recovery.conf',
         'opt/bmi30-agent/bmi30_agent.py', 'opt/bmi30-agent/run_bmi30_tunnel.sh',
         'opt/bmi30-scope-rtc/requirements.lock', 'opt/bmi30-usb-recovery/usb_recovery_common.py')
UNIT_DIR = 'etc/systemd/system/'
AGENT_LINK = UNIT_DIR + 'multi-user.target.wants/bmi30-agent.service'


def need(ok, message):
    if not ok:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))+'\n').encode()


def safe(name):
    p = PurePosixPath(name)
    need(bool(p.parts) and p.as_posix() == name and not p.is_absolute() and '..' not in p.parts
         and not any(c in name for c in ('\\', ':', '\0')), 'Invalid path '+name)
    return name


def check_profile(p):
    files, links, units = p['files'], p['links'], p['units']
    need(AGENT_LINK in links and units.get('bmi30-agent.service') == 'enabled', 'Agent not enabled')
    need(units.get('bmi30-antenna-auto.service') == units.get('bmi30-network.service') == 'enabled',
         'Antenna or network not enabled')
    need(all(u in units for u in CRITICAL) and all(k in files for k in EXTRA), 'Missing services')
    need(all(UNIT_DIR + u in files for u in units), 'Missing unit definition')
    need(not files.keys() & links.keys(), 'File/link conflict')
    for key in list(files)+list(links):
        safe(key)
        need(key.startswith(('opt/bmi30-', 'etc/systemd/system/', 'etc/udev/rules.d/',
                             'etc/tmpfiles.d/', 'etc/NetworkManager/conf.d/',
                             'etc/NetworkManager/dnsmasq-shared.d/', 'etc/dnsmasq.d/',
                             'etc/bmi30-antenna-auto/', 'usr/local/', 'home/techaid/Documents/')),
             'Outside program tree '+key)
        need(not any(part in ('..', '.ssh','system-connections','id_ed25519','device_api_token',
             'device.json','state.json','machine-id','known_hosts','__pycache__') for part in key.split('/'))
             and not key.endswith(('.nmconnection','.key','.pfx','.npz','.pyc','.log','.sqlite','.db')),
             'Private asset '+key)
        need(not any(str(parent) in links for parent in PurePosixPath(key).parents), 'Link in path')
    for name,(h, mode, size, uid, gid) in files.items():
        need(re.fullmatch('[a-f0-9]{64}', h) and 0 <= mode <= 0o777 and size >= 0
             and (uid,gid) in ((0,0),(1000,1000)), 'Invalid file metadata '+name)
    for name,target in links.items():
        if name.startswith(UNIT_DIR):
            unit = PurePosixPath(name).name
            need(target in ('../'+unit, '/'+UNIT_DIR+unit) and UNIT_DIR+unit in files,
                 'Unexpected enablement '+name)
        else:
            need(name.startswith('opt/bmi30-scope-rtc/') and
                 target in ('python3','/usr/bin/python3','lib'), 'Unexpected symlink '+name)
    for name,expected in p['effective'].items():
        need(name in files and files[name][0] == expected, 'Inactive or missing overlay '+name)
    if p['medium'] == 'usb':
        need(units.get('bmi30-usb-adopt.service') == 'enabled' and
             UNIT_DIR+'multi-user.target.wants/bmi30-usb-adopt.service' in links, 'Missing USB adoption')
    else:
        need('bmi30-usb-adopt.service' not in units, 'USB preparation on eMMC')


def make(path, profiles, objects, extras, versions):
    needed = {m[0] for p in profiles.values() for m in p['files'].values()}
    need(needed == objects.keys(), 'Incomplete or unreferenced object set')
    for p in profiles.values():
        check_profile(p)
    manifest = dict(format=1, versions=versions, profiles=profiles,
                    extras={k:[sha(v),len(v)] for k,v in extras.items()})
    with zipfile.ZipFile(path, 'x', allowZip64=True) as z:
        def add(k,b):
            entry = zipfile.ZipInfo(safe(k), (2026,12,18,10,0,0))
            entry.external_attr = (stat.S_IFREG | 0o644) << 16
            z.writestr(entry,b,compress_type=zipfile.ZIP_DEFLATED,compresslevel=5)
        add('manifest.json',encode(manifest))
        for k,b in sorted(extras.items()):
            add(k,b)
        for h,b in sorted(objects.items()):
            need(sha(b)==h,'Object changed '+h)
            add('objects/'+h,b)
    return manifest


def validate(z):
    members = z.infolist()
    need(len(members) == len(set(z.namelist())) and sum(m.file_size for m in members)<600*1024**2,
         'Duplicate members or excessive expanded size')
    index = json.loads(z.read('manifest.json'))
    need(index['format']==1 and index['profiles'], 'Invalid format')
    entries = dict(index['extras'])
    for p in index['profiles'].values():
        check_profile(p)
        for h,mode,size,uid,gid in p['files'].values():
            need(entries.setdefault('objects/'+h,[h,size]) == [h,size], 'Inconsistent object')
        for path,h in p['effective'].items():
            if path.startswith('usr/local/lib/'):
                need(any(('/'+path+':').encode() in z.read('objects/'+meta[0])
                         for name,meta in p['files'].items() if name.endswith('.conf') and
                         name.startswith(UNIT_DIR)), 'Unused override '+path)
    need(set(entries)|{'manifest.json'} == set(z.namelist()), 'Incomplete package')
    for k,(h,size) in entries.items():
        need(z.getinfo(safe(k)).file_size == size and sha(z.read(k))==h, 'Bad checksum '+k)
    portal = index['versions']['portal_archive']
    with tarfile.open(fileobj=io.BytesIO(z.read('portal/'+portal)), mode='r:gz') as archive:
        files = {}
        for m in archive:
            need(m.isfile() and safe(m.name).startswith('Documents/') and m.name not in files,
                 'Invalid portal member')
            files[m.name] = sha(archive.extractfile(m).read())
        base = 'Documents/host/bmi30_split_bundles/'+index['versions']['bundle']+'/'
        lines = archive.extractfile(base+'SHA256SUMS').read().decode().splitlines()
        need(len(files)==index['versions']['portal_files'] and len(lines)+1 ==
             sum(k.startswith(base) for k in files), 'Portal file count')
        for line in lines:
            need(files[base+safe(line[66:])] == line[:64], 'Portal checksum')
        need(files[base+'project/hotspot_info_server.py']==index['versions']['standard'],
             'Unexpected portal')
    need(entries['portal/saved-networks/hotspot_info_server.py'][0]==index['versions']['saved'],
         'Saved networks variant')
    return index


def stage(z, profile, directory):
    """Populate an empty staging directory, never an existing installation or mount."""
    check_profile(profile)
    directory = Path(directory).absolute()
    need(directory.parent.resolve()==directory.parent, 'Symlinked staging path')
    directory.mkdir(mode=0o755)
    for name,(h, mode, size, uid, gid) in sorted(profile['files'].items()):
        path = directory/safe(name)
        path.parent.mkdir(parents=True,exist_ok=True)
        with path.open('xb') as f:
            f.write(z.read('objects/'+h))
        if hasattr(os,'geteuid') and os.geteuid()==0:
            os.chown(path,uid,gid)
        path.chmod(mode)
        need(sha(path.read_bytes())==h,'Staging failed '+name)
    for name,target in profile['links'].items():
        path = directory/safe(name)
        path.parent.mkdir(parents=True,exist_ok=True)
        path.symlink_to(target)


def differences(root, profile, *, ownership=True):
    root = Path(root).absolute()
    need(root.resolve()==root, 'Unexpected root')
    check_profile(profile)
    for name,(h,mode,size,uid,gid) in profile['files'].items():
        path = root/name
        if path.resolve()!=path or not path.is_file():
            yield name
            continue
        st = path.stat()
        if (st.st_size!=size or sha(path.read_bytes())!=h or
            (os.name=='posix' and (stat.S_IMODE(st.st_mode)!=mode or
             (ownership and (st.st_uid,st.st_gid)!=(uid,gid))))):
            yield name
    for name,target in profile['links'].items():
        path = root/name
        if path.parent.resolve()!=path.parent or not path.is_symlink() or os.readlink(path)!=target:
            yield name


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive',type=Path)
    parser.add_argument('--sha256',required=True)
    parser.add_argument('--profile')
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--stage',type=Path)
    action.add_argument('--compare',type=Path)
    args = parser.parse_args()
    with args.archive.open('rb') as f:
        need(hashlib.file_digest(f,'sha256').hexdigest()==args.sha256,'Unexpected archive hash')
        f.seek(0)
        with zipfile.ZipFile(f) as z:
            index = validate(z)
            for k,p in sorted(index['profiles'].items()):
                print(k, p['medium'], p['portal'],len(p['files']),len(p['units']), 'units')
            if args.stage or args.compare:
                p = index['profiles'][args.profile]
                if args.stage:
                    stage(z,p,args.stage)
                bad = list(differences(args.compare or args.stage,p,
                                       ownership=not args.stage or getattr(os,'geteuid',lambda:1)()==0))
                need(not bad, 'Service file mismatch: '+', '.join(bad[:10]))
            print('Verified',index['versions']['system'])


if __name__ == '__main__':
    main()
