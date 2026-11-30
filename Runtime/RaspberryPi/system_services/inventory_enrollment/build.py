"""Build a rootfs overlay for the supported BMI30 runtime and AlwaysHotspot."""

import argparse
import gzip
import hashlib
import io
from pathlib import Path
import tarfile

from enrollment import CONFIG_HASH, FILES, checked


HERE = Path(__file__).resolve().parent
RPI = HERE.parents[1]
PROJECT = RPI / "host/bmi30_split_bundles/2026-11-06-151000/project"
LIB = "usr/local/lib/bmi30-inventory"
SERVICE = "bmi30-inventory-prepare.service"
UNIT_DIR = "etc/systemd/system/"


def payload():
    result = {UNIT_DIR + SERVICE: ((HERE / SERVICE).read_bytes(), 0o644)}
    for unit in ("bmi30-agent.service", "bmi30-tunnel.service"):
        result[UNIT_DIR + unit + ".d/10-inventory-prepare.conf"] = (
            f"[Unit]\nRequires={SERVICE}\nAfter={SERVICE}\n".encode(), 0o644)
    stock = PROJECT / "host/BMI30_Agent"
    result[LIB + "/config.example.json"] = (checked(stock / "config/config.example.json", CONFIG_HASH), 0o644)
    for path, digest, _installed_mode in FILES:
        name = Path(path).name
        subdir = "systemd" if name.endswith(".service") else "src"
        result[LIB + "/" + name] = (checked(stock / subdir / name, digest), 0o644)
    result[LIB + "/enrollment.py"] = ((HERE / "enrollment.py").read_bytes(), 0o644)
    return result


def build(output):
    files = payload()
    with output.open("xb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as zipped:
        with tarfile.open(fileobj=zipped, mode="w") as archive:
            for path, (data, mode) in sorted(files.items()):
                entry = tarfile.TarInfo(path)
                entry.size, entry.mode = len(data), mode
                archive.addfile(entry, io.BytesIO(data))
            enabled = tarfile.TarInfo(UNIT_DIR + "multi-user.target.wants/" + SERVICE)
            enabled.type, enabled.linkname, enabled.mode = tarfile.SYMTYPE, "../" + SERVICE, 0o777
            archive.addfile(enabled)
    print(output, hashlib.sha256(output.read_bytes()).hexdigest())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New .tar.gz for the image build")
    build(parser.parse_args().output)
