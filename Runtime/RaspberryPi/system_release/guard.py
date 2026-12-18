"""Read-only checks for system copies and portal-only updates on BMI30 Linux."""
import argparse
import gzip
import json
import os
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0,str(Path(__file__).resolve().parent))
import release as pack

DIRECTORY = Path(__file__).resolve().parent
PORTAL_COPY = 'usr/local/bin/bmi30-hotspot-info-server.py'
UNIT_DIR = 'etc/systemd/system/'
WANTS = UNIT_DIR+'multi-user.target.wants/'
MEDIA_UNIT = 'bmi30-usb-adopt.service'
ENV = 'home/techaid/Documents/host/bmi30_firmware_release.env'
ACTIVE = 'home/techaid/Documents/host/bmi30_active_runtime/project/hotspot_info_server.py'


def catalog(folder=DIRECTORY):
    meta = json.loads((folder/'release.json').read_bytes())
    data = json.loads(gzip.decompress((folder/'services.json.gz').read_bytes()))
    pack.need(data['versions']==meta['versions'] and data['profiles'].keys()==meta['profiles'].keys(),
              'Wrong service manifest')
    for key,p in data['profiles'].items():
        pack.need(pack.sha(pack.encode(p))==meta['profiles'][key]['sha256'],'Changed profile '+key)
        pack.check_profile(p)
    return data


def media_only(name):
    return name.endswith('/05-bmi30-usb-adopt.conf') or name in (UNIT_DIR+MEDIA_UNIT,WANTS+MEDIA_UNIT)


def topology(root):
    base = root/UNIT_DIR
    patterns = ('bmi30*.service','bmi30*.timer','bmi30*.socket','bmi30*.path','bmi30*.target',
                '*.wants/bmi30*','*.requires/bmi30*','bmi30*.d/*.conf','*.d/*bmi30*.conf')
    return {f.relative_to(root).as_posix() for pattern in patterns for f in base.glob(pattern)
            if f.is_symlink() or f.is_file()}


def service_profile(p, *, copy=False, update=False):
    """Media-specific hooks get checked separately after the target is prepared."""
    if not (copy or update):
        return p
    def retain(name):
        return (not copy or not media_only(name)) and (not update or name!=PORTAL_COPY)
    out = {**p,'files':{n:m for n,m in p['files'].items() if retain(n)},
           'links':{n:m for n,m in p['links'].items() if retain(n)}}
    if copy:
        out.update(medium='emmc',units={n:v for n,v in p['units'].items() if n!=MEDIA_UNIT})
    return out


def check_target(root, p, *, medium=None, update=False, ownership=True):
    root = Path(root).absolute()
    profile = service_profile(p, copy=medium is not None, update=update)
    problems = list(pack.differences(root,profile,ownership=ownership))
    expected = set(profile['files']) | set(profile['links'])
    actual = topology(root)
    unexpected = [n for n in actual-expected if medium is None or not media_only(n)]
    problems.extend(sorted(unexpected))
    if medium=='emmc':
        problems.extend(n for n in actual if media_only(n))
    if medium=='usb':
        for name in (UNIT_DIR+MEDIA_UNIT,WANTS+MEDIA_UNIT,
                     UNIT_DIR+'bmi30-core.service.d/05-bmi30-usb-adopt.conf',
                     UNIT_DIR+'bmi30-hotspot-info.service.d/05-bmi30-usb-adopt.conf'):
            if name not in actual:
                problems.append(name)
        link = root/WANTS/MEDIA_UNIT
        if not link.is_symlink() or os.readlink(link) not in ('../'+MEDIA_UNIT,'/'+UNIT_DIR+MEDIA_UNIT):
            problems.append(WANTS+MEDIA_UNIT)
        for n in actual:
            if media_only(n) and not n.startswith(WANTS):
                f = root/n
                if f.resolve()!=f or not f.is_file() or f.stat().st_size==0:
                    problems.append(n)
                elif n.endswith('.conf') and not {'Requires=bmi30-usb-adopt.service',
                        'After=bmi30-usb-adopt.service'}.issubset(f.read_text().splitlines()):
                    problems.append(n)
    pack.need(not problems,'Missing, changed or unexpected service assets: '+', '.join(problems[:12]))


def check_portal(root, digest=None):
    root = Path(root).absolute()
    env = root/ENV
    portal = root/ACTIVE
    pack.need(env.resolve()==env and portal.resolve().is_relative_to(root) and portal.is_file(),
              'Unsafe or missing active portal')
    actual = pack.sha(portal.read_bytes())
    pins = [s.partition('=')[2].strip("'\"") for s in env.read_text().splitlines()
            if s.startswith('BMI30_FIRMWARE_PORTAL_SHA256=')]
    pack.need(pins==[actual] and (digest is None or actual==digest),'Incorrect active portal hash')


def live(p):
    def run(*cmd):
        return subprocess.check_output(cmd,text=True,timeout=12).strip()
    for unit in ('bmi30-agent','bmi30-core','bmi30-network','bmi30-hotspot-info',
                 'bmi30-antenna-auto','bmi30-tunnel','bmi30-access','bmi30-scope-rtc'):
        pack.need(run('systemctl','is-active',unit)=='active','Service not active '+unit)
    for unit in ('bmi30-agent','bmi30-antenna-auto','bmi30-network'):
        pack.need(run('systemctl','is-enabled',unit)=='enabled','Autostart disabled '+unit)
    for name,h in p['effective'].items():
        filename = Path(name).name
        unit = 'bmi30-network'
        if filename=='daemon.py':
            unit,target = 'bmi30-antenna-auto','opt/bmi30-antenna-auto/daemon.py'
        elif filename=='bmi30_agent.py':
            unit,target = 'bmi30-agent',name
        elif filename=='bluetooth_transport.py':
            target = 'usr/local/lib/bmi30-uplink/'+filename
        else:
            target = 'opt/bmi30-network/'+filename
        pid = int(run('systemctl','show',unit,'-p','MainPID','--value'))
        pack.need(pid>1 and pack.sha((Path('/proc')/str(pid)/'root'/target).read_bytes())==h,
                  'Unexpected running module '+target)
    status = json.loads(Path('/run/bmi30-antenna-auto/status.json').read_bytes())
    pack.need(status['phase'] in ('monitoring','protected_wait') and
              0 <= time.monotonic()-status['updated_monotonic'] < 15,'Stale antenna controller')
    boot = [line for line in run('vcgencmd','bootloader_config').splitlines() if line.startswith('BOOT_ORDER=')]
    pack.need(boot==['BOOT_ORDER=0xf2614'],'Check EEPROM USB/eMMC order')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('profile')
    parser.add_argument('root',type=Path)
    parser.add_argument('--live',action='store_true')
    choice=parser.add_mutually_exclusive_group()
    choice.add_argument('--copied-to',choices=('emmc','usb'))
    choice.add_argument('--portal-update',action='store_true')
    args=parser.parse_args()
    data = catalog()
    p = data['profiles'][args.profile]
    check_target(args.root,p,medium=args.copied_to,update=args.portal_update)
    check_portal(args.root,None if args.portal_update else data['versions'][p['portal']])
    if args.live:
        pack.need(args.root.absolute()==Path('/') and not args.copied_to,'Live check requires active root')
        live(p)
    print('Verified',args.profile, 'running' if args.live else 'files only')


if __name__=='__main__':
    main()
