"""Prepare CM5 primary-AP / virtual-STA names before NetworkManager starts.

Only kernel state, an owned runtime NM hold and a private /run receipt change. Existing
profiles, credentials and persistent device identity are never rewritten.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time

import ap_policy

STATUS=Path('/run/bmi30-radio-layout/status.json')
STA_HOLD=Path('/run/NetworkManager/conf.d/90-bmi30-ap-first.conf')
STA_HOLD_BYTES=b'[device-bmi30-ap-first]\nmatch-device=interface-name:wlan0\nmanaged=0\n'
STOP=False

class LayoutError(RuntimeError):pass

def need(value,code):
    if not value:raise LayoutError(code)

def valid_mac(value):
    return bool(re.fullmatch(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}',value)
        and int(value.replace(':',''),16) and not int(value[:2],16)&1)

def parse_interfaces(raw):
    rows=[];phys=set();unnamed=[];current=None;phy=None
    for line in raw.splitlines():
        text=line.strip()
        if text.startswith('phy#'):phy='phy'+text[4:];phys.add(phy);current=None
        elif text.startswith('Interface '):
            current={'name':text[10:],'phy':phy};rows.append(current)
        elif text.startswith('Unnamed/non-netdev'):current=None
        elif text.startswith('addr '):
            if current is None:unnamed.append(text[5:].lower())
            else:current['mac']=text[5:].lower()
        elif current is not None:
            for key,prefix in (('index','ifindex '),('wdev','wdev '),('type','type ')):
                if text.startswith(prefix):current[key]=int(text[len(prefix):],0) if key!='type' else text[len(prefix):]
    need(len(phys)==1 and all(set(x)=={'name','phy','mac','index','wdev','type'} for x in rows),'single_complete_PHY_required')
    return rows,unnamed,next(iter(phys))

def supports_roles(raw):
    if 'valid interface combinations:' not in raw:return False
    block=raw.split('valid interface combinations:',1)[1].split('Device supports',1)[0]
    for combination in re.split(r'\n\s*\*',block):
        if (re.search(r'#\{\s*managed\s*\}\s*<=\s*[1-9]',combination)
                and re.search(r'#\{\s*AP\s*\}\s*<=\s*[1-9]',combination)
                and re.search(r'total\s*<=\s*[2-9]',combination)):
            return True
    return False

def ap_mac(factory,serial,occupied):
    for salt in range(32):
        raw=bytearray(hashlib.sha256(('BMI30-primary-AP:'+serial+':'+factory+':'+str(salt)).encode()).digest()[:6])
        raw[0]=(raw[0]|2)&254;candidate=':'.join(f'{v:02x}' for v in raw)
        if candidate!=factory and candidate not in occupied:return candidate
    raise LayoutError('unique_AP_MAC_unavailable')

class Kernel:
    def run(self,args,check=True):
        self.last_command=args[:4];self.last_returncode=None
        p=subprocess.run(args,capture_output=True,text=True,timeout=2,env={**os.environ,'LC_ALL':'C'})
        self.last_returncode=p.returncode
        if check:need(p.returncode==0,'radio_command_failed')
        return p.stdout.strip()

    def nm_active(self):
        return self.run(['systemctl','show','NetworkManager.service','-p','ActiveState','--value']) not in ('inactive','failed')

    def interface(self,name):
        # Capture ownership independently of slow/full DT/permanent-MAC probes.
        rows,_,_=parse_interfaces(self.run(['iw','dev']))
        return next((row for row in rows if row['name']==name),None)

    def profiles(self):
        result={};directory=Path('/etc/NetworkManager/system-connections')
        for path in sorted(directory.iterdir()):
            need(not path.is_symlink(),'profile_symlink_refused')
            if path.is_file():result[path.name]=hashlib.sha256(path.read_bytes()).hexdigest()
        return result

    def probe(self):
        rows,unnamed,phy=parse_interfaces(self.run(['iw','dev']))
        primary=[row for row in rows if row['wdev']==1];need(len(primary)==1,'physical_primary_wdev_required')
        physical=primary[0];net=Path('/sys/class/net')/physical['name'];device=net/'device'
        factory=[]
        for name in ('local-mac-address','mac-address'):
            path=device/'of_node'/name
            if path.exists():
                raw=path.read_bytes();need(len(raw)==6,'factory_MAC_length');factory.append(':'.join(f'{v:02x}' for v in raw))
        need(factory and len(set(factory))==1 and valid_mac(factory[0]),'DT_factory_MAC_required')
        try:permanent=self.run(['ethtool','-P',physical['name']],check=False)
        except FileNotFoundError:permanent=''
        found=re.fullmatch(r'Permanent address:\s*((?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2})',permanent)
        need(found is not None and found[1].lower()==factory[0],'permanent_MAC_mismatch')
        occupied={p.read_text().strip().lower() for p in Path('/sys/class/net').glob('*/address')}
        return {'model':Path('/proc/device-tree/model').read_text().rstrip('\0\n'),
            'serial':Path('/proc/device-tree/serial-number').read_text().strip('\0\n '),
            'driver':(device/'driver').resolve().name,'bus':(device/'subsystem').resolve().name,
            'phy':phy,'interfaces':rows,'unnamed_macs':unnamed,'factory_mac':factory[0],
            'primary_phy':(net/'phy80211').resolve().name,'occupied':occupied,
            'combinations':self.run(['iw','phy',phy,'info']),
            'primary_up':bool(int((net/'flags').read_text().strip(),16)&1)}

    def receipt(self,value):
        parent=STATUS.parent
        if not parent.exists():parent.mkdir(mode=0o700)
        need(not parent.is_symlink() and parent.stat().st_uid==0 and parent.stat().st_mode&0o777==0o700,'private_receipt_directory')
        need(not STATUS.is_symlink(),'receipt_symlink_refused')
        temporary=parent/('status.new-'+str(os.getpid()))
        fd=os.open(temporary,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600)
        try:
            with os.fdopen(fd,'w') as out:json.dump(value,out,sort_keys=True);out.write('\n');out.flush();os.fsync(out.fileno())
            os.replace(temporary,STATUS)
        finally:
            if temporary.exists():temporary.unlink()

    def hold_sta(self,enabled=True):
        # [device].managed is overridable by nmcli after AP readiness. Never
        # use keyfile.unmanaged-devices, which would also prevent that handoff.
        path=STA_HOLD
        for parent in reversed(path.parents):
            if not parent.exists():parent.mkdir(mode=0o755)
            info=parent.lstat()
            need(not parent.is_symlink() and info.st_uid==0 and not info.st_mode&0o022,'STA_hold_directory_untrusted')
        if path.exists() or path.is_symlink():
            info=path.lstat()
            need(not path.is_symlink() and info.st_uid==0 and info.st_gid==0 and info.st_nlink==1
                and info.st_mode&0o777==0o644 and path.read_bytes()==STA_HOLD_BYTES,'foreign_STA_hold_refused')
            if not enabled:path.unlink()
            return
        if not enabled:return
        temporary=path.with_name('.'+path.name+'.new-'+str(os.getpid()))
        fd=os.open(temporary,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o644)
        try:
            with os.fdopen(fd,'wb') as out:out.write(STA_HOLD_BYTES);out.flush();os.fsync(out.fileno())
            os.chmod(temporary,0o644);os.replace(temporary,path)
        finally:
            if temporary.exists():temporary.unlink()

def hardware(probe):
    need(probe['model'].startswith('Raspberry Pi Compute Module 5'),'CM5_required')
    need(re.fullmatch('[0-9a-fA-F]{16}',probe['serial']) and int(probe['serial'],16),'physical_serial_required')
    need(probe['driver']=='brcmfmac' and probe['bus']=='sdio' and probe['primary_phy']==probe['phy'],'brcmfmac_SDIO_required')
    need(supports_roles(probe['combinations']),'AP_STA_combination_required')

def role_checks(probe):
    rows={r['name']:r for r in probe['interfaces']}
    if set(rows)!={'wlan0','wlan0ap'}:return {'logical_names_exact':False}
    ap,sta=rows['wlan0ap'],rows['wlan0'];factory=probe['factory_mac']
    occupied=probe['occupied']-{ap['mac'],sta['mac']}
    expected=ap_mac(factory,probe['serial'],occupied|set(probe['unnamed_macs']))
    return {'logical_names_exact':True,'primary_wdev_exact':ap['wdev']==1,
        'STA_is_distinct_VIF':sta['wdev']!=1 and ap['index']!=sta['index'],
        'primary_type_AP':ap['type']=='AP','STA_type_managed':sta['type']=='managed',
        'same_PHY':ap['phy']==sta['phy']==probe['phy'],
        'STA_MAC_matches_factory':sta['mac']==factory,'AP_MAC_matches_derived':ap['mac']==expected}

def exact_layout(probe):return all(role_checks(probe).values())

def prepare(kernel=None):
    if not ap_policy.hotspot_required():return {'ok':True,'enabled':False,'changed':False}
    k=kernel or Kernel();deadline=time.monotonic()+10
    while True:
        try:before=k.probe();break
        except (LayoutError,FileNotFoundError):
            if time.monotonic()>=deadline:raise LayoutError('primary_radio_ready_timeout')
            time.sleep(.25)
    hardware(before)
    if exact_layout(before):
        if not k.nm_active():k.hold_sta()
        result={'ok':True,'enabled':True,'changed':False,'layout':'primary-AP-virtual-STA'};k.receipt(result);return result
    need(not k.nm_active(),'NetworkManager_active_layout_refused')
    rows=before['interfaces'];need(len(rows)==1 and rows[0]['name']=='wlan0' and rows[0]['wdev']==1
        and rows[0]['type']=='managed' and rows[0]['mac']==before['factory_mac'],'untouched_primary_STA_required')
    original=rows[0];factory=before['factory_mac'];profile_hashes=k.profiles()
    derived=ap_mac(factory,before['serial'],before['occupied']|set(before['unnamed_macs']))
    renamed=False;created=None;phase='lower_primary';add_failure=None;add_diagnostic={};readback={}
    try:
        need(not STOP,'radio_layout_interrupted')
        k.run(['ip','link','set','wlan0','down'])
        phase='rename_primary'
        k.run(['ip','link','set','wlan0','name','wlan0ap']);renamed=True
        phase='assign_AP_MAC'
        k.run(['ip','link','set','wlan0ap','address',derived])
        phase='set_primary_AP_type'
        k.run(['iw','dev','wlan0ap','set','type','__ap'])
        # brcmfmac ndo_open initializes the dongle before creating a second
        # firmware BSS. Renaming/type selection while DOWN does not do this.
        phase='initialize_primary_AP'
        k.run(['ip','link','set','wlan0ap','up'])
        phase='create_virtual_STA'
        try:
            k.run(['iw','phy',before['phy'],'interface','add','wlan0','type','managed','addr',factory])
        except BaseException as error:
            add_failure=error
            add_diagnostic={'failed_command':getattr(k,'last_command',[])[:4],'returncode':getattr(k,'last_returncode',None)}
            raise
        finally:
            # Also capture a successful kernel add whose CLI timed out while
            # receiving its ACK. No full hardware probe can intervene here.
            capture_by=time.monotonic()+2
            while True:
                try:created=k.interface('wlan0')
                except Exception:created=None
                if created is not None:break
                if time.monotonic()>=capture_by:
                    if add_failure is not None:break
                    raise LayoutError('virtual_STA_identity_timeout')
                time.sleep(.1)
        need(created is not None,'virtual_STA_creation_failed')
        need(created['wdev']!=1 and created['index']!=original['index'] and created['phy']==before['phy'],'virtual_STA_identity_invalid')
        need(not STOP,'radio_layout_interrupted')
        phase='verify_role_layout'
        after=k.probe()
        checks=role_checks(after)
        checks['captured_kernel_IDs_match']=(any(r['name']=='wlan0ap' and (r['index'],r['wdev'])==(original['index'],1) for r in after['interfaces'])
            and any(r['name']=='wlan0' and (r['index'],r['wdev'])==(created['index'],created['wdev']) for r in after['interfaces']))
        readback={'role_checks':checks,'interfaces':after['interfaces'],'unnamed_MACs':after['unnamed_macs'],
            'requested_AP_MAC':derived,'factory_STA_MAC':factory}
        # Some firmware revisions may return an address different from the
        # requested VIF MAC. Repair only that isolated mismatch while DOWN;
        # every other role/identity mismatch remains a transaction failure.
        if (checks.get('STA_MAC_matches_factory') is False
                and all(value for key,value in checks.items() if key!='STA_MAC_matches_factory')):
            phase='restore_virtual_STA_factory_MAC'
            k.run(['ip','link','set','wlan0','down'])
            k.run(['ip','link','set','wlan0','address',factory])
            after=k.probe();readback['after_STA_MAC_repair']=after['interfaces']
            readback['after_STA_MAC_repair_checks']=role_checks(after)
        need(exact_layout(after) and next(r for r in after['interfaces'] if r['name']=='wlan0ap')['index']==original['index']
            and any(r['name']=='wlan0' and (r['index'],r['wdev'])==(created['index'],created['wdev']) for r in after['interfaces']),
            'role_layout_readback_failed')
        need(not STOP,'radio_layout_interrupted')
        phase='verify_pre_NM_preservation'
        need(not k.nm_active() and k.profiles()==profile_hashes,'pre_NM_preservation_failed')
        phase='hold_STA_before_AP';k.hold_sta()
        result={'ok':True,'enabled':True,'changed':True,'layout':'primary-AP-virtual-STA',
            'factory_STA_MAC_preserved':True,'primary_ifindex_preserved':True,'profile_bytes_unchanged':True}
        k.receipt(result);return result
    except BaseException as failure:
        cause=str(failure);cause=cause if re.fullmatch('[A-Za-z0-9_]{1,96}',cause) else type(failure).__name__
        diagnostic={'stage':phase,'cause':cause,'failed_command':getattr(k,'last_command',[])[:4],
            'returncode':getattr(k,'last_returncode',None)}
        if failure is add_failure:diagnostic.update(add_diagnostic)
        diagnostic.update(readback)
        # Delete only the VIF created in this transaction, identified by both
        # kernel IDs; a pre-existing or externally replaced interface survives.
        rollback=[]
        try:k.hold_sta(False)
        except Exception:rollback.append('STA_hold_cleanup_failed')
        try:
            current=k.probe();sta=next((r for r in current['interfaces'] if r['name']=='wlan0' and r['wdev']!=1),None)
            if sta is not None:
                need(created is not None and (sta['index'],sta['wdev'])==(created['index'],created['wdev']),'foreign_VIF_rollback_refused')
                k.run(['iw','dev','wlan0','del'])
            physical=next((r for r in k.probe()['interfaces'] if r['wdev']==1),None)
            need(physical is not None and physical['index']==original['index'] and physical['name'] in ('wlan0','wlan0ap'),'primary_rollback_identity')
            if physical['name']=='wlan0ap':
                k.run(['ip','link','set','wlan0ap','down']);k.run(['iw','dev','wlan0ap','set','type','managed'])
                k.run(['ip','link','set','wlan0ap','address',factory]);k.run(['ip','link','set','wlan0ap','name','wlan0'])
            k.run(['ip','link','set','wlan0','up' if before['primary_up'] else 'down'])
            final=k.probe();need(final['interfaces']==before['interfaces'] and k.profiles()==profile_hashes,'legacy_layout_rollback_failed')
        except Exception:rollback.append('legacy_layout_rollback_failed')
        k.receipt({'ok':False,'enabled':True,'rollback_verified':not rollback,'error':'radio_layout_failed',**diagnostic})
        if rollback:raise LayoutError('radio_layout_failed_rollback_incomplete') from failure
        raise LayoutError('radio_layout_failed_legacy_restored') from failure

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--prepare',action='store_true',required=True);parser.parse_args()
    need(os.geteuid()==0,'root_required')
    def interrupted(*_):
        global STOP
        STOP=True
    signal.signal(signal.SIGTERM,interrupted)
    try:print(json.dumps(prepare(),sort_keys=True));return 0
    except Exception as error:
        code=str(error);code=code if re.fullmatch('[A-Za-z0-9_]{1,96}',code) else 'radio_layout_failed'
        print(json.dumps({'ok':False,'error':code}));return 1
if __name__=='__main__':raise SystemExit(main())
