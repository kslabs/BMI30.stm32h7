"""Check the service catalog, its pairing to the portal and an available full backup."""
import hashlib
import json
from pathlib import Path
import sys
import zipfile

sys.path.insert(0,str(Path(__file__).resolve().parent))
import guard
import release


def check(root, portal, archive_hash, *, require_backup=False):
    catalog = json.loads((root/'FirmwareReleases/retention-catalog.json').read_bytes())
    rows = [r for r in catalog['rows'] if r.get('component')=='bmi30-system' and r['tier']=='current']
    release.need(len(rows)==1,'Expected a current BMI30 system supplement')
    ref = rows[0]
    meta = root/ref['qualification']
    summary = json.loads(meta.read_bytes())
    index = guard.catalog(meta.parent)
    v = index['versions']
    release.need(v['portal']==portal and index['extras']['portal/'+v['portal_archive']][0]==archive_hash,
                 'The system supplement must match the portal release')
    release.need(ref['sha256']==summary['sha256'] and v['system']==ref['release'].split('/')[-1],
                 'Service catalog identity mismatch')
    release.need(set(summary['units'])=={n for p in index['profiles'].values() for n in p['units']},
                 'Changed unit set')
    release.need({p['medium'] for p in index['profiles'].values()}=={'emmc','usb'},'Missing media profiles')
    release.need({p['portal'] for p in index['profiles'].values()}=={'standard','saved'},'Portal variant missing')
    for p in index['profiles'].values():
        release.need(p['effective'] and all(p['files'][n][0]==h for n,h in p['effective'].items()),
                     'Incomplete service overlays')
        release.need(any(n.startswith('usr/local/lib/bmi30-antenna-portable/'+v['antenna']+'/')
                         for n in p['effective']),'Missing antenna build')
        release.need(sum(n.startswith('usr/local/lib/bmi30-bt-recovery/'+v['bluetooth']+'/')
                         for n in p['effective'])==3,'Missing Bluetooth build')
    archive = root/ref['path']/summary['archive']
    if require_backup or archive.exists():
        with archive.open('rb') as f:
            release.need(hashlib.file_digest(f,'sha256').hexdigest()==summary['sha256'],'Full backup changed')
            f.seek(0)
            with zipfile.ZipFile(f) as z:
                release.need(release.validate(z)==index,'Archive and service manifest differ')
    return dict(release=v['system'],profiles=len(index['profiles']),units=len(summary['units']),
                objects=summary['objects'],archive_checked=archive.exists())


if __name__=='__main__':
    root=Path(__file__).resolve().parents[3]
    rows=json.loads((root/'FirmwareReleases/retention-catalog.json').read_bytes())['rows']
    active,=[r for r in rows if r['tier']=='current' and r['release'].startswith('RaspberryPi/')
             and len(r['release'].split('/')[-1])==17]
    print(json.dumps(check(root,active['release'].split('/')[-1],active['sha256'],require_backup=True)))
