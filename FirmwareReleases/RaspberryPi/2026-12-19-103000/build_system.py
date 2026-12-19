"""Repack only application payloads of the hash-pinned system backup. No device I/O."""
import gzip
import json
from pathlib import Path
import sys
import zipfile

from build import HERE, ROOT, VERSION, BUNDLE, tools, render

PARENT_SET = "2026-12-19-100100"
PARENT_HASH = "a319e62d492bfd5020d9bf99f8df1af35f48a0ceb2b2abb62944993cbe7be1e2"
SYSTEM = "2026-12-19-103100"
SYSTEM_DIR = ROOT / "Runtime/RaspberryPi/system_release"
SETS = ROOT / "archives/rollback-releases/Publication"
PUBLIC = ROOT / "FirmwareReleases/Publication" / SYSTEM
STM = ROOT / "FirmwareReleases/STM32/1.2.66-agc"
sys.path.insert(0,str(SYSTEM_DIR))
import release as pack


def main():
    source = SETS / PARENT_SET / f"BMI30-system-{PARENT_SET}.zip"
    pack.need(pack.sha(source.read_bytes()) == PARENT_HASH, "Wrong parent system archive")
    with zipfile.ZipFile(source) as z:
        old = pack.validate(z)
        objects = {n[8:]:z.read(n) for n in z.namelist() if n.startswith("objects/")}
        extras = {n:z.read(n) for n in old["extras"] if n.startswith("radio/")}
        saved = z.read("portal/saved-networks/hotspot_info_server.py")
    parent = old["versions"]
    release = json.loads((HERE / "release.json").read_bytes())
    folder = HERE / "ota" / release["archive_sha256"][:12]
    archive = folder / release["archive_name"]
    raw = archive.read_bytes()
    pack.need(pack.sha(raw) == release["archive_sha256"], "Wrong CM5 archive")
    files = tools.read_package(raw)
    root = "Documents/host/bmi30_split_bundles/" + BUNDLE + "/project/"
    standard = files[root+"hotspot_info_server.py"][0]
    saved = render.refresh_controls(saved, parent["bundle"], BUNDLE)
    compile(saved, "saved-network-portal", "exec")
    pack.need(saved != standard, "Missing saved network overlay")
    marker = tools.replace_env(files["Documents/host/bmi30_firmware_release.env"][0],
                               {"BMI30_FIRMWARE_PORTAL_SHA256":pack.sha(saved)})
    for p in (archive,folder/"bmi30_latest.env",HERE/"release.json"):
        extras["portal/"+p.name] = p.read_bytes()
    extras["portal/saved-networks/hotspot_info_server.py"] = saved
    extras["portal/saved-networks/bmi30_firmware_release.env"] = marker
    chip = STM / "BMI30-STM32-1.2.66-agc.bin"
    record = json.loads((STM/"manifest.json").read_bytes())["artifacts"][chip.name]
    pack.need(pack.sha(chip.read_bytes()) == record["sha256"], "Wrong STM32 binary")
    extras["stm32/"+chip.name] = chip.read_bytes()
    extras["stm32/binary.json"] = pack.encode({chip.name:record})
    versions = dict(parent, system=SYSTEM, portal=VERSION, bundle=BUNDLE,
                    portal_archive=archive.name, portal_files=len(files), stm32="1.2.66",
                    standard=pack.sha(standard), saved=pack.sha(saved))
    local = SETS / SYSTEM
    local.mkdir(parents=True,exist_ok=True)
    name = f"BMI30-system-{SYSTEM}.zip"
    path = local / name
    if not path.exists():
        pack.make(path, old["profiles"], objects, extras, versions)
    with zipfile.ZipFile(path) as z:
        index = pack.validate(z)
    pack.need(index["versions"] == versions and index["profiles"] == old["profiles"] and
              index["extras"] == {k:[pack.sha(v),len(v)] for k,v in extras.items()},
              "System archive readback differs")
    previous = json.loads((ROOT / "FirmwareReleases/Publication" / PARENT_SET / "release.json").read_bytes())
    for key,profile in index["profiles"].items():
        pack.need(pack.sha(pack.encode(profile)) == previous["profiles"][key]["sha256"], key)
    summary = dict(previous, versions=versions, archive=name, sha256=pack.sha(path.read_bytes()),
                   bytes=path.stat().st_size, objects=len(objects))
    tools.write_once(PUBLIC / "release.json", (json.dumps(summary,ensure_ascii=False,indent=2,sort_keys=True)+"\n").encode())
    tools.write_once(PUBLIC / "services.json.gz", gzip.compress(pack.encode(index),mtime=0))
    entries = [path, PUBLIC/"release.json", SYSTEM_DIR/"release.py", SYSTEM_DIR/"guard.py",
               PUBLIC/"services.json.gz", PUBLIC/"README_RU.md"]
    tools.write_once(PUBLIC/"SHA256SUMS", "".join(pack.sha(p.read_bytes())+"  "+p.name+"\n" for p in entries).encode())
    (local/"tools").mkdir(exist_ok=True)
    for p in entries[1:]+[PUBLIC/"SHA256SUMS"]:
        tools.write_once(local/p.name,p.read_bytes())
        if p.name != "release.json":
            tools.write_once(local/"tools"/p.name,p.read_bytes())
    print(path, summary["sha256"], len(index["profiles"]), len(objects))


if __name__ == "__main__":
    main()
