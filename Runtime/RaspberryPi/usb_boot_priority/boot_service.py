"""Install the boot check into a CM5 root, or run it on the local CM5."""
import argparse
import json
import os
from pathlib import Path
import runpy
import stat
import subprocess
import tempfile
import time

HERE = Path(__file__).resolve().parent
UNIT = 'bmi30-usb-boot-order.service'
LIB = Path('usr/local/lib/bmi30-boot-order')


def check():
    helper = runpy.run_path(str(HERE / 'usb_recovery_boot_order.py'))
    # The SPI device can appear after the root filesystem becomes available.
    deadline = time.monotonic() + 40
    while not Path('/dev/spidev10.0').exists() and time.monotonic() < deadline:
        time.sleep(1)
    if not os.path.ismount('/boot/firmware'):
        raise RuntimeError('CM5 boot partition is not mounted')
    receipt = helper['ensure_usb_first']()
    print(json.dumps(receipt, sort_keys=True), flush=True)


def install(root):
    root = root.resolve(strict=True)
    if os.geteuid() != 0:
        raise PermissionError('Installation requires root')
    if not (root / 'etc/os-release').exists():
        raise ValueError('Expected a Linux system root')
    units = Path('etc/systemd/system')
    files = [(LIB / 'usb_recovery_boot_order.py', 'usb_recovery_boot_order.py'),
             (LIB / 'boot_service.py', 'boot_service.py'), (units / UNIT, UNIT)]
    for dest, name in files:
        path = root / dest
        if path.resolve() != path:
            raise ValueError(f'Unexpected symlink in {path}')
        path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        for parent in (path.parent, *path.parent.parents):
            st = parent.stat()
            if st.st_uid or st.st_mode & 0o022:
                raise ValueError(f'Unsafe owner or permissions on {parent}')
            if parent == root:
                break
        data = (HERE / name).read_bytes().replace(b'\r\n', b'\n')
        if path.exists():
            st = path.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_uid or st.st_mode & 0o022:
                raise ValueError(f'Unsafe existing file {path}')
            if path.read_bytes() == data:
                continue
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
            tmp = Path(out.name)
            try:
                os.fchmod(out.fileno(), 0o644)
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
        try:
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    subprocess.run(['systemctl', '--root='+str(root), 'enable', UNIT], check=True)
    subprocess.run(['systemctl', '--root='+str(root), 'is-enabled', '--quiet', UNIT], check=True)
    if root == Path('/'):
        subprocess.run(['systemctl', 'daemon-reload'], check=True)
        subprocess.run(['systemctl', 'restart', UNIT], check=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--check', action='store_true')
    mode.add_argument('--install-root', type=Path)
    args = parser.parse_args()
    if args.check:
        check()
    else:
        install(args.install_root)
