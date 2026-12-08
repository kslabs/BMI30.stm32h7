"""Finish only the EEPROM step of an authorized, already verified eMMC restore."""
import fcntl
import re
import subprocess

from usb_recovery_common import (MODULE, STATE, Refused, command, config, read_json,
                                 write_json)
from usb_recovery_wifi_target import finish_backup, fsync_dir


SETTING = 'Checking permanent USB boot priority.'
FAILED = 'The eMMC copy is verified. USB boot priority could not be verified.'
SUCCESS = 'The eMMC copy and permanent USB boot priority are verified.'
CHECKPOINT = 'verified-emmc.json'


def save_copy(job, plan, copy):
    """Persist the disk result before the first access to the board EEPROM."""
    write_json(job / CHECKPOINT, dict(copy=copy, plan_id=plan['id'],
                                     binding=plan['binding'], serial=plan['source_serial']))
    fsync_dir(job)


def verified_copy(job, plan):
    record = read_json(job / CHECKPOINT, {})
    copy = record.get('copy', {})
    if not (plan.get('kind') == 'emmc-restore' and plan.get('authorized') is True
            and plan['target_path'] == '/dev/mmcblk0' and job.name == plan['id'] == record.get('plan_id')
            and plan['binding'] == record.get('binding') and plan['source_serial'] == record.get('serial')
            and copy.get('verified_copy') is True and copy.get('kind') == 'emmc-restore'
            and re.fullmatch('[a-f0-9]{8}-02', copy.get('root_partuuid', ''))):
        raise Refused('Missing verified eMMC restore for this operation.')
    return copy


def finish_order(job, plan, stage, check_binding):
    copy = verified_copy(job, plan)
    stage(job, 'finishing', 99, SETTING, finishing_step='boot-order', boot_order_verified=False, **copy)
    try:
        # A retry cannot use the receipt to operate on a different board or disk.
        inv, _ = check_binding(plan, config())
        if (inv['physical_serial'] != plan['source_serial'] or inv['root_source'] != plan['root_source']
                or inv['boot_source'] != plan['boot_source']):
            raise Refused('Restore source changed.')
        for n in (1, 2):
            part = command('blkid', '-s', 'PARTUUID', '-o', 'value', '/dev/mmcblk0p' + str(n))
            if part.lower() != copy['root_partuuid'][:-1] + str(n):
                raise Refused('Restored eMMC partition changed.')
        from usb_recovery_boot_order import ensure_usb_first
        receipt = ensure_usb_first()
        if (receipt.get('order') != '0xf2614' or receipt.get('verified') is not True
                or type(receipt.get('changed')) is not bool
                or not re.fullmatch('[a-f0-9]{64}', receipt.get('sha256', ''))):
            raise Refused('EEPROM readback did not confirm the requested order.')
    except Exception as error:
        stage(job, 'failed', 99, FAILED, finishing_step='boot-order', boot_order_verified=False,
              error_type=type(error).__name__, boot_order_error=str(error)[:350], **copy)
        # The enclosing worker's generic error handler would erase the disk receipt.
        raise SystemExit(1) from error
    stage(job, 'complete', 100, SUCCESS, boot_order_verified=True, boot_order=receipt, **copy)
    try:
        finish_backup(job)
    except OSError:
        pass


def retry_worker(job, stage, check_binding):
    if job.parent != STATE / 'jobs' or not re.fullmatch('[a-f0-9]{32}', job.name):
        raise Refused('Invalid recovery job.')
    with (STATE / 'worker.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if read_json(STATE / 'latest.json', {}).get('id') != job.name:
            raise Refused('A newer recovery operation has started.')
        finish_order(job, read_json(job / 'plan.json', {}), stage, check_binding)


def request_retry(data, state):
    identity = str(data.get('id', ''))
    if not re.fullmatch('[a-f0-9]{32}', identity):
        raise Refused('Invalid recovery job.')
    with (STATE / 'start.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # state() checks both active mounts, board, boot ID, disk binding and
        # current eMMC availability. A receipt from an earlier boot is archival.
        live = state()
        if (live['copy']['kind'] != 'emmc-restore' or not live['can_write']
                or not live['emmc']['available']):
            raise Refused('USB boot and an available internal eMMC are required.')
        operation = live['operation']
        if (operation.get('id') != identity or operation.get('stage') != 'failed'
                or operation.get('kind') != 'emmc-restore' or operation.get('verified_copy') is not True
                or operation.get('finishing_step') != 'boot-order'):
            raise Refused('No verified eMMC copy awaiting boot priority.')
        directory = STATE / 'jobs' / identity
        verified_copy(directory, read_json(directory/'plan.json', {}))
        unit = 'bmi30-usb-write-' + identity + '-boot-order'
        if subprocess.run(['systemctl', 'is-active', '--quiet', unit], timeout=5).returncode == 0:
            raise Refused('USB boot priority is already being checked.')
        command('systemd-run', '--quiet', '--collect', '--unit=' + unit, '--property=RuntimeMaxSec=600',
                '/usr/bin/python3', str(MODULE / 'usb_recovery_worker.py'), str(directory),
                '--boot-order-only', timeout=12)
        write_json(STATE / 'latest.json', {'id': identity, 'unit': unit})
    return {'ok': True, 'started': True}
