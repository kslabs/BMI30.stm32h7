"""Bind the shared station implementation for the two owners of the primary AP."""
import os
from pathlib import Path
import re
import subprocess
import handoff_install

STATE='var/lib/bmi30-managed-standby'
SRC='usr/local/lib/bmi30-managed-standby/station_window.py'
DST='opt/bmi30-network/station_window.py'
UNITS=('bmi30-access.service','bmi30-network.service')
DROPS=tuple('etc/systemd/system/'+u+'.d/zz-bmi30-managed-standby.conf' for u in UNITS)
PREVIOUS=('previous-standby','previous-continuity','previous-join','previous-field-update',
          'previous-field','previous-peer','previous-handoff','previous-uplink','rollback')
SCHEMES={'network-0.2.4','network-0.2.11'}
BASE_SHA='1cefb72d55e3f7234ff3703cd473f27f1709f58ef80f55251679ba3bf2f82b35'


def files():
    source=Path(__file__).with_name('station_window_standby.py').read_bytes()
    text=('[Service]\nBindReadOnlyPaths=/'+SRC+':/'+DST+'\nEnvironment=PYTHONDONTWRITEBYTECODE=1\n').encode()
    return {SRC:source,**{d:text for d in DROPS}}


def selected(root):
    base=root/'home/techaid/Documents/host'
    selector=base/'bmi30_split_active_version.env'
    if not selector.is_file():
        return False
    names=re.findall(r'^BMI30_SPLIT_BUNDLE_ID=([A-Za-z0-9._-]+)$',selector.read_text(),re.M)
    if len(names)!=1 or names[0] in ('.','..'):
        return False
    return (base/'bmi30_split_bundles'/names[0]/'project/host/offline_hotspot_fix/managed_standby_install.py').is_file()


def reload_owners(root,expected,legacy,changed):
    if root!=Path('/') or not Path('/run/systemd/system').is_dir():
        return
    def field(unit,key):
        return subprocess.check_output(['systemctl','show',unit,'--value','-p',key],text=True,timeout=10).strip()
    def mapped(unit):
        pid=int(field(unit,'MainPID'))
        if not pid:
            return None
        return legacy.file_hash(Path('/proc')/str(pid)/'root'/DST)
    if changed or any(field(u,'NeedDaemonReload')=='yes' for u in UNITS):
        subprocess.run(['systemctl','daemon-reload'],check=True,timeout=25)
    for unit in UNITS:
        running=field(unit,'ActiveState') in ('active','activating','reloading')
        if running and (changed or mapped(unit)!=expected):
            subprocess.run(['systemctl','try-restart',unit],check=True,timeout=60)
            if mapped(unit)!=expected:
                raise RuntimeError('Station implementation did not change in '+unit)


def remove(root,state,receipt,hashes,legacy):
    if not receipt.is_file():
        return
    with legacy.locked(state):
        handoff_install.checked(root,receipt,hashes,legacy)
        for name in (*DROPS,SRC):
            path=legacy.safe_path(root,name)
            if path.exists():
                path.unlink()
                legacy.sync_directory(path.parent)
        reload_owners(root,BASE_SHA,legacy,True)
        receipt.unlink()
        legacy.sync_directory(state)


def execute(action,root,previous,legacy):
    root=Path(root).resolve(strict=True)
    state=legacy.safe_path(root,STATE)
    receipt=legacy.safe_path(state,'files.json')
    planned=files()
    hashes={name:legacy.digest(body) for name,body in planned.items()}
    if action in PREVIOUS:
        remove(root,state,receipt,hashes,legacy)
        if action=='previous-standby':
            return {'state':'rolled-back'}
    base=previous(action,root)
    if action not in ('check','install','verify') or base.get('state')=='restore-detected':
        return base
    base_receipt=legacy.safe_path(root,legacy.STATE+'/receipt.json')
    record=legacy.read_receipt(base_receipt)
    scheme=record.get('scheme') if record else base.get('scheme')
    if scheme not in SCHEMES:
        return base
    if action=='install' and not selected(root):
        return base
    if action!='install':
        missing=handoff_install.checked(root,receipt,hashes,legacy)
        if action=='verify' and missing:
            raise ValueError('Station standby layer is incomplete')
        return dict(base,managed_standby='ready' if missing else 'installed')
    if legacy.file_hash(legacy.safe_path(root,DST))!=BASE_SHA:
        raise ValueError('Installed station source differs from 210000')
    with legacy.locked(state):
        missing=handoff_install.checked(root,receipt,hashes,legacy)
        if not receipt.exists():
            legacy.write_receipt(receipt,hashes)
        for name in missing:
            p=legacy.safe_path(root,name)
            p.parent.mkdir(mode=0o755,parents=True,exist_ok=True)
            if os.name=='posix' and (p.parent.stat().st_uid!=os.geteuid() or p.parent.stat().st_mode & 0o022):
                raise ValueError('Untrusted station standby directory')
            legacy.replace(p,planned[name],0o644)
        if handoff_install.checked(root,receipt,hashes,legacy):
            raise ValueError('Station standby readback failed')
        reload_owners(root,hashes[SRC],legacy,bool(missing))
    return dict(base,managed_standby='installed',changed=bool(missing) or base.get('changed',False))
