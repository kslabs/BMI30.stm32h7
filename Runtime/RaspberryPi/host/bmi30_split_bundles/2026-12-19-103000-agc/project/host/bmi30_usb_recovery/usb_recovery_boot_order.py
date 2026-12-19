"""Verify and, if necessary, set USB first in the local CM5 bootloader EEPROM."""
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile


ORDER = "0xf2614"
SPI = ("flashrom", "-p", "linux_spi:dev=/dev/spidev10.0,spispeed=16000")
BACKUPS = Path("/var/backups/bmi30-eeprom")
LOCK = Path("/run/bmi30-usb-eeprom.lock")
DT = Path("/proc/device-tree")
BOOT = Path("/boot/firmware")
PAGE = 4096
SIZE = 2 * 1024 * 1024
ORDER_LINE = re.compile(rb"^([ \t]*BOOT_ORDER[ \t]*=[ \t]*)(?:0[xX])?[0-9a-fA-F]+([ \t]*(?:#[^\r\n]*)?)$")


def _run(*args, timeout=60):
    try:
        result = subprocess.run(args, capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"Cannot run {args[0]} for CM5 EEPROM: {exc}") from exc
    if result.returncode:
        raise RuntimeError(f"{args[0]} failed for CM5 EEPROM (exit {result.returncode})")
    return result.stdout


def _board():
    model = (DT / "model").read_bytes().rstrip(b"\0")
    compatible = (DT / "compatible").read_bytes().split(b"\0")
    serial = (DT / "serial-number").read_bytes().rstrip(b"\0").decode("ascii")
    if (not re.fullmatch(rb"Raspberry Pi Compute Module 5(?: Rev [0-9.]+)?", model)
            or b"brcm,bcm2712" not in compatible or not re.fullmatch("[0-9a-fA-F]{16}", serial)):
        raise RuntimeError("The boot order can only be set on an identified Raspberry Pi CM5")
    return serial.lower()


def _updated_config(config):
    if not config.strip() or b"\0" in config:
        raise RuntimeError("Invalid CM5 bootloader configuration")
    global_section = True
    global_order = False
    updated = []
    for line in config.splitlines(keepends=True):
        body = line.rstrip(b"\r\n")
        key = body.strip().split(b"#", 1)[0].strip()
        if key.startswith(b"["):
            global_section = key.lower() == b"[all]"
        elif re.match(rb"^BOOT_ORDER\b", key):
            match = ORDER_LINE.fullmatch(body)
            if not match:
                raise RuntimeError("Unrecognised BOOT_ORDER entry in CM5 EEPROM")
            line = match[1] + ORDER.encode("ascii") + match[2] + line[len(body):]
            global_order |= global_section
        updated.append(line)
    result = b"".join(updated)
    if not global_order:
        newline = b"\r\n" if b"\r\n" in config else b"\n"
        if not result.endswith(b"\n"):
            result += newline
        if not global_section:
            result += b"[all]" + newline
        result += b"BOOT_ORDER=" + ORDER.encode("ascii") + newline
    return result


def _config_page(image, config):
    # rpi-eeprom-config uses a 24-byte file header and one erasable sector for bootconf.txt.
    if len(image) != SIZE:
        raise RuntimeError("Unexpected CM5 EEPROM size")
    offsets = [i for i in range(0, SIZE, PAGE) if image[i:i + 4] == b"\x55\xaa\xf1\x1f"
               and image[i + 8:i + 20] == b"bootconf.txt"]
    if (len(offsets) != 1 or len(config) > PAGE - 24
            or int.from_bytes(image[offsets[0] + 4:offsets[0] + 8], "big") != 16 + len(config)
            or image[offsets[0] + 24:offsets[0] + 24 + len(config)] != config):
        raise RuntimeError("Cannot identify a unique CM5 boot configuration sector")
    return offsets[0]


def _backup(serial, image):
    BACKUPS.mkdir(mode=0o700, exist_ok=True)
    info = BACKUPS.lstat()
    if not stat.S_ISDIR(info.st_mode) or (os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077)):
        raise RuntimeError("CM5 EEPROM backups require a private root-owned directory")
    name = BACKUPS / f"{serial}-{hashlib.sha256(image).hexdigest()}.bin"
    # Publish a fully synced file. An interrupted or concurrent backup cannot replace it.
    fd, pending_name = tempfile.mkstemp(dir=BACKUPS)
    pending = Path(pending_name)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(image)
            out.flush()
            os.fsync(out.fileno())
        try:
            os.link(pending, name)
        except FileExistsError:
            pass
        info = name.lstat()
        if (not stat.S_ISREG(info.st_mode)
                or os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077)
                or name.read_bytes() != image):
            raise RuntimeError("CM5 EEPROM backup failed verification")
        if os.name == "posix":
            directory = os.open(BACKUPS, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        pending.unlink()
    return name


def _pending_update():
    for name in ("recovery.bin", "pieeprom.upd", "pieeprom.bin"):
        if (BOOT / name).exists():
            raise RuntimeError(f"Bootloader update pending in {BOOT / name}")


def _apply(serial, work):
    _pending_update()
    ab = shutil.which("rpi-eeprom-ab")
    if ab and subprocess.run([ab, "spi-check"], capture_output=True, timeout=15).returncode == 0:
        raise RuntimeError("Active A/B EEPROM requires the Raspberry Pi A/B update procedure")
    original, candidate, readback = (work / name for name in ("original.bin", "usb-first.bin", "readback.bin"))
    _run(*SPI, "-r", original)
    before = original.read_bytes()
    config = _run("rpi-eeprom-config", original)
    sector = _config_page(before, config)
    proposed = _updated_config(config)
    if proposed == config:
        return dict(order=ORDER, verified=True, changed=False, sha256=hashlib.sha256(before).hexdigest())

    signed = DT / "chosen/bootloader/signed-boot"
    if signed.exists() and any(signed.read_bytes()):
        raise RuntimeError("Signed CM5 bootloader configuration requires its signing key")
    if _run("vcgencmd", "bootloader_config").strip() != config.strip():
        raise RuntimeError("Physical and running bootloader configurations differ; finish the pending change first")
    power = _run("vcgencmd", "get_throttled").strip()
    if not re.fullmatch(rb"throttled=0x[0-9a-fA-F]+", power) or int(power.partition(b"=")[2], 16) & 1:
        raise RuntimeError("CM5 supply voltage cannot be confirmed for EEPROM writing")

    config_file = work / "boot.conf"
    config_file.write_bytes(proposed)
    _run("rpi-eeprom-config", "--config", config_file, "--out", candidate, original)
    expected = candidate.read_bytes()
    if (_run("rpi-eeprom-config", candidate) != proposed or _config_page(expected, proposed) != sector
            or before[:sector] != expected[:sector] or before[sector + PAGE:] != expected[sector + PAGE:]):
        raise RuntimeError("The candidate EEPROM changes more than the boot configuration")
    backup = _backup(serial, before)
    # Restrict the writer itself to this 4 KiB sector, irrespective of flashrom's erase strategy.
    layout = work / "layout.txt"
    layout.write_text(f"{sector:08x}:{sector + PAGE - 1:08x} bootconf\n", encoding="ascii")
    _pending_update()
    _run(*SPI, "-r", readback)
    if readback.read_bytes() != before:
        raise RuntimeError("The CM5 EEPROM changed while the update was being prepared")
    try:
        _run(*SPI, "-l", layout, "-i", "bootconf", "-w", candidate, timeout=None)
        _run(*SPI, "-r", readback)
        if readback.read_bytes() != expected:
            raise RuntimeError("Full EEPROM readback differs from the verified candidate")
    except (RuntimeError, OSError) as exc:
        raise RuntimeError(f"CM5 EEPROM write not verified. Keep power on. Backup: {backup}. {exc}") from exc
    return dict(order=ORDER, verified=True, changed=True, sha256=hashlib.sha256(expected).hexdigest())


def ensure_usb_first():
    """Return a receipt only after verifying the physical CM5 EEPROM."""
    import fcntl
    if os.geteuid() != 0:
        raise RuntimeError("CM5 EEPROM verification requires root")
    serial = _board()
    fd = os.open(LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as lock, tempfile.TemporaryDirectory(prefix="bmi30-eeprom-") as directory:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _apply(serial, Path(directory))
