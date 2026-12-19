"""Own only the gateway fields of the CM5 access point. All network edits are pre-NM."""
import configparser
import contextlib
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

LIB = 'usr/local/lib/bmi30-uplink'
UNITS = 'etc/systemd/system/'
STATE = 'var/lib/bmi30-uplink-address'
NET = 'etc/bmi30-network/config.json'
RETAIN = 'var/lib/bmi30-access/retained-ap.json'
ACCESS = 'etc/bmi30-access/config.json'
PREPARED = 'var/lib/bmi30-hotspot-policy/prepared.json'
PROFILES = 'etc/NetworkManager/system-connections'
DNS_FILES = ('etc/NetworkManager/dnsmasq-shared.d/90-bmi30-captive-portal.conf',
             'etc/NetworkManager/dnsmasq-shared.d/91-bmi30-captive-detection.conf',
             'etc/dnsmasq.d/bmi30-hotspot.conf')


def files(root):
    prepare = '''[Unit]
Description=BMI30 prepare per-board hotspot addressing
After=local-fs.target bmi30-usb-adopt.service bmi30-always-hotspot-prepare.service bmi30-primary-ap.service
Before=NetworkManager.service bmi30-network.service bmi30-access.service bmi30-hotspot.service
RequiresMountsFor=/home/techaid/Documents/host

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -IB /usr/local/lib/bmi30-uplink/addressing.py prepare
RemainAfterExit=yes
'''
    observe_unit = '''[Unit]
Description=BMI30 remember access-point address conflicts and own RS485 ID
After=bmi30-network.service

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -IB /usr/local/lib/bmi30-uplink/addressing.py observe
'''
    timer = '''[Unit]
Description=Observe BMI30 local routing addresses

[Timer]
OnBootSec=90s
OnUnitActiveSec=90s
AccuracySec=15s
'''
    payload = {UNITS+'bmi30-uplink-address.service':prepare,
               UNITS+'bmi30-uplink-address-observe.service':observe_unit,
               UNITS+'bmi30-uplink-address-observe.timer':timer,
               UNITS+'NetworkManager.service.d/47-bmi30-uplink-address.conf':
                   '[Unit]\nWants=bmi30-uplink-address.service bmi30-uplink-address-observe.timer\nAfter=bmi30-uplink-address.service\n'}
    return {**{k:v.encode() for k,v in payload.items()}, LIB+'/addressing.py':Path(__file__).read_bytes()}


def serial(root):
    for rel in ('proc/device-tree/serial-number','sys/firmware/devicetree/base/serial-number'):
        p=root/rel
        if p.is_file():
            return board_serial(p.read_bytes().strip(b'\x00\r\n ').decode())
    raise ValueError('physical CM5 serial unavailable')


def board_serial(value):
    if not isinstance(value,str) or not re.fullmatch('[0-9a-fA-F]{16}',value) or not int(value,16):
        raise ValueError('invalid physical CM5 serial')
    return value.lower()


def choose_address(owner, node, used, previous=None):
    """Use a stable permutation of private /24s. A valid prior choice has priority."""
    digest=hashlib.sha256(('BMI30/AP/v1/'+board_serial(owner)).encode()).digest()
    occupied=[ipaddress.IPv4Network(x,strict=False) for x in used]
    if previous:
        old=ipaddress.IPv4Interface(previous)
        if old.network.prefixlen==24 and old.ip.is_private and not any(old.network.overlaps(n) for n in occupied):
            host=node if type(node) is int and 1<=node<=254 else int(old.ip)-int(old.network.network_address)
            return str(ipaddress.IPv4Interface((int(old.network.network_address)+host,24)))
    last=node if type(node) is int and 1<=node<=254 else int.from_bytes(digest[4:6],'big')%254+1
    # Odd stride visits each of the 65536 IPv4 /24s under 10/8 exactly once.
    start=int.from_bytes(digest[:2],'big')
    stride=int.from_bytes(digest[2:4],'big')|1
    for pool,size in ((0x0a000000,65536),(0xac100000,4096),(0xc0a80000,256)):
        for offset in range(size):
            index=(start+offset*stride)%size
            value=ipaddress.IPv4Interface((pool+256*index+last,24))
            if not any(value.network.overlaps(n) for n in occupied):
                return str(value)
    raise ValueError('no IPv4 private /24 available')


def safe_path(root, rel):
    path=root/rel
    if path.resolve()!=path:
        raise ValueError('indirect addressing path')
    if path.exists() and (not path.is_file() or path.stat().st_nlink!=1):
        raise ValueError('irregular addressing file')
    return path


def directory_sync(path):
    if os.name=='posix':
        fd=os.open(path,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(fd)
        finally:os.close(fd)


def atomic(path, data, mode=0o600):
    path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    old=path.stat() if path.exists() else None
    if data is None:
        if old:path.unlink();directory_sync(path.parent)
        return
    if old and path.read_bytes()==data:return
    fd,tmp=tempfile.mkstemp(prefix='.bmi30-address-',dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as f:
            if os.name=='posix':
                if old:os.fchown(f.fileno(),old.st_uid,old.st_gid)
                os.fchmod(f.fileno(),stat.S_IMODE(old.st_mode) if old else mode)
            f.write(data);f.flush();os.fsync(f.fileno())
        os.replace(tmp,path);directory_sync(path.parent)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)


def packed(value):
    return (json.dumps(value,ensure_ascii=False,indent=2)+'\n').encode()


def read_json(root,rel):
    p=safe_path(root,rel)
    return json.loads(p.read_bytes()) if p.is_file() else {}


@contextlib.contextmanager
def locked(root):
    p=safe_path(root,STATE+'/address.lock')
    p.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    with p.open('a+b') as handle:
        if os.name=='posix':
            import fcntl
            fcntl.flock(handle,fcntl.LOCK_EX)
        yield


def local_json(port, endpoint):
    c=http.client.HTTPConnection('127.0.0.1',port,timeout=2)
    try:
        c.request('GET',endpoint)
        response=c.getresponse()
        return json.loads(response.read(3_000_000)) if response.status==200 else {}
    except (OSError,ValueError,http.client.HTTPException):
        return {}
    finally:c.close()


def own_id(owner):
    return 'BMI30-'+owner[-9:].upper()


def observation(owner, routing, core, routes):
    loc=routing.get('local') or {}
    mine=own_id(owner)
    node=None
    if loc.get('id')==mine:
        sync=core.get('sync') or {}
        n=sync.get('local_node_id',sync.get('device_id'))
        if (core.get('ok') is True and not core.get('stale') and
                (core.get('connection') or {}).get('connected') is True and
                type(n) is int and 1<=n<=254 and loc.get('rs485_id')==n and
                sync.get('device_id',n)==n and sync.get('role')==loc.get('role') and
                re.fullmatch(r'[0-9A-Fa-f]{24}',str(loc.get('stm32_uid96','')))):
            node=n
    occupied=set()
    for route in routes:
        if route.get('dev') in ('wlan0ap','lo') or not route.get('dst') or route.get('dst')=='default':
            continue
        try:
            net=ipaddress.IPv4Network(route['dst'],strict=False)
            if net.prefixlen:occupied.add(str(net))
        except ValueError:pass
    if loc.get('id')==mine:
        for peer in routing.get('nodes',[]):
            if peer.get('id')==mine:continue
            try:occupied.add(str(ipaddress.IPv4Interface(peer['ap']['address']).network))
            except (ValueError,TypeError,KeyError):pass
    return node,sorted(occupied)


def observe(root=Path('/')):
    root=Path(root).resolve()
    if root!=Path('/'):return {'state':'requires-live-board'}
    owner=serial(root)
    routes=subprocess.run(['ip','-j','-4','route','show'],capture_output=True,check=True,timeout=5)
    routing=local_json(8791,'/status')
    local=routing.get('local') or {}
    node,seen=observation(owner,routing,local_json(8765,'/api/status'),json.loads(routes.stdout))
    with locked(root):
        rel=STATE+'/observations-'+owner+'.json'
        data=read_json(root,rel)
        # Bound history to the recent distinct networks. Known collisions never
        # renumber the working AP during this session.
        used=list(dict.fromkeys(seen+[x for x in data.get('used',[]) if x not in seen]))[:256]
        ap_uuid=local.get('ap_uuid') if local.get('id')==own_id(owner) else None
        if not isinstance(ap_uuid,str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',ap_uuid):
            ap_uuid=data.get('ap_uuid')
        filename=data.get('ap_file')
        if ap_uuid:
            result=subprocess.run(['nmcli','-t','--escape','no','-f','UUID,FILENAME','connection','show'],
                                  capture_output=True,text=True,timeout=6)
            for row in result.stdout.splitlines():
                uid,_,name=row.partition(':')
                if uid==ap_uuid and Path(name).parent==root/PROFILES and Path(name).is_file():
                    filename=Path(name).name
        data={'owner':owner,'node':node or data.get('node'),'used':used,'ap_uuid':ap_uuid,'ap_file':filename}
        atomic(safe_path(root,rel),packed(data))
        return {'state':'observed','rs485_id':data['node'],'networks':len(used)}


def parse_profile(raw):
    p=configparser.ConfigParser(interpolation=None,strict=False)
    p.read_string(raw.decode())
    return p


def profiles(root, owner, preference, filename=None):
    directory=root/PROFILES
    own=[]
    known=[]
    if not directory.is_dir():return own,known
    if directory.resolve()!=directory:raise ValueError('indirect NetworkManager profile directory')
    names={own_id(owner),'BMI30-'+owner.upper()}
    custom=read_json(root,PREPARED).get('hotspot_ssid')
    if isinstance(custom,str):names.add(custom.upper())
    for path in sorted(directory.iterdir()):
        if path.is_symlink() or not path.is_file() or path.name.startswith('.') or path.name.endswith('~'):continue
        try:p=parse_profile(path.read_bytes())
        except (UnicodeError,configparser.Error):continue
        wifi=next((k for k in ('wifi','802-11-wireless') if p.has_section(k)),None)
        if wifi and p.get(wifi,'mode',fallback='infrastructure')=='ap':
            interface=p.get('connection','interface-name',fallback='wlan0ap')
            if interface!='wlan0ap' or p.get('ipv4','method',fallback='')!='shared':continue
            uid=p.get('connection','uuid',fallback='')
            name=p.get(wifi,'ssid',fallback='').upper()
            if uid and (uid==preference or name in names):
                own.append((path.relative_to(root).as_posix(),p))
        elif p.has_section('ipv4'):
            for key,raw in p['ipv4'].items():
                if re.fullmatch(r'address\d+',key):
                    try:known.append(str(ipaddress.IPv4Interface(raw.split(',')[0]).network))
                    except ValueError:pass
    preferred=[entry for entry in own if entry[1].get('connection','uuid')==preference]
    exact=[entry for entry in preferred if Path(entry[0]).name==filename]
    selected=exact or preferred or own
    if len(selected)>1:raise ValueError('ambiguous access point keyfiles without an active NetworkManager owner')
    return selected,known


def private_address(raw):
    ip=ipaddress.IPv4Interface(raw)
    if not any(ip.ip in ipaddress.IPv4Network(n) for n in ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16')):
        raise ValueError('expected private hotspot address')
    return ip


def dns_key(line):
    # Keep directives for unrelated hosts and Ethernet untouched. The product
    # generates at most one fixed v4 address per alias/list of aliases.
    match=re.fullmatch(r'(\s*address\s*=\s*/[^\r\n]+/)([0-9.]+)(\s*)',line)
    return match.groups() if match else None


def dhcp_range(value, old, target):
    lo,sep,hi=value.partition(',')
    if not sep:raise ValueError('invalid fixed DHCP range')
    first,last=ipaddress.IPv4Address(lo.strip()),ipaddress.IPv4Address(hi.strip())
    if not (first in old and last in old and first<=last):raise ValueError('foreign DHCP range')
    n=int(target.network.network_address)
    a=max(1,int(first)-int(old.network_address));b=min(254,int(last)-int(old.network_address))
    gateway=int(target.ip)-n
    candidates=[(a,min(b,gateway-1)),(max(a,gateway+1),b)]
    possible=[(l,h) for l,h in candidates if l<=h]
    if not possible:raise ValueError('no DHCP lease range after gateway migration')
    l,h=max(possible,key=lambda pair:pair[1]-pair[0])
    return f'{ipaddress.IPv4Address(n+l)},{ipaddress.IPv4Address(n+h)}'


def plan(root, owner, chosen, selected_profiles):
    cfg=read_json(root,NET)
    old=[private_address(cfg['ap_address'])]
    retained=read_json(root,RETAIN)
    if 'cidr' in retained:old.append(private_address(retained['cidr']))
    target=private_address(chosen)
    changes=[]
    def add(rel,kind,key,before,after):
        if before!=after:changes.append({'path':rel,'kind':kind,'key':key,'before':before,'after':after})
    for rel,key in ((NET,'ap_address'),(RETAIN,'cidr')):
        add(rel,'json',key,read_json(root,rel).get(key),chosen)
    for rel,key in ((PREPARED,'hotspot_ip'),(ACCESS,'ap_address'),(ACCESS,'ap_ip'),(ACCESS,'ap_cidr'),
                    (ACCESS,'hotspot_ip'),(ACCESS,'hotspot_cidr')):
        payload=read_json(root,rel)
        if key in payload:
            src=private_address(payload[key]);old.append(src)
            add(rel,'json',key,payload[key],chosen if '/' in payload[key] else str(target.ip))
    for rel,p in selected_profiles:
        original=p.get('ipv4','address1',fallback=None)
        if original:
            head,separator,trailing=original.partition(',')
            old_net=private_address(head)
            old.append(old_net)
            if separator and trailing not in ('','0.0.0.0'):
                raise ValueError('shared access point has an explicit route gateway')
        else:old_net=old[0];separator=trailing=''
        add(rel,'profile','address1',original,chosen+separator+trailing)
        lease=p.get('ipv4','shared-dhcp-range',fallback=None)
        if lease:add(rel,'profile','shared-dhcp-range',lease,dhcp_range(lease,old_net.network,target))
    previous_ips={str(n.ip) for n in old}
    for rel in DNS_FILES:
        path=safe_path(root,rel)
        if not path.is_file():continue
        seen=set()
        for line in path.read_text().splitlines():
            match=dns_key(line)
            if not match or match[1] not in previous_ips:continue
            key=match[0].strip()
            if key in seen:raise ValueError('duplicate captive DNS alias')
            seen.add(key);add(rel,'dns',key,match[1],str(target.ip))
    return changes


def valid_rel(change):
    rel=change['path'];kind=change['kind'];key=change['key']
    if kind=='json':
        return key in {NET:('ap_address',),RETAIN:('cidr',),PREPARED:('hotspot_ip',),
                       ACCESS:('ap_address','ap_ip','ap_cidr','hotspot_ip','hotspot_cidr')}.get(rel,())
    if kind=='profile':
        return Path(rel).parent.as_posix()==PROFILES and key in ('address1','shared-dhcp-range')
    return kind=='dns' and rel in DNS_FILES and key.startswith('address') and key.endswith('/')


def edit(raw,c,reverse):
    if not valid_rel(c):raise ValueError('invalid address transaction member')
    src=c['after' if reverse else 'before']; dst=c['before' if reverse else 'after']
    key=c['key']
    if c['kind']=='json':
        data=json.loads(raw or b'{}');cur=data.get(key)
        if cur==dst:return raw
        if cur!=src:raise ValueError('address field changed independently')
        if dst is None:data.pop(key,None)
        else:data[key]=dst
        return packed(data)
    text=raw.decode()
    if c['kind']=='dns':
        lines=text.splitlines(keepends=True)
        matches=[(i,m) for i,l in enumerate(lines) if (m:=dns_key(l.rstrip('\r\n'))) and m[0].strip()==key]
        if len(matches)!=1:raise ValueError('captive DNS alias changed')
        i,m=matches[0]
        if m[1]==dst:return raw
        if m[1]!=src:raise ValueError('captive DNS address changed')
        lines[i]=m[0]+dst+m[2]+lines[i][len(lines[i].rstrip('\r\n')):]
        return ''.join(lines).encode()
    sections=list(re.finditer(r'(?m)^\[ipv4\][ \t]*\r?\n(?:^(?!\[)[^\n]*\n?)*',text))
    if len(sections)!=1:raise ValueError('expected single IPv4 keyfile section')
    section=sections[0]
    part=section.group()
    lines=list(re.finditer(r'(?m)^([ \t]*'+re.escape(key)+r'[ \t]*=[ \t]*)([^\r\n]*)(\r?\n|$)',part))
    if len(lines)>1:raise ValueError('duplicate address field')
    row=lines[0] if lines else None
    cur=row[2] if row else None
    if cur==dst:return raw
    if cur!=src:raise ValueError('shared network profile was modified')
    if row:
        replacement=row[1]+dst+row[3] if dst is not None else ''
        part=part[:row.start()]+replacement+part[row.end():]
    else:
        end='\r\n' if '\r\n' in part else '\n'
        if not part.endswith('\n'):part+=end
        part+=key+'='+dst+end
    return (text[:section.start()]+part+text[section.end():]).encode()


def apply_changes(root, operations, reverse, created):
    staged={}
    for c in (reversed(operations) if reverse else operations):
        path=safe_path(root,c['path'])
        if path not in staged:staged[path]=path.read_bytes() if path.is_file() else None
        staged[path]=edit(staged[path],c,reverse)
    for path,data in staged.items():
        if reverse and path.relative_to(root).as_posix() in created and data and not json.loads(data):
            data=None
        atomic(path,data)


def ready(root):
    if root!=Path('/'):return
    state=subprocess.run(['systemctl','is-active','NetworkManager.service'],text=True,capture_output=True,timeout=5).stdout.strip()
    if state not in ('inactive','failed'):
        raise RuntimeError('address transition deferred until pre-NetworkManager boot')


def prepare(root=Path('/'), owner=None):
    root=Path(root).resolve();ready(root)
    owner=board_serial(owner) if owner is not None else serial(root)
    if (root/'etc/bmi30-usb-known-station-only').exists():return {'state':'station-only'}
    with locked(root):
        rel=STATE+'/receipt-'+owner+'.json';rec=read_json(root,rel)
        # A newly adopted board never applies another board's journal.
        cfg=read_json(root,NET)
        if cfg.get('id','').upper() not in (own_id(owner),'BMI30-'+owner.upper()):
            return {'state':'waiting-for-own-network-identity'}
        if rec.get('pending'):
            pending=rec['pending']
            apply_changes(root,pending['changes'],False,[])
            rec['history'].append(pending);rec['current']=pending['target'];rec.pop('pending')
            atomic(safe_path(root,rel),packed(rec))
        obs=read_json(root,STATE+'/observations-'+owner+'.json')
        own,known=profiles(root,owner,obs.get('ap_uuid'),obs.get('ap_file'))
        if not own:
            # A freshly cloned medium may let the AP bootstrap create its initial
            # profile later from the migrated retained address.
            if not (root/'usr/local/bin/bmi30-hotspot.sh').is_file():
                raise ValueError('no physical-board access point profile or bootstrap')
        chosen=choose_address(owner,obs.get('node'),set(obs.get('used',[]))|set(known),rec.get('current'))
        changes=plan(root,owner,chosen,own)
        if not rec:rec={'owner':owner,'history':[]}
        if not changes and rec.get('current')==chosen:return {'state':'unchanged','cidr':chosen}
        created=[c['path'] for c in changes if not safe_path(root,c['path']).exists()]
        op={'target':chosen,'changes':changes,'created':created}
        rec['pending']=op;atomic(safe_path(root,rel),packed(rec))
        apply_changes(root,changes,False,created)
        rec.pop('pending');rec['history'].append(op);rec['current']=chosen
        atomic(safe_path(root,rel),packed(rec))
        return {'state':'prepared','cidr':chosen}


def rollback(root=Path('/'), owner=None):
    root=Path(root).resolve()
    if owner is None:
        try:owner=serial(root)
        except ValueError:
            if root!=Path('/'):return {'state':'no-physical-owner'}
            raise
    owner=board_serial(owner);rel=STATE+'/receipt-'+owner+'.json'
    if not safe_path(root,rel).exists():return {'state':'no-own-address-receipt'}
    # Explicit uninstall may run before the owner can reboot. Restore the
    # on-disk fields only; active NM connections and the kernel stay untouched.
    # The generic release selector calls the identical restore before NM.
    with locked(root):
        rec=read_json(root,rel)
        if rec.get('owner')!=owner:raise ValueError('wrong address receipt owner')
        if read_json(root,NET).get('id','').upper() not in (own_id(owner),'BMI30-'+owner.upper()):
            return {'state':'different-network-identity'}
        if rec.get('pending'):
            op=rec.pop('pending');apply_changes(root,op['changes'],True,op['created'])
            atomic(safe_path(root,rel),packed(rec))
        while rec['history']:
            op=rec['history'][-1]
            apply_changes(root,op['changes'],True,op['created']);rec['history'].pop()
            atomic(safe_path(root,rel),packed(rec))
        atomic(safe_path(root,rel),None)
        return {'state':'restored'}


def main(argv):
    if argv not in (['prepare'],['observe']):raise ValueError('expected prepare or observe')
    sys.path.insert(0,str(Path(__file__).resolve().parent))
    from uplink_runtime import selected
    root=Path('/')
    if not selected(root):
        return rollback(root) if argv==['prepare'] else {'state':'inactive-release'}
    return prepare(root) if argv==['prepare'] else observe(root)


if __name__=='__main__':
    print(json.dumps(main(sys.argv[1:])))
