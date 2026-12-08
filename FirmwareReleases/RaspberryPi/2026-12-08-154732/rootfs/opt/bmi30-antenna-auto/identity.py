"""Bind only AntennaAuto's own state to a real CM5 and a verified boot medium.

resolve_binding() never activates profiles, imports Agent identity, opens GPIO,
mounts a disk, or edits snapshots. Its only mutations are atomic replacement of
the private device binding and removal of this component's last-good state.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import tempfile
from typing import Callable

BASE = PurePosixPath('/var/lib/bmi30-antenna-auto')
IMAGE = PurePosixPath('/etc/bmi30-usb-recovery-image.json')
ADOPTION = PurePosixPath('/var/lib/bmi30-usb-adoption.json')
RECEIPT = BASE / 'release.json'
RUNTIME = '2026-11-06-151000'
RUNTIME_SHA256 = '129555be6524ee69f036516d2d03de086a5ab71d6c74cfb9a5e5dfccc03f8ba8'
CHOICES = frozenset(('internal', 'external'))


class IdentityError(RuntimeError):
    pass


@dataclass(frozen=True)
class FileInfo:
    kind: str
    uid: int
    mode: int
    nlink: int = 1
    size: int = 0


class LocalFilesystem:
    """Small replaceable filesystem boundary; tests use an in-memory fake."""

    def info(self, path: PurePosixPath) -> FileInfo | None:
        try:
            item = Path(str(path)).lstat()
        except FileNotFoundError:
            return None
        kind = ('symlink' if stat.S_ISLNK(item.st_mode) else 'file' if stat.S_ISREG(item.st_mode)
                else 'directory' if stat.S_ISDIR(item.st_mode) else 'other')
        return FileInfo(kind, item.st_uid, stat.S_IMODE(item.st_mode), item.st_nlink, item.st_size)

    def read_bytes(self, path: PurePosixPath) -> bytes:
        return Path(str(path)).read_bytes()

    @staticmethod
    def _sync_parent(path: PurePosixPath) -> None:
        descriptor = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def atomic_write(self, path: PurePosixPath, raw: bytes) -> None:
        descriptor, temporary = tempfile.mkstemp(prefix='.' + path.name + '.', dir=str(path.parent))
        try:
            with os.fdopen(descriptor, 'wb') as output:
                output.write(raw)
                output.flush()
                os.fsync(output.fileno())
            os.chmod(temporary, 0o600)
            os.chown(temporary, 0, 0)
            os.replace(temporary, str(path))
            self._sync_parent(path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def unlink(self, path: PurePosixPath) -> None:
        Path(str(path)).unlink()
        self._sync_parent(path)


def _need(value: object, label: str) -> None:
    if not value:
        raise IdentityError(label)


def _hex(value: object, length: int, label: str) -> str:
    _need(isinstance(value, str) and re.fullmatch('[0-9a-fA-F]{' + str(length) + '}', value), label)
    result = value.lower()
    _need(int(result, 16) != 0, label)
    return result


def _pairs(values):
    result = {}
    for key, value in values:
        _need(key not in result, 'duplicate_JSON_key')
        result[key] = value
    return result


def _object(raw: bytes, label: str) -> dict:
    try:
        value = json.loads(raw, object_pairs_hook=_pairs,
                           parse_constant=lambda _: (_ for _ in ()).throw(IdentityError(label)))
    except (UnicodeError, ValueError) as error:
        raise IdentityError(label) from error
    _need(isinstance(value, dict), label)
    return value


def _path(value: object) -> PurePosixPath:
    raw = os.fspath(value)
    _need(isinstance(raw, str) and '\\' not in raw and '\x00' not in raw, 'invalid_binding_path')
    path = PurePosixPath(raw)
    _need(path.is_absolute() and '..' not in path.parts and str(path) == raw, 'invalid_binding_path')
    return path


def _ancestors(fs, path: PurePosixPath, *, private_parent: bool) -> None:
    for parent in reversed(path.parents):
        info = fs.info(parent)
        _need(info is not None and info.kind == 'directory' and info.uid == 0 and not info.mode & 0o022,
              'untrusted_path_ancestor')
    if private_parent:
        _need(fs.info(path.parent).mode == 0o700, 'component_directory_not_private')


def _file(fs, path: PurePosixPath, *, private: bool, maximum: int, optional: bool = False) -> bytes | None:
    _ancestors(fs, path, private_parent=private)
    info = fs.info(path)
    if info is None and optional:
        return None
    _need(info is not None and info.kind == 'file' and info.uid == 0 and info.nlink == 1,
          'untrusted_component_or_marker_file')
    _need(info.mode == 0o600 if private else not info.mode & 0o022,
          'unsafe_component_or_marker_permissions')
    _need(0 <= info.size <= maximum, 'component_or_marker_file_too_large')
    raw = fs.read_bytes(path)
    _need(len(raw) == info.size and len(raw) <= maximum, 'component_or_marker_changed_during_read')
    return raw


def _command(*arguments: str) -> str:
    try:
        process = subprocess.run(arguments, capture_output=True, text=True, timeout=10,
                                 env={**os.environ, 'LC_ALL': 'C'})
    except (OSError, subprocess.TimeoutExpired) as error:
        raise IdentityError('system_identity_probe_unavailable') from error
    _need(process.returncode == 0 and len(process.stdout) <= 262144, 'system_identity_probe_failed')
    return process.stdout.strip()


def system_probe() -> dict:
    """Read real identity and source-media ancestry; no mutating subprocesses."""
    try:
        model = Path('/proc/device-tree/model').read_bytes().rstrip(b'\0').decode('ascii')
        compatible = Path('/proc/device-tree/compatible').read_bytes().rstrip(b'\0').decode('ascii').split('\0')
        serial = Path('/proc/device-tree/serial-number').read_text().strip('\0\n ').lower()
        cid_path = Path('/sys/class/block/mmcblk0/device/cid')
        cid = cid_path.read_text().strip().lower() if cid_path.is_file() else None
        devices = json.loads(_command('lsblk', '--tree', '-J', '-p', '-o', 'PATH,TYPE,TRAN'))['blockdevices']
        ancestry = {}

        def visit(nodes, disk=None):
            for node in nodes:
                owner = node if node.get('type') == 'disk' else disk
                if owner is not None:
                    ancestry[node['path']] = (owner['path'], owner.get('tran'))
                visit(node.get('children', []), owner)

        visit(devices)
        result = {'model': model, 'compatible': compatible, 'physical_serial': serial, 'emmc_cid': cid}
        for label, mount in (('root', '/'), ('boot', '/boot/firmware')):
            source = _command('findmnt', '-n', '-o', 'SOURCE', mount)
            source = str(Path(source).resolve())
            _need(source in ancestry, 'boot_source_disk_unresolved')
            disk, transport = ancestry[source]
            result.update({label + '_source': source, label + '_disk': disk,
                           label + '_transport': transport,
                           label + '_partuuid': _command('findmnt', '-n', '-o', 'PARTUUID', mount)})
        return result
    except (OSError, UnicodeError, ValueError, KeyError, TypeError) as error:
        raise IdentityError('system_identity_probe_invalid') from error


def _actual(probe: Callable[[], dict]) -> tuple[dict, str]:
    actual = probe()
    _need(isinstance(actual, dict), 'invalid_system_identity')
    _need(isinstance(actual.get('model'), str) and actual['model'].startswith('Raspberry Pi Compute Module 5')
          and isinstance(actual.get('compatible'), (list, tuple))
          and 'raspberrypi,5-compute-module' in actual['compatible'], 'unsupported_CM5_model')
    serial = _hex(actual.get('physical_serial'), 16, 'invalid_actual_CM5_serial')
    if actual.get('emmc_cid') is not None:
        _hex(actual['emmc_cid'], 32, 'invalid_actual_eMMC_CID')
    return actual, serial


def _verify_portable(fs, actual: dict, serial: str) -> None:
    disk = actual.get('root_disk')
    _need(isinstance(disk, str) and re.fullmatch('/dev/sd[a-z]+', disk)
          and actual.get('boot_disk') == disk and actual.get('root_transport') == 'usb'
          and actual.get('boot_transport') == 'usb', 'portable_requires_same_USB_root_and_boot')
    for label in ('root', 'boot'):
        source = actual.get(label + '_source')
        partuuid = actual.get(label + '_partuuid')
        _need(isinstance(source, str) and re.fullmatch(re.escape(disk) + '[1-9][0-9]*', source)
              and isinstance(partuuid, str) and re.fullmatch('[0-9a-fA-F-]{8,64}', partuuid),
              'portable_source_partition_unresolved')
    _need(actual['root_source'] != actual['boot_source'] and actual['root_partuuid'] != actual['boot_partuuid'],
          'portable_requires_distinct_root_and_boot_partitions')
    image = _object(_file(fs, IMAGE, private=False, maximum=131072), 'invalid_USB_image_marker')
    adoption = _object(_file(fs, ADOPTION, private=False, maximum=131072), 'invalid_USB_adoption_marker')
    _need(type(image.get('format')) is int and image['format'] == 2
          and image.get('mode') == 'portable-emergency', 'unsupported_USB_image_marker')
    _need(image.get('root_partuuid') == actual['root_partuuid']
          and image.get('boot_partuuid') == actual['boot_partuuid'], 'USB_image_partitions_mismatch')
    _need(adoption.get('stage') == 'adopted'
          and _hex(adoption.get('physical_serial'), 16, 'invalid_adopted_CM5_serial') == serial
          and adoption.get('root_partuuid') == actual['root_partuuid']
          and type(adoption.get('revision')) is int and adoption['revision'] >= 2,
          'USB_adoption_identity_or_revision_mismatch')


def _verify_native_transition(fs, actual, serial, old_serial, bound_cid):
    """Qualify only this component's previously USB-bound same-board copy."""
    _need(old_serial == serial and bound_cid is not None
          and actual.get('emmc_cid') is not None
          and _hex(actual['emmc_cid'], 32, 'invalid_actual_eMMC_CID') == bound_cid,
          'native_conversion_requires_prior_same_CM5_and_CID')
    _need(actual.get('root_source') == '/dev/mmcblk0p2'
          and actual.get('boot_source') == '/dev/mmcblk0p1'
          and actual.get('root_disk') == actual.get('boot_disk') == '/dev/mmcblk0'
          and all(key in actual and actual[key] in (None, 'mmc')
                  for key in ('root_transport', 'boot_transport')), 'native_conversion_requires_own_eMMC_boot')
    parts = [actual.get(label + '_partuuid') for label in ('root', 'boot')]
    _need(all(isinstance(value, str) and re.fullmatch('[0-9a-fA-F-]{8,64}', value) for value in parts)
          and parts[0] != parts[1], 'native_conversion_partitions_unresolved')
    for path in (IMAGE, ADOPTION):
        _ancestors(fs, path, private_parent=False)
        _need(fs.info(path) is None, 'native_conversion_requires_removed_USB_markers')
    receipt_raw = _file(fs, RECEIPT, private=True, maximum=65536)
    receipt = _object(receipt_raw, 'invalid_own_component_receipt')
    _need(type(receipt.get('schema')) is int and receipt['schema'] == 1
          and receipt.get('installed') is True and receipt.get('mode') == 'portable'
          and receipt.get('runtime_version') == RUNTIME
          and receipt.get('runtime_archive_sha256') == RUNTIME_SHA256
          and receipt.get('component_version') in ('0.1.0', '0.1.1', '0.1.2')
          and isinstance(receipt.get('system_release_id'), str)
          and re.fullmatch(r'\d{4}-\d{2}-\d{2}-\d{6}', receipt['system_release_id'])
          and isinstance(receipt.get('manifest_sha256'), str)
          and re.fullmatch('[0-9a-f]{64}', receipt['manifest_sha256']),
          'native_conversion_requires_owned_portable_install_receipt')
    return receipt_raw


def resolve_binding(binding_file, state_file, system_probe: Callable[[], dict] = system_probe,
                    *, filesystem=None, readonly: bool = False) -> str:
    """Resolve explicit fixed/native binding or verified portable adoption.

    binding schema: {schema:1, mode:"fixed"|"portable", physical_serial:hex|null,
                     emmc_cid:hex|null (optional)}.
    Only /var/lib/bmi30-antenna-auto/{device.json,state.json} are writable.
    The installer creates device.json. A verified same-CM5/CID USB binding may
    become fixed after the normal native copy removes both USB markers. This
    transition changes only device.json and keeps the same board's preference.
    Tests inject a filesystem with info/read_bytes/atomic_write/unlink.
    """
    fs = filesystem if filesystem is not None else LocalFilesystem()
    _need(type(readonly) is bool, 'invalid_readonly_flag')
    if filesystem is None:
        _need(hasattr(os, 'geteuid') and os.geteuid() == 0, 'root_required_for_binding')
    binding_path, state_path = _path(binding_file), _path(state_file)
    _need(binding_path == BASE / 'device.json' and state_path == BASE / 'state.json',
          'only_own_antenna_binding_and_state_allowed')
    raw = _file(fs, binding_path, private=True, maximum=16384)
    binding = _object(raw, 'invalid_device_binding')
    _need(set(binding) <= {'schema', 'mode', 'physical_serial', 'emmc_cid'}
          and type(binding.get('schema')) is int and binding['schema'] == 1
          and binding.get('mode') in ('fixed', 'portable'), 'unsupported_device_binding')
    old_serial = binding.get('physical_serial')
    if old_serial is not None:
        old_serial = _hex(old_serial, 16, 'invalid_bound_CM5_serial')
    bound_cid = binding.get('emmc_cid')
    if bound_cid is not None:
        bound_cid = _hex(bound_cid, 32, 'invalid_bound_eMMC_CID')
    state_raw = _file(fs, state_path, private=True, maximum=4096, optional=True)
    if state_raw is not None:
        state = _object(state_raw, 'invalid_own_antenna_state')
        _need(set(state) == {'last_good_antenna'} and state['last_good_antenna'] in CHOICES,
              'refuse_to_reset_unknown_antenna_state')
    actual, serial = _actual(system_probe)
    if binding['mode'] == 'fixed':
        _need(old_serial is not None and old_serial == serial, 'fixed_binding_requires_matching_CM5')
        if bound_cid is not None:
            _need(actual.get('emmc_cid') is not None
                  and _hex(actual['emmc_cid'], 32, 'invalid_actual_eMMC_CID') == bound_cid,
                  'fixed_binding_eMMC_CID_mismatch')
        return serial

    if actual.get('root_source') == '/dev/mmcblk0p2':
        receipt_raw = _verify_native_transition(fs, actual, serial, old_serial, bound_cid)
        _need(not readonly, 'readonly_native_binding_conversion_required')
        _need(_file(fs, binding_path, private=True, maximum=16384) == raw,
              'binding_changed_before_native_conversion')
        _need(_file(fs, state_path, private=True, maximum=4096, optional=True) == state_raw,
              'antenna_state_changed_before_native_conversion')
        _need(_verify_native_transition(fs, actual, serial, old_serial, bound_cid) == receipt_raw,
              'receipt_changed_before_native_conversion')
        updated = dict(binding, mode='fixed', physical_serial=serial, emmc_cid=bound_cid)
        encoded = (json.dumps(updated, sort_keys=True, indent=2, allow_nan=False) + '\n').encode('utf8')
        fs.atomic_write(binding_path, encoded)
        saved = _object(_file(fs, binding_path, private=True, maximum=16384), 'invalid_binding_readback')
        _need(saved == updated, 'binding_atomic_readback_mismatch')
        _need(_file(fs, state_path, private=True, maximum=4096, optional=True) == state_raw,
              'antenna_state_changed_during_native_conversion')
        return serial

    _verify_portable(fs, actual, serial)
    captured_cid = actual.get('emmc_cid')
    if captured_cid is None and old_serial == serial:
        captured_cid = bound_cid
    if old_serial == serial and 'emmc_cid' in binding and bound_cid == captured_cid:
        return serial
    _need(not readonly, 'readonly_binding_change_required')
    # All provenance/path/state validation has finished. Removing only our
    # prior preference BEFORE committing a new identity is crash-safe: an
    # interrupted write may lose a preference but cannot reuse another CM5's.
    _need(_file(fs, binding_path, private=True, maximum=16384) == raw,
          'binding_changed_before_rebind')
    if state_raw is not None and old_serial != serial:
        _need(_file(fs, state_path, private=True, maximum=4096) == state_raw,
              'antenna_state_changed_before_reset')
        fs.unlink(state_path)
    _need(_file(fs, binding_path, private=True, maximum=16384) == raw,
          'binding_changed_before_commit')
    updated = dict(binding, physical_serial=serial, emmc_cid=captured_cid)
    encoded = (json.dumps(updated, sort_keys=True, indent=2, allow_nan=False) + '\n').encode('utf8')
    fs.atomic_write(binding_path, encoded)
    saved = _object(_file(fs, binding_path, private=True, maximum=16384), 'invalid_binding_readback')
    _need(saved == updated, 'binding_atomic_readback_mismatch')
    return serial
