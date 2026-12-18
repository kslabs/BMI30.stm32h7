"""Build the CM5 release with Bluetooth link status."""
import argparse
import importlib.util
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
VERSION = HERE.name
PARENT = "2026-12-17-173000"
PARENT_SHA = "0acac9408a06104619f2eca83eb649134725cf5771959b0ac2de2951fb2539b2"
CREATED = "2026-12-17T18:01:00+01:00"
LABEL = "Bluetooth connections and verified data paths"
BUNDLE = VERSION + "-bluetooth-links"
HOST = "Documents/host/"
BUNDLES = HOST + "bmi30_split_bundles/"

spec = importlib.util.spec_from_file_location("archive_tools", HERE.parent / "2026-12-10-135400/build.py")
tools = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tools)
tools.CREATED = CREATED
spec = importlib.util.spec_from_file_location("systems_builder", ROOT / "Runtime/RaspberryPi/bluetooth_recovery/portal.py")
group_portal = importlib.util.module_from_spec(spec)
spec.loader.exec_module(group_portal)


def release_portal(old_root, root, *, saved_networks=False):
    body = group_portal.build(saved_networks=saved_networks).encode("utf-8")
    helper = "project/utilities/bmi30_resumable_update.py"
    old_path = (old_root.removeprefix("Documents/") + helper).encode()
    new_path = (root.removeprefix("Documents/") + helper).encode()
    if body.count(old_path) != 1:
        raise ValueError("Unexpected OTA helper path in the device portal")
    return body.replace(old_path, new_path)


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
    # The portal launches this helper from the explicitly selected bundle.
    original_portal, mode = files[portal]
    if tools.sha(original_portal) != group_portal.BASE_HASH:
        raise ValueError("Unexpected portal in parent archive")
    files[portal] = release_portal(old_root, root), mode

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
    parser.add_argument("--saved-networks", type=Path, metavar="OUT",
                        help="Also render the portal for an existing Saved networks overlay in a separate directory")
    args = parser.parse_args()
    files = build_files()
    raw = tools.make_archive(files)
    if tools.read_package(raw) != files:
        raise ValueError("OTA readback differs")
    digest = tools.sha(raw)
    name = "bmi30_backup_20261217_180100.tar.gz"
    out = HERE / "ota" / digest[:12]
    out.mkdir(parents=True, exist_ok=True)
    release = dict(version=VERSION, parent_release=PARENT, parent_archive_sha256=PARENT_SHA,
                   archive_name=name, archive_sha256=digest, archive_bytes=len(raw),
                   bundle_id=BUNDLE, files=len(files), format="management-portal-ota")
    marker = dict(FIRMWARE_VERSION=VERSION, FIRMWARE_BUNDLE_ID=BUNDLE, ARCHIVE_NAME=name,
                  ARCHIVE_SIZE=str(len(raw)), ARCHIVE_SHA256=digest)
    tools.write_once(out / name, raw)
    tools.write_once(out / "bmi30_latest.env", "".join(f"{key}={value}\n" for key, value in marker.items()).encode())
    tools.write_once(HERE / "release.json", tools.encode(release))
    print(out / name)
    if args.saved_networks:
        parent = json.loads((HERE.parent / PARENT / "release.json").read_bytes())
        body = release_portal(BUNDLES + parent["bundle_id"] + "/", BUNDLES + BUNDLE + "/", saved_networks=True)
        if group_portal.URL.encode() not in body or group_portal.DIGEST.encode() not in body:
            raise ValueError("Saved networks portal mismatch")
        marker = tools.replace_env(files[HOST + "bmi30_firmware_release.env"][0],
                                   {"BMI30_FIRMWARE_PORTAL_SHA256": tools.sha(body)})
        args.saved_networks.mkdir(parents=True, exist_ok=False)
        tools.write_once(args.saved_networks / "hotspot_info_server.py", body)
        tools.write_once(args.saved_networks / "bmi30_firmware_release.env", marker)


if __name__ == "__main__":
    main()
