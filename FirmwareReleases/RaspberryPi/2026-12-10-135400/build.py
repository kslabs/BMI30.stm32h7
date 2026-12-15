"""Build the CM5 release from its immutable December 9 archive."""
from datetime import datetime
import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import tarfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
VERSION = HERE.name
PARENT = "2026-12-09-151150"
CREATED = "2026-12-10T13:54:00+01:00"
LABEL = "Bluetooth peer Wi-Fi router recovery"
PREVIOUS_SHA = "ba9bf61ac528508697f02196972b6a65412696436a72a275588751cb140b0446"
OLD_MODULE = "9e6a6a366cdfa99d4e44641300c7092c712c44bff13a555570581239ef66bc0f"
MODULE = "opt/bmi30-network/peer_router_offer.py"
HOST = "home/techaid/Documents/host/"
ACTIVE = HOST + "bmi30_active_runtime/project/"
ARCHIVES = ROOT / "archives/rollback-releases/RaspberryPi"

def sha(b):
    return hashlib.sha256(b).hexdigest()

def replace_env(body, values):
    for k,v in values.items():
        body,n=re.subn(rb"^"+k.encode()+rb"=[^\r\n]*",k.encode()+b"="+v.encode(),body,flags=re.M)
        if n!=1:
            raise ValueError(f"Unexpected marker field {k}")
    return body

def roster(files):
    return "".join(f"{sha(body)}  {name}\n" for name,(body,mode) in sorted(files.items())).encode()

def encode(data):
    return (json.dumps(data,ensure_ascii=False,indent=2)+"\n").encode()

def write_once(path,data):
    if path.exists():
        if path.read_bytes()!=data:
            raise ValueError(f"Existing release differs: {path}")
    else:
        path.write_bytes(data)

def make_archive(files):
    buffer=io.BytesIO()
    stamp=int(datetime.fromisoformat(CREATED).timestamp())
    with gzip.GzipFile(fileobj=buffer,mode="wb",mtime=0,compresslevel=6) as gz:
        with tarfile.open(fileobj=gz,mode="w|",format=tarfile.GNU_FORMAT) as tar:
            for n,(body,mode) in sorted(files.items()):
                item=tarfile.TarInfo(n)
                item.size=len(body);item.mode=mode;item.mtime=stamp
                tar.addfile(item,io.BytesIO(body))
    return buffer.getvalue()

def read_package(raw):
    with tarfile.open(fileobj=io.BytesIO(raw)) as t:
        files={}
        for m in t:
            if not m.isfile() or m.name in files or m.mode not in (0o644,0o755) or m.name.startswith("/") or ".." in m.name.split("/"):
                raise ValueError("Invalid archive member")
            files[m.name]=(t.extractfile(m).read(),m.mode)
    return files

def parent_files():
    raw=(ARCHIVES/PARENT/f"BMI30-RaspberryPi-{PARENT}.tar.gz").read_bytes()
    if sha(raw)!=PREVIOUS_SHA:
        raise ValueError("Parent hash mismatch")
    files=read_package(raw)
    if sha(roster(files))!="a31d26cd85b6722dc3097d535814c0866948e56dc3727ff152dbe88b03f4285e":
        raise ValueError("Parent inventory mismatch")
    return files

def main():
    before=parent_files()
    files=before.copy()
    corrected=(HERE/"peer_router_offer.py").read_bytes()
    compile(corrected,MODULE,"exec")
    if sha(before[MODULE][0])!=OLD_MODULE or sha(corrected)!= "03833d311e93c0f17a1e65e24abf3f114d7e29bde19af37d1ce81d67cb6eeac1":
        raise ValueError("Unexpected peer-router module")
    files[MODULE]=(corrected,before[MODULE][1])
    for n in (HOST+"bmi30_firmware_release.env",ACTIVE+"host/bmi30_firmware_release.env"):
        body,mode=files[n]
        files[n]=(replace_env(body,{"BMI30_FIRMWARE_VERSION":VERSION,"BMI30_FIRMWARE_LABEL":repr(LABEL),"BMI30_FIRMWARE_CREATED_AT":CREATED}),mode)
    assert files.keys()==before.keys()
    raw=make_archive(files)
    assert read_package(raw)==files
    out=ARCHIVES/VERSION
    out.mkdir(parents=True,exist_ok=True)
    name=f"BMI30-RaspberryPi-{VERSION}.tar.gz"
    write_once(out/name,raw)
    changes={k:{"previous_sha256":sha(before[k][0]),"sha256":sha(v[0]),"mode":format(v[1],"04o")} for k,v in files.items() if v!=before[k]}
    info=dict(version=VERSION,created_at=CREATED,parent_release=PARENT,parent_archive_sha256=PREVIOUS_SHA,archive_name=name,archive_sha256=sha(raw),archive_bytes=len(raw),files=len(files),changed_files=len(changes),file_list_sha256=sha(roster(files)),boot_image=False)
    metadata={"release.json":encode(info),"changes.json":encode(changes),"FILES.sha256":roster(files)}
    metadata["SHA256SUMS"]=(f"{sha(raw)}  {name}\n"+"".join(f"{sha(b)}  {n}\n" for n,b in sorted(metadata.items()))).encode()
    for n,b in metadata.items():
        for dest in (HERE,out):
            write_once(dest/n,b)
    print(json.dumps(info))
if __name__=="__main__":
    main()

