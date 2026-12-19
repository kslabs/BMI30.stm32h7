"""Read a selected recovery target's existing NetworkManager settings before formatting."""
import base64
import json
import os
from pathlib import Path
import re
import stat
import subprocess


BACKUP = "target-wifi-private.json"
DOS_TYPES = {"vfat", "exfat", "ntfs"}


def require(value, message):
    if not value:
        raise ValueError(message)


def probe(fd):
    # Direct low-level probing bypasses the blkid cache. Never trust an ambiguous signature.
    result = subprocess.run(["blkid", "-p", "-o", "export", f"/proc/self/fd/{fd}"],
                            pass_fds=(fd,), capture_output=True, timeout=30)
    if result.returncode == 2 and not result.stdout.strip():
        return {}
    require(result.returncode == 0, "Cannot identify the previous target filesystem")
    fields = {}
    for row in result.stdout.splitlines():
        key, sep, value = row.partition(b"=")
        if key in (b"TYPE", b"PTTYPE", b"PART_ENTRY_UUID", b"PART_ENTRY_DISK"):
            require(sep and key not in fields, "Ambiguous target signature")
            fields[key.decode()] = value.decode("ascii").lower()
    return fields


def check_erased(fd, size):
    position = 0
    expected = None
    while position < size:
        data = os.pread(fd, min(4 * 1024**2, size - position), position)
        require(data, "Cannot read the entire previous disk")
        if expected is None:
            expected = data[0]
        require(expected in (0, 255) and data.count(expected) == len(data),
                "Unrecognized disk contains data; recover its profiles before erasing")
        position += len(data)
    require(size > 0 and not os.pread(fd, 1, position), "Target size changed")


def fsync_dir(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def signature(disk, plan):
    if plan["kind"] == "emmc-restore":
        cid = Path("/sys/class/block/mmcblk0/device/cid").read_text().strip().lower()
        require(re.fullmatch(r"[a-f0-9]{32}", cid) and int(cid, 16), "Cannot identify the eMMC")
        return ["emmc", cid, plan["source_serial"]]
    # An unnumbered USB cannot be distinguished from an identical replacement.
    # Treat a retained backup for that model/capacity as pending on either one.
    return ["usb", str(disk.get("serial") or ""), str(disk.get("model") or ""), int(disk["size"])]


def save_before_format(job, identity, profiles):
    payload = {"target": identity, "profiles": {name: base64.b64encode(body).decode("ascii")
                                                for name, body in profiles.items()}}
    data = json.dumps(payload, sort_keys=True, ensure_ascii=True).encode("ascii")
    path = job / BACKUP
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    fsync_dir(job)
    fsync_dir(job.parent)
    require(path.read_bytes() == data, "Saved target Wi-Fi profile backup differs")


def pending_backup(job, identity):
    for old in job.parent.glob("*/" + BACKUP):
        require(not old.is_symlink() and old.is_file(), "Invalid retained Wi-Fi backup")
        payload = json.loads(old.read_bytes())
        require(isinstance(payload.get("target"), list), "Unreadable previous Wi-Fi backup")
        if payload["target"] != identity:
            continue
        receipt = old.parent / "status.json"
        status = json.loads(receipt.read_bytes()) if receipt.is_file() else {}
        require(status.get("stage") == "complete" and status.get("verified_copy") is True,
                "An unfinished copy retains this disk's Wi-Fi profiles; recover them before starting another copy")


def finish_backup(job):
    # A failure here leaves a protected backup. It cannot change a verified copy.
    (job / BACKUP).unlink()
    fsync_dir(job)


def allowed_wifi_seed(source_id, profiles):
    """Keep the original AP fallback. No GetSecrets call for a station connection."""
    import dbus
    from usb_recovery_wifi_merge import inspect_profile
    from usb_recovery_wifi_seed import active_settings, station_profile
    service = "org.freedesktop.NetworkManager"
    props = "org.freedesktop.DBus.Properties"
    bus = dbus.SystemBus()
    current_saved = False
    try:
        manager = dbus.Interface(bus.get_object(service, "/org/freedesktop/NetworkManager"), service)
        device = manager.GetDeviceByIpIface("wlan0", timeout=5)
        active = dbus.Interface(bus.get_object(service, device), props).Get(service + ".Device", "ActiveConnection", timeout=5)
        if str(active) != "/":
            active_props = dbus.Interface(bus.get_object(service, active), props)
            setting_path = active_props.Get(service + ".Connection.Active", "Connection", timeout=5)
            uid = str(active_props.Get(service + ".Connection.Active", "Uuid", timeout=5))
            stored = dbus.Interface(bus.get_object(service, setting_path), props)
            filename = Path(str(stored.Get(service + ".Settings.Connection", "Filename", timeout=5)))
            if filename.parent == Path("/etc/NetworkManager/system-connections") and filename.name in profiles:
                body = profiles[filename.name]
                current_saved = inspect_profile(body, preserving=True).uid == uid and filename.read_bytes() == body
    except dbus.DBusException as error:
        if not error.get_dbus_name().endswith("UnknownDevice"):
            raise ValueError("Cannot check the active Wi-Fi profile") from None
    fallback = {}
    ap = active_settings("wlan0ap")
    if ap and str(ap[0].get("802-11-wireless", {}).get("mode")) == "ap" and str(ap[0].get("ipv4", {}).get("method")) == "shared":
        fallback["bmi30-recovery-via-source.nmconnection"] = station_profile(*ap, "bmi30-recovery-via-" + source_id, -100)
    return {"profiles": fallback, "summary": {"active_wifi_saved": current_saved, "source_hotspot_fallback_saved": bool(fallback)}}


class JournalRecoveryError(ValueError):
    pass


def prepare_ext4(fd, recheck=None):
    def superblock():
        data = os.pread(fd, 1024, 1024)
        if len(data) != 1024 or data[56:58] != b"\x53\xef":
            raise JournalRecoveryError("Cannot read the ext4 superblock.")
        return data

    block = superblock()
    def clean(data):
        return int.from_bytes(data[58:60], "little") == 1 and not data[96] & 4

    if clean(block):
        return
    internal_journal = (block[92] & 4 and any(block[224:228])
                        and not any(block[208:224]) and not any(block[228:232]))
    if recheck is not None and block[96] & 4 and internal_journal:
        recheck()
        try:
            result = subprocess.run(["e2fsck", "-p", "-E", "journal_only", f"/proc/self/fd/{fd}"],
                                    pass_fds=(fd,), stdin=subprocess.DEVNULL, capture_output=True, timeout=300)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise JournalRecoveryError("USB journal recovery failed. Check the drive before copying.") from error
        recheck()
        if result.returncode in (0, 1) and clean(superblock()):
            return
    raise JournalRecoveryError("The target ext4 filesystem needs repair before copying.")


def linux_profiles(mount, capture):
    # Debian's /etc/os-release is often a symlink to ../usr/lib/os-release.
    os_release = mount / "etc/os-release"
    if not os_release.is_file():
        os_release = mount / "usr/lib/os-release"
    require(os_release.is_file() and os_release.resolve().is_relative_to(mount)
            and (mount / "etc/passwd").is_file(), "Unrecognized Linux volume")
    fstab = mount / "etc/fstab"
    require(fstab.is_file() and fstab.resolve().is_relative_to(mount), "Cannot inspect target Linux mounts")
    for line in fstab.read_text().splitlines():
        fields = line.partition("#")[0].split()
        if not fields:
            continue
        require(len(fields) >= 3, "Unrecognized target fstab")
        dest = fields[1].rstrip("/")
        require(dest not in ("/etc", "/etc/NetworkManager", "/etc/NetworkManager/system-connections")
                and not dest.startswith("/etc/NetworkManager/system-connections/"), "Target has separate profile storage")
    return capture(mount)


def scan_volume(fd, kind, mount, command, capture, *, repair_usb_journal=None):
    if kind == "ext4":
        prepare_ext4(fd, repair_usb_journal)
    fs_type = "ntfs3" if kind == "ntfs" else kind
    options = "ro,nosuid,nodev,noexec" + (",noload" if kind == "ext4" else "")
    command("mount", "-t", fs_type, "-o", options, f"/proc/self/fd/{fd}", str(mount),
            pass_fds=(fd,), timeout=30)
    try:
        require(mount.stat().st_dev == os.fstat(fd).st_rdev, "Wrong read-only target mount")
        require(os.statvfs(mount).f_flag & os.ST_RDONLY, "Old target filesystem is not read-only")
        if kind == "ext4":
            return linux_profiles(mount, capture), False
        require(not (mount / "etc").exists() and not (mount / "casper").exists()
                and not (mount / "live").exists(), "Unrecognized Linux data on a non-ext4 volume")
        return {}, (mount / "cmdline.txt").exists()
    finally:
        command("umount", str(mount), timeout=30)


def read_target(job, disk, disk_fd, command, capture, recheck, *, repair_usb_journal=None):
    root = Path(disk["path"])
    info = os.fstat(disk_fd)
    require(stat.S_ISBLK(info.st_mode) and info.st_rdev == os.stat(root).st_rdev, "Target descriptor differs")
    children = disk.get("children") or []
    table = probe(disk_fd)
    if not children and not table:
        check_erased(disk_fd, int(disk["size"]))
        return {}
    if children:
        require(table.get("PTTYPE") in ("dos", "gpt") and not table.get("TYPE"), "Unrecognized partition table")
    else:
        require(table.get("TYPE") in DOS_TYPES | {"ext4"} and not table.get("PTTYPE"),
                "Unrecognized whole-disk filesystem")
    point = job / "wifi-inspect"
    point.mkdir(mode=0o700)
    seen_root = seen_boot = False
    profiles = {}
    try:
        for node in children or [disk]:
            recheck()
            path = Path(node["path"])
            if children:
                require(node.get("type") == "part" and not node.get("children")
                        and not any(node.get("mountpoints") or []), "Unsupported or mounted target partition")
                require(Path("/sys/class/block", path.name).resolve(strict=True).parent.name == root.name,
                        "Partition belongs to a different disk")
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                part = os.fstat(fd)
                require(stat.S_ISBLK(part.st_mode)
                        and f"{os.major(part.st_rdev)}:{os.minor(part.st_rdev)}" == node["maj:min"],
                        "Partition identity changed during inspection")
                facts = probe(fd)
                if children:
                    actual = command("blkid", "-s", "PARTUUID", "-o", "value", str(path)).lower()
                    require(actual and facts.get("PART_ENTRY_UUID") == actual
                            and facts.get("PART_ENTRY_DISK") == disk["maj:min"], "Partition UUID or parent mismatch")
                kind = facts.get("TYPE")
                require(kind in DOS_TYPES | {"ext4"} and not facts.get("PTTYPE"),
                        "Unknown, encrypted, or unformatted target volume")
                require(kind != "ext4" or not seen_root, "Multiple Linux volumes need operator inspection")
                found, boot = scan_volume(fd, kind, point, command, capture, repair_usb_journal=repair_usb_journal)
                if kind == "ext4":
                    seen_root = True
                    profiles = found
                seen_boot = seen_boot or boot
            finally:
                os.close(fd)
            recheck()
        require(seen_root or not seen_boot, "Linux boot partition has no recognized root")
        return profiles
    finally:
        if not os.path.ismount(point):
            point.rmdir()


def before_format(job, plan, disk_fd, command, recheck, capture, *, repair_usb_journal=None):
    _, disk = recheck()
    identity = signature(disk, plan)
    pending_backup(job, identity)
    allow_repair = repair_usb_journal and plan.get("authorized") is True and plan.get("kind") == "usb" and disk.get("tran") == "usb"
    previous = read_target(job, disk, disk_fd, command, capture, recheck,
                           repair_usb_journal=recheck if allow_repair else None)
    _, checked = recheck()
    require(identity == signature(checked, plan), "Target identity changed before saving profiles")
    return previous, identity
