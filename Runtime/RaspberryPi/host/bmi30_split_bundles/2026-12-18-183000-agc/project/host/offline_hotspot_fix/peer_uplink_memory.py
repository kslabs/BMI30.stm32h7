"""Bounded non-secret uplink history; history never authorizes a connection."""
import json
import math
import os
from pathlib import Path
import re
import stat
import threading
import time
import uuid
from hashlib import sha256
from functools import wraps

PATH = Path('/var/lib/bmi30-network/peer-uplink-memory.json')
LIMIT = 64
RETENTION = 30 * 86400
WRITE_INTERVAL = 300
ID = re.compile(r'BMI30-[A-Z0-9-]{1,50}\Z')
BSSID = re.compile(r'(?:[\da-f]{2}:){5}[\da-f]{2}\Z')
FIELDS = frozenset({'peer','uplink','ssid','bssid','freq','security','last_seen','last_verified'})
BOOTSTRAP_PARENT = 'dcff3d1d72dc30b683af8b9e224e79790bf57f9e79f804b1dcad9ee830cbd8a6'
_LOCK = threading.RLock()


def _serial(function):
    @wraps(function)
    def call(*args,**kwargs):
        with _LOCK:
            return function(*args,**kwargs)
    return call


def _row(value, now):
    if not isinstance(value,dict) or not ID.fullmatch(str(value.get('peer',''))):
        return None
    result={key:value[key] for key in FIELDS if key in value}
    if result.get('uplink') not in ('wifi','ethernet'):
        return None
    for key in ('last_seen','last_verified'):
        stamp=result.get(key)
        if type(stamp) not in (int,float) or not math.isfinite(stamp) or not 0 <= now-stamp <= RETENTION:
            return None
    if result['last_verified']>result['last_seen']:
        return None
    if result['uplink']=='wifi':
        if (not isinstance(result.get('ssid'),str) or not 1<=len(result['ssid'].encode())<=32
                or result['ssid'].upper().startswith('BMI30')
                or not BSSID.fullmatch(str(result.get('bssid','')))
                or type(result.get('freq')) is not int or not 2400<=result['freq']<=7125):
            return None
        if result.get('security') not in (None,'wpa-psk','sae'):
            result.pop('security',None)
    else:
        for key in ('ssid','bssid','freq','security'):
            result.pop(key,None)
    return result


def _key(row):
    return row['peer'],row['uplink'],row.get('ssid',''),row.get('bssid','')


@_serial
def entries(agent, now=None):
    now=time.time() if now is None else now
    if not hasattr(agent,'peer_uplink_memory'):
        values=[]
        try:
            info=PATH.lstat()
            trusted=(stat.S_ISREG(info.st_mode) and not PATH.is_symlink() and info.st_size<=131072
                     and (os.name!='posix' or (info.st_uid==os.geteuid() and not info.st_mode&0o022)))
            if trusted:
                value=json.loads(PATH.read_bytes())
                if (isinstance(value,dict) and value.get('version')==1
                        and value.get('owner')==agent.config['id'] and isinstance(value.get('entries'),list)):
                    values=value['entries'][:LIMIT]
        except (OSError,ValueError,TypeError):
            pass
        agent.peer_uplink_memory={_key(row):row for value in values if (row:=_row(value,now))}
    agent.peer_uplink_memory={key:row for key,value in agent.peer_uplink_memory.items() if (row:=_row(value,now))}
    return agent.peer_uplink_memory


def _write(agent, now):
    rows=sorted(entries(agent,now).values(),key=lambda row:row['last_seen'],reverse=True)[:LIMIT]
    agent.peer_uplink_memory={_key(row):row for row in rows}
    PATH.parent.mkdir(parents=True,exist_ok=True)
    info=PATH.parent.lstat()
    if PATH.parent.is_symlink() or not stat.S_ISDIR(info.st_mode):
        raise ValueError('Unsafe uplink memory directory')
    if os.name=='posix' and (info.st_uid!=os.geteuid() or info.st_mode&0o022):
        raise ValueError('Untrusted uplink memory directory')
    if PATH.is_symlink():
        raise ValueError('Unsafe uplink memory destination')
    temporary=PATH.with_name(PATH.name+'.'+uuid.uuid4().hex+'.tmp')
    descriptor=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    try:
        with os.fdopen(descriptor,'w') as stream:
            json.dump({'version':1,'owner':agent.config['id'],'entries':rows},stream,separators=(',',':'))
            stream.flush();os.fsync(stream.fileno())
        os.replace(temporary,PATH)
        if hasattr(os,'O_DIRECTORY'):
            directory=os.open(PATH.parent,os.O_RDONLY|os.O_DIRECTORY)
            try:os.fsync(directory)
            finally:os.close(directory)
        agent.peer_uplink_written=now
    finally:
        temporary.unlink(missing_ok=True)


@_serial
def observe(agent, record, record_age, transit=0, offer=None):
    """Only a fresh, signed direct-WAN source can add positive history."""
    try:
        node=agent.protocol.verify(record)
        if (type(record_age) not in (int,float) or type(transit) not in (int,float)
                or not math.isfinite(record_age) or not math.isfinite(transit)
                or record_age<0 or transit<0 or not record_age+transit<30
                or node.get('id')==agent.config['id'] or node.get('path')!=[node.get('id')]
                or node.get('parent') or node.get('internet',{}).get('ok') is not True):
            return False
        now=time.time()
        row=dict(peer=node['id'],uplink=node.get('uplink'),last_seen=now,last_verified=now)
        if row['uplink']=='wifi':
            row.update({key:node.get(key) for key in ('ssid','bssid','freq')})
            if isinstance(offer,dict) and all(offer.get(key)==node.get(key) for key in ('ssid','bssid','freq')):
                row['security']=offer.get('security')
        row=_row(row,now)
        if not row:
            return False
        values=entries(agent,now);key=_key(row);new=key not in values
        values[key]=row
        if new or now-getattr(agent,'peer_uplink_written',0)>=WRITE_INTERVAL:
            _write(agent,now)
        return True
    except (OSError,ValueError,KeyError,TypeError,AttributeError):
        return False


def priority(agent,peer,row):
    """Rank only an existing catalog candidate with a fresh visible exact BSS.

    No candidate is created here, and a historical WAN is never a WAN lease.
    """
    # Background Bluetooth replies can update the same cache.  Take only the
    # presence snapshot under its lock; D-Bus must never hold that lock.
    with _LOCK:
        known=any(value['peer']==peer for value in entries(agent).values())
    if not known:
        return 1
    try:
        import station_window as station
        fresh=station.select_bss(station.bss_rows(),row['ssid'],row['bssid'],row['freq'],
                                 time.clock_gettime(time.CLOCK_BOOTTIME))
        return 0 if fresh and fresh[2]==row['freq'] else 1
    except (AttributeError,ImportError,KeyError,OSError,ValueError,TypeError):
        return 1


def render_peer_bootstrap(source):
    """Use history only to order candidates already selected by the owner."""
    if not isinstance(source,bytes) or sha256(source).hexdigest()!=BOOTSTRAP_PARENT:
        raise ValueError('Unrecognized full-window peer bootstrap owner')
    before=b"        return hint, reverse, peer, -row.get('signal', 0), row['bssid']"
    if source.count(before)!=1:
        raise ValueError('Unexpected peer candidate ordering')
    replacement=(b'        import peer_uplink_memory\n'
                 b"        return hint, reverse, peer_uplink_memory.priority(agent,peer,row), peer, -row.get('signal', 0), row['bssid']")
    source=source.replace(before,replacement)
    compile(source,'wifi_peer_bootstrap.py','exec')
    return source
