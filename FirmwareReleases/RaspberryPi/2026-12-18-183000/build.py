"""Build the CM5 release with independent antenna AGC."""
import argparse
import importlib.util
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
VERSION = HERE.name
PARENT = "2026-12-17-180100"
PARENT_SHA = "ed6f37019cee03808261325d2469805a698e0513f61bcbf3b62d6344ae9d57b3"
CREATED = "2026-12-18T18:30:00+01:00"
LABEL = "Independent antenna AGC and input level"
BUNDLE = VERSION + "-agc"
HOST = "Documents/host/"
BUNDLES = HOST + "bmi30_split_bundles/"

spec = importlib.util.spec_from_file_location("archive_tools", HERE.parent / "2026-12-10-135400/build.py")
tools = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tools)
tools.CREATED = CREATED
AGC = ROOT / "Runtime/RaspberryPi/agc"
sys.path.insert(0, str(AGC))
import render


def build_files():
    parent = json.loads((HERE.parent / PARENT / "release.json").read_bytes())
    path = HERE.parent / PARENT / "ota" / PARENT_SHA[:12] / parent["archive_name"]
    raw = path.read_bytes()
    if tools.sha(raw) != PARENT_SHA:
        raise ValueError("Parent OTA checksum mismatch")
    old_root = BUNDLES + parent["bundle_id"] + "/"
    root = BUNDLES + BUNDLE + "/"
    files = {
        root + name[len(old_root):] if name.startswith(old_root) else name: entry
        for name, entry in tools.read_package(raw).items()
    }
    original = files.copy()

    def update_env(name, fields):
        body, mode = files[name]
        files[name] = tools.replace_env(body, fields), mode

    manifest = root + "manifest.env"
    firmware = root + "project/host/bmi30_firmware_release.env"
    bundle_env = dict(line.split("=", 1) for line in files[manifest][0].decode().splitlines() if "=" in line)
    portal = root + bundle_env["BMI30_BUNDLE_PORTAL_REL"]
    for key, transform in (("CORE",render.core),("ENGINE",render.engine)):
        name = root + bundle_env[f"BMI30_BUNDLE_{key}_REL"]
        files[name] = transform(files[name][0]), files[name][1]
    driver = root + bundle_env["BMI30_BUNDLE_USB_VENDOR_REL"] + "/digital_pot.py"
    files[driver] = (AGC / "digital_pot.py").read_bytes(), files[driver][1]
    compile(files[driver][0], driver, "exec")
    files[portal] = render.portal(files[portal][0], parent["bundle_id"], BUNDLE), files[portal][1]

    markers = dict(BMI30_FIRMWARE_VERSION=VERSION, BMI30_FIRMWARE_BUNDLE_ID=BUNDLE,
                   BMI30_FIRMWARE_CREATED_AT=CREATED, BMI30_FIRMWARE_LABEL=repr(LABEL))
    for component in ("CORE", "ENGINE", "PORTAL", "USB_STREAM"):
        relative = (bundle_env["BMI30_BUNDLE_USB_VENDOR_REL"] + "/usb_stream.py"
                    if component == "USB_STREAM" else bundle_env[f"BMI30_BUNDLE_{component}_REL"])
        name = root + relative
        compile(files[name][0], name, "exec")
        markers[f"BMI30_FIRMWARE_{component}_SHA256"] = tools.sha(files[name][0])
    update_env(firmware, markers)
    files[HOST + "bmi30_firmware_release.env"] = files[firmware]
    update_env(manifest, dict(BMI30_BUNDLE_ID=BUNDLE, BMI30_BUNDLE_LABEL=repr(LABEL),
                              BMI30_BUNDLE_CREATED_AT=CREATED, BMI30_BUNDLE_ORIGIN=repr(parent["bundle_id"])))
    update_env(HOST + "bmi30_split_active_version.env",
               dict(BMI30_SPLIT_VERSION=BUNDLE, BMI30_SPLIT_BUNDLE_ID=BUNDLE, BMI30_SPLIT_LABEL=repr(LABEL),
                    BMI30_SPLIT_SELECTED_AT=CREATED, BMI30_BUNDLE_ORIGIN=parent["bundle_id"]))
    checksums = root + "SHA256SUMS"
    roster = {n[len(root):]: entry for n, entry in files.items() if n.startswith(root) and n != checksums}
    files[checksums] = tools.roster(roster), files[checksums][1]
    if any(n not in files or files[n][1] != mode for n, (_, mode) in original.items()):
        raise ValueError("Missing or altered parent dependency permissions")
    return files


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", type=Path, default=HERE)
    args = parser.parse_args()
    args.stage.mkdir(parents=True, exist_ok=True)
    files = build_files()
    raw = tools.make_archive(files)
    if tools.read_package(raw) != files:
        raise ValueError("OTA readback differs")
    digest = tools.sha(raw)
    name = "bmi30_backup_20261218_183000.tar.gz"
    out = args.stage / "ota" / digest[:12]
    out.mkdir(parents=True, exist_ok=True)
    release = dict(version=VERSION, parent_release=PARENT, parent_archive_sha256=PARENT_SHA,
                   archive_name=name, archive_sha256=digest, archive_bytes=len(raw),
                   bundle_id=BUNDLE, files=len(files), format="management-portal-ota")
    marker = dict(FIRMWARE_VERSION=VERSION, FIRMWARE_BUNDLE_ID=BUNDLE, ARCHIVE_NAME=name,
                  ARCHIVE_SIZE=str(len(raw)), ARCHIVE_SHA256=digest)
    tools.write_once(out / name, raw)
    tools.write_once(out / "bmi30_latest.env", "".join(f"{key}={value}\n" for key, value in marker.items()).encode())
    tools.write_once(args.stage / "release.json", tools.encode(release))
    print(out / name)


if __name__ == "__main__":
    main()
