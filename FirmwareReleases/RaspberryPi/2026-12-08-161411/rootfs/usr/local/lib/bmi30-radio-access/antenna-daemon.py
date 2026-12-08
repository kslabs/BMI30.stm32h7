"""BMI30 CM5 antenna controller. Profiles, AP and Bluetooth stay read-only.

GPIO/overlay operations are delegated to hardware.py. After one initial healthy
comparison, another trial requires a confirmed local link outage. The only
persistent preference is the last proven good antenna; physical identity is a
separate private per-media binding.
"""
from __future__ import annotations
import argparse
from collections.abc import Mapping
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, replace
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import threading
import time

CHOICES = frozenset(('internal', 'external'))
PROTECTION_REASONS = frozenset(('link_probe_unknown', 'NM_probe_unknown', 'route_probe_unknown',
    'gateway_probe_unknown', 'AP_probe_unknown', 'AP_clients_active', 'Bluetooth_probe_unknown',
    'Bluetooth_active', 'maintenance_probe_unknown', 'maintenance_busy', 'other_protection'))
POLICY_STATES = frozenset(('watch', 'debounce', 'trial', 'settle', 'cooldown'))
POLICY_REASONS = frozenset(('starting', 'healthy_link_kept', 'protected_probe_deferred',
    'retry_cooldown', 'link_state_unknown', 'antenna_readback_required', 'profile_changed_before_trial',
    'confirming_local_link_outage', 'confirmed_local_link_outage', 'initial_antenna_comparison',
    'initial_baseline_sampling', 'initial_candidate_sampling', 'initial_comparison_prior_preferred',
    'initial_comparison_candidate_preferred', 'initial_winner_stabilizing',
    'initial_comparison_stable_retained', 'initial_comparison_selection_not_applied',
    'candidate_observations_stale',
    'profile_changed_trial_aborted', 'protection_started_trial_aborted', 'antenna_readback_lost_trial_aborted',
    'prior_link_recovered_before_selection', 'candidate_link_acquired_stabilizing',
    'candidate_stable_retained', 'candidate_acquisition_timeout', 'candidate_stability_lost',
    'candidate_total_timeout', 'current_link_or_activity_protected',
    'restoration_deferred_while_protected', 'restoration_deferred_readback_unknown',
    'deferred_restoration_already_applied',
    'deferred_restoration_issued', 'restoration_deferred_readback_unknown'))
HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))


class ControllerError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    expected_cm5_serial: str | None = None
    boot_fallback: str | None = None
    sample_interval_seconds: float = 2.0
    startup_grace_seconds: float = 30.0
    policy: dict | None = None

    @classmethod
    def from_mapping(cls, value):
        if not isinstance(value, dict):
            raise ControllerError('invalid_config')
        if {'expected_cm5_serial', 'boot_fallback'} & value.keys():
            raise ControllerError('identity_and_fallback_are_private_runtime_binding')
        daemon_keys = {'sample_interval_seconds', 'startup_grace_seconds', 'policy'}
        interval = value.get('sample_interval_seconds', 2.0)
        grace = value.get('startup_grace_seconds', 30.0)
        for number, low, high in ((interval, 1, 30), (grace, 30, 600)):
            if isinstance(number, bool) or not isinstance(number, (int, float)) or not math.isfinite(number) or not low <= number <= high:
                raise ControllerError('invalid_sample_timing')
        policy = value.get('policy', {k: v for k, v in value.items() if k not in daemon_keys})
        if not isinstance(policy, dict):
            raise ControllerError('invalid_policy_config')
        return cls(sample_interval_seconds=float(interval), startup_grace_seconds=float(grace), policy=dict(policy))


def verify_identity(expected, reader=None):
    if not isinstance(expected, str) or not re.fullmatch('[0-9a-f]{16}', expected) or int(expected, 16) == 0:
        raise ControllerError('private_identity_binding_required')
    if reader is None:
        reader = lambda: Path('/proc/device-tree/serial-number').read_text().strip('\0\n ').lower()
    try:
        actual = reader()
    except OSError as exc:
        raise ControllerError('identity_unavailable') from exc
    if actual != expected:
        raise ControllerError('different_CM5')
    return True


def secure_directory(path):
    path = Path(path)
    if path.is_symlink():
        raise ControllerError('unsafe_state_directory')
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.is_dir():
        raise ControllerError('unsafe_state_directory')
    path.chmod(0o700)
    return path


def atomic_json(path, value):
    path = Path(path)
    if path.is_symlink():
        raise ControllerError('unsafe_state_file')
    temporary = path.with_name(path.name + '.tmp-' + str(os.getpid()))
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(temporary, flags, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf8') as stream:
            json.dump(value, stream, ensure_ascii=False, sort_keys=True)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        path.chmod(0o600)
    finally:
        if temporary.exists():
            temporary.unlink()


def load_last_good(state_file):
    path = Path(state_file)
    if not path.exists():
        return None
    if path.is_symlink() or not path.is_file():
        raise ControllerError('unsafe_state_file')
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ControllerError('invalid_last_good_state') from exc
    if not isinstance(value, dict) or set(value) != {'last_good_antenna'} or value['last_good_antenna'] not in CHOICES:
        raise ControllerError('invalid_last_good_state')
    return value['last_good_antenna']


def public_context(sample):
    """Copy only observer bits; no SSID, BSSID, raw profile or free-form text."""
    sample = sample if isinstance(sample, dict) else {}
    result = {}
    for key in ('associated', 'gateway_ok', 'gateway_route_missing', 'protected', 'maintenance_busy', 'STA_profile_known'):
        value = sample.get(key)
        if value is None or type(value) is bool:
            result[key] = value
    for key in ('frequency_mhz', 'rssi_dbm', 'AP_clients', 'Bluetooth_connections'):
        value = sample.get(key)
        if value is None or not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value):
            result[key] = value
    reasons = sample.get('protection_reasons', [])
    if not isinstance(reasons, (list, tuple)):
        reasons = ['other_protection']
    result['protection_reasons'] = sorted({reason if reason in PROTECTION_REASONS else 'other_protection'
                                         for reason in reasons if isinstance(reason, str)})
    return result


def public_policy(value):
    value = value if isinstance(value, dict) else {}
    result = {'state': value.get('state') if value.get('state') in POLICY_STATES else None}
    reason = value.get('reason')
    result['reason'] = reason if reason in POLICY_REASONS else None
    for key in ('prior', 'candidate', 'last_good'):
        result[key] = value.get(key) if value.get(key) in CHOICES else None
    if type(value.get('failed_trials')) is int and value['failed_trials'] >= 0:
        result['failed_trials'] = value['failed_trials']
    return result


def public_event(record):
    """Closed event schema also sanitizes records retained across a restart."""
    kinds = {'transition', 'select_requested', 'selected', 'select_suppressed',
             'select_failed', 'persist_requested', 'persisted_last_good'}
    if not isinstance(record, dict) or record.get('event') not in kinds:
        return None
    timestamp = record.get('timestamp_monotonic')
    if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)) or not math.isfinite(timestamp):
        return None
    result = {'schema': 1, 'event': record['event'], 'timestamp_monotonic': timestamp,
              'context': public_context(record.get('context')),
              'policy': public_policy(record.get('policy'))}
    reason = record.get('reason')
    if isinstance(reason, str):
        bare_reason = reason.removeprefix('rollback:')
        if bare_reason in POLICY_REASONS:
            result['reason'] = reason
    for key in ('choice', 'from_antenna'):
        if record.get(key) in CHOICES:
            result[key] = record[key]
    if type(record.get('changed')) is bool:
        result['changed'] = record['changed']
    previous = record.get('previous')
    if isinstance(previous, dict):
        result['previous'] = {'context': public_context(previous.get('context')),
                              'policy': public_policy(previous.get('policy'))}
    return result


class EventRing:
    """Volatile root-private JSONL ring, bounded by bytes and event count."""
    def __init__(self, path, *, max_bytes=128*1024, max_events=256):
        self.path, self.max_bytes = Path(path), max_bytes
        self.records = deque(maxlen=max_events)
        if self.path.is_symlink():
            raise ControllerError('unsafe_event_file')
        if self.path.exists():
            with self.path.open('rb') as stream:
                stream.seek(0, os.SEEK_END)
                size = stream.tell()
                stream.seek(max(0, size-max_bytes))
                tail = stream.read(max_bytes)
            for line in tail.splitlines():
                try:
                    value = public_event(json.loads(line))
                except (ValueError, UnicodeDecodeError):
                    continue
                if value is not None:
                    self.records.append(value)

    def append(self, record):
        value = public_event(record)
        if value is None:
            raise ControllerError('invalid_event_record')
        self.records.append(value)
        lines = [json.dumps(item, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode()+b'\n'
                 for item in self.records]
        while lines and sum(map(len, lines)) > self.max_bytes:
            lines.pop(0)
            self.records.popleft()
        data = b''.join(lines)
        temporary = self.path.with_name(self.path.name+'.tmp-'+str(os.getpid()))
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            self.path.chmod(0o600)
        finally:
            if temporary.exists():
                temporary.unlink()


class PidLock:
    def __init__(self, path):
        self.path, self.stream = Path(path), None

    def __enter__(self):
        import fcntl
        flags = os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0)
        descriptor = os.open(self.path, flags, 0o600)
        self.stream = os.fdopen(descriptor, 'r+')
        try:
            fcntl.flock(self.stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self.stream.close()
            self.stream = None
            raise ControllerError('controller_already_running') from exc
        self.stream.seek(0)
        self.stream.truncate()
        self.stream.write(str(os.getpid()) + '\n')
        self.stream.flush()
        return self

    def __exit__(self, *_):
        if self.stream is not None:
            self.stream.close()
            self.stream = None


@dataclass(frozen=True)
class CommandResult:
    code: int | None
    stdout: str


def readonly_command(args, timeout):
    """Call only closed read-only command constructions from Probe below."""
    try:
        process = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                                 env={**os.environ, 'LC_ALL': 'C'})
        return CommandResult(process.returncode, process.stdout)
    except (OSError, subprocess.SubprocessError):
        return CommandResult(None, '')



def _bmi30_service_bt_addresses(status_path=Path('/run/bmi30-network/status.json'),
                                 settings_path=Path('/var/lib/bmi30-access/settings.json')):
    # This file is written only after the network owner authenticates Session.
    # Unknown, stale, writable or incomplete data keeps the original guard.
    def read(path, absent=None):
        try:
            flags=os.O_RDONLY|getattr(os,'O_NOFOLLOW',0)|getattr(os,'O_NONBLOCK',0)
            with os.fdopen(os.open(path,flags),'rb') as stream:
                info=os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid!=0 or info.st_mode&0o022
                        or info.st_size>2*1024*1024):
                    return None
                value=json.loads(stream.read(2*1024*1024+1))
                return value if isinstance(value,dict) else None
        except FileNotFoundError:
            return absent
        except (OSError,ValueError,TypeError):
            return None
    prefs=read(settings_path,{})
    if prefs is None or prefs.get('radio_enabled',True) is not True:
        return set()
    state=read(status_path)
    if not state or state.get('routing_tick_ok') is not True or state.get('stale',False):
        return set()
    stamp=state.get('checked_mono')
    if type(stamp) not in (int,float) or not math.isfinite(stamp) or not 0<=time.monotonic()-stamp<60:
        return set()
    bluetooth=state.get('bluetooth')
    if not isinstance(bluetooth,dict) or bluetooth.get('enabled') is not True:
        return set()
    peers=bluetooth.get('peers')
    if not isinstance(peers,list) or len(peers)>4:
        return set()
    addresses=set();identities=set()
    for peer in peers:
        if not isinstance(peer,dict):return set()
        identity=peer.get('id');address=peer.get('address')
        if (not isinstance(identity,str) or not re.fullmatch(r'BMI30-[A-Z0-9-]{1,50}',identity)
                or not isinstance(address,str) or not re.fullmatch(r'(?:[\da-fA-F]{2}:){5}[\da-fA-F]{2}',address)
                or identity in identities or address.upper() in addresses):
            return set()
        identities.add(identity);addresses.add(address.upper())
    return addresses


def _bmi30_other_bt_profiles(objects):
    # A peer can also have a GATT or audio use.  Preserve that protection even
    # when the same controller address has an authenticated RFCOMM group link.
    protected=set()
    for interfaces in objects.values():
        gatt=interfaces.get('org.bluez.GattService1')
        if isinstance(gatt,Mapping) and gatt.get('Device'):
            protected.add(str(gatt['Device']))
        audio=interfaces.get('org.bluez.MediaTransport1')
        if isinstance(audio,Mapping) and audio.get('Device'):
            protected.add(str(audio['Device']))
    return protected


def bluez_connected_count():
    """Read BlueZ's structured state; never expose names, addresses or keys.

    bluetoothctl may mix asynchronous [CHG] chatter into command output. D-Bus
    ObjectManager is the authority, and all failures remain unknown/protected.
    """
    try:
        import dbus
    except ImportError as exc:
        raise ControllerError('Bluetooth_provider_unavailable') from exc
    bus = dbus.SystemBus()
    proxy = bus.get_object('org.bluez', '/', introspect=False)
    manager = dbus.Interface(proxy, 'org.freedesktop.DBus.ObjectManager')
    objects = manager.GetManagedObjects(timeout=3)
    if not isinstance(objects, Mapping) or any(not isinstance(interfaces, Mapping) for interfaces in objects.values()):
        raise ControllerError('Bluetooth_state_unknown')
    if not any('org.bluez.Adapter1' in interfaces for interfaces in objects.values()):
        return 0
    service_addresses = _bmi30_service_bt_addresses()
    other_profiles = _bmi30_other_bt_profiles(objects)
    count = 0
    for device_path, interfaces in objects.items():
        properties = interfaces.get('org.bluez.Device1')
        if properties is None:
            continue
        if not isinstance(properties, Mapping) or 'Connected' not in properties:
            raise ControllerError('Bluetooth_state_unknown')
        connected = properties['Connected']
        if not isinstance(connected, (bool, int)) or connected not in (0, 1):
            raise ControllerError('Bluetooth_state_unknown')
        address = str(properties.get('Address', '')).upper()
        count += int(bool(connected) and (address not in service_addresses or str(device_path) in other_profiles))
    return count


class Probe:
    def __init__(self, observation_type, *, command=readonly_command,
                 net_dir=Path('/sys/class/net'), bluetooth_dir=Path('/sys/class/bluetooth'),
                 busy_path=Path('/run/bmi30-access/busy'), clock=time.monotonic,
                 bluetooth_provider=bluez_connected_count):
        self.observation_type, self.command = observation_type, command
        self.net_dir, self.bluetooth_dir, self.busy_path = Path(net_dir), Path(bluetooth_dir), Path(busy_path)
        self.clock = clock
        self.bluetooth_provider = bluetooth_provider

    def collect(self, current_antenna):
        reasons = []
        link = self.command(['iw', 'dev', 'wlan0', 'link'], 3)
        associated = None
        bssid = frequency = rssi = None
        if link.code == 0 and re.search(r'^\s*Not connected\.\s*$', link.stdout, re.M):
            associated = False
        elif link.code == 0:
            found = re.search(r'^\s*Connected to ([0-9a-fA-F:]{17})\b', link.stdout, re.M)
            if found:
                associated = True
                bssid = found.group(1).lower()
                found_frequency = re.search(r'^\s*freq:\s*(\d+)\s*$', link.stdout, re.M)
                found_rssi = re.search(r'^\s*signal:\s*(-?\d+(?:\.\d+)?)\s+dBm\s*$', link.stdout, re.M)
                frequency = int(found_frequency.group(1)) if found_frequency else None
                rssi = float(found_rssi.group(1)) if found_rssi else None
        if associated is None:
            reasons.append('link_probe_unknown')

        nm = self.command(['nmcli', '-t', '-f', 'UUID,TYPE,DEVICE', 'connection', 'show', '--active'], 3)
        uuid = None
        if nm.code != 0:
            reasons.append('NM_probe_unknown')
        else:
            rows = [line.split(':') for line in nm.stdout.splitlines() if line.strip()]
            wlan = [parts for parts in rows if len(parts) == 3 and parts[1] == '802-11-wireless' and parts[2] == 'wlan0']
            if len(wlan) > 1 or any(len(parts) != 3 for parts in rows):
                reasons.append('NM_probe_unknown')
            elif wlan:
                if re.fullmatch('[0-9a-fA-F-]{36}', wlan[0][0]):
                    uuid = wlan[0][0]
                else:
                    reasons.append('NM_probe_unknown')

        route = self.command(['ip', '-j', '-4', 'route', 'show', 'default', 'dev', 'wlan0'], 3)
        gateway_ok = None
        gateway = None
        gateway_route_missing = False
        try:
            routes = json.loads(route.stdout) if route.code == 0 else None
            if not isinstance(routes, list) or any(not isinstance(row, dict) for row in routes):
                raise ValueError()
            gateways = {str(ipaddress.IPv4Address(row['gateway'])) for row in routes if isinstance(row, dict) and 'gateway' in row}
            if len(gateways) > 1:
                raise ValueError()
            gateway = next(iter(gateways), None)
            if not routes and associated is True and uuid is not None:
                # This deployment requires an IPv4 default gateway. A known
                # existing STA without one has not established local access;
                # distinguish it from a failed/unknown route query.
                gateway_ok = False
                gateway_route_missing = True
        except (ValueError, TypeError, KeyError):
            reasons.append('route_probe_unknown')
        if gateway:
            ping = self.command(['ping', '-n', '-c', '1', '-W', '1', '-I', 'wlan0', gateway], 3)
            if ping.code in (0, 1):
                gateway_ok = ping.code == 0
            else:
                reasons.append('gateway_probe_unknown')

        ap_clients = None
        try:
            if not (self.net_dir / 'wlan0ap').exists():
                ap_clients = 0
            else:
                stations = self.command(['iw', 'dev', 'wlan0ap', 'station', 'dump'], 3)
                if stations.code == 0:
                    ap_clients = len(re.findall(r'^Station\s+[0-9a-fA-F:]{17}\b', stations.stdout, re.M))
                else:
                    reasons.append('AP_probe_unknown')
        except OSError:
            reasons.append('AP_probe_unknown')
        if ap_clients:
            reasons.append('AP_clients_active')

        bluetooth_connected = None
        try:
            adapters = list(self.bluetooth_dir.glob('hci*')) if self.bluetooth_dir.exists() else []
            if not adapters:
                bluetooth_connected = 0
            else:
                bluetooth_connected = self.bluetooth_provider()
                if type(bluetooth_connected) is not int or bluetooth_connected < 0:
                    raise ControllerError('Bluetooth_state_unknown')
        except Exception:
            bluetooth_connected = None
            reasons.append('Bluetooth_probe_unknown')
        if bluetooth_connected:
            reasons.append('Bluetooth_active')
        try:
            busy = self.busy_path.exists() or self.busy_path.is_symlink()
        except OSError:
            busy = True
            reasons.append('maintenance_probe_unknown')
        if busy:
            reasons.append('maintenance_busy')
        observation = self.observation_type(timestamp=self.clock(), associated=associated,
            gateway_ok=gateway_ok, sta_uuid=uuid, bssid=bssid, frequency=frequency,
            rssi=rssi, protected=bool(reasons), current_antenna=current_antenna)
        public = {'associated': associated, 'gateway_ok': gateway_ok,
                  'gateway_route_missing': gateway_route_missing, 'frequency_mhz': frequency,
                  'rssi_dbm': rssi, 'protected': bool(reasons), 'protection_reasons': sorted(set(reasons)),
                  'AP_clients': ap_clients, 'Bluetooth_connections': bluetooth_connected,
                  'maintenance_busy': busy, 'STA_profile_known': uuid is not None}
        return observation, public


def validated_profile(observation):
    """An NM-active profile still negotiating access is not a hard binding."""
    return (observation.sta_uuid if observation.associated is True
            and observation.gateway_ok is True and observation.sta_uuid else None)


class Controller:
    def __init__(self, settings, hardware, policy_factory, observation_type, select_type, persist_type,
                 *, state_dir, run_dir, probe=None, identity_reader=None,
                 clock=time.monotonic, stop_event=None, wait=None, lock_factory=PidLock):
        self.settings, self.hardware, self.policy_factory = settings, hardware, policy_factory
        self.observation_type, self.select_type, self.persist_type = observation_type, select_type, persist_type
        self.state_dir, self.run_dir = Path(state_dir), Path(run_dir)
        self.clock, self.stop = clock, stop_event or threading.Event()
        self.wait = wait or self.stop.wait
        self.identity_reader, self.lock_factory = identity_reader, lock_factory
        self.probe = probe or Probe(observation_type, clock=clock)
        self.policy = None
        self.owned = False
        self.preflight = None
        self.last_sample = None
        self.last_action = None
        self.events = None
        self._previous_transition = None

    def _event(self, kind, **fields):
        if self.events is not None:
            self.events.append({'event': kind, 'timestamp_monotonic': self.clock(),
                'context': public_context(self.last_sample),
                'policy': public_policy(self.policy.public_status() if self.policy else None), **fields})

    def _record_transition(self):
        context = public_context(self.last_sample)
        policy = public_policy(self.policy.public_status() if self.policy else None)
        signature = (policy['state'], context.get('protected'), tuple(context['protection_reasons']),
                     context.get('associated'), context.get('gateway_ok'))
        previous = self._previous_transition
        if previous is None or signature != previous[0]:
            self._event('transition', previous=previous[1] if previous else None)
            self._previous_transition = (signature, {'context': context, 'policy': policy})

    def _status(self, phase, error_code=None):
        self._record_transition()
        payload = {'schema': 1, 'phase': phase, 'updated_monotonic': self.clock(),
                   'controller_owns_GPIO': self.owned, 'boot_fallback': self.settings.boot_fallback,
                   'observation': public_context(self.last_sample), 'last_action': self.last_action,
                   'policy': self.policy.public_status() if self.policy else None}
        if error_code:
            payload['error_code'] = error_code
        atomic_json(self.run_dir / 'status.json', payload)
        return payload

    def check(self):
        verify_identity(self.settings.expected_cm5_serial, self.identity_reader)
        hardware = self.hardware.preflight()
        current = hardware.get('selection')
        if current not in CHOICES:
            raise ControllerError('unknown_live_boot_selection')
        self.settings = replace(self.settings, boot_fallback=current)
        observation, sample = self.probe.collect(current)
        # Validate policy/state without observing or changing any actuator.
        policy = self.policy_factory(self.settings.policy,
                                     last_good=load_last_good(self.state_dir / 'state.json'),
                                     profile_uuid=validated_profile(observation))
        return {'ok': True, 'read_only': True, 'GPIO_acquired': False,
                'identity_verified': True, 'hardware': hardware, 'observation': public_context(sample),
                'policy': policy.public_status()}

    def _current(self):
        return self.hardware.current() if self.owned else self.preflight.get('selection', self.settings.boot_fallback)

    def _expired(self, started, max_runtime):
        return self.stop.is_set() or max_runtime is not None and self.clock() - started >= max_runtime

    @contextmanager
    def _hardware_session(self):
        """Cleanup occurs before the outer PID flock is released."""
        failure = None
        try:
            yield
        except BaseException as exc:
            failure = exc
            try:
                self._status('error', 'controller_operation_failed')
            except Exception:
                pass
            raise
        finally:
            try:
                self.hardware.close()
                self.owned = False
            except BaseException:
                try:
                    self._status('error', 'hardware_cleanup_failed')
                except Exception:
                    pass
                if failure is None:
                    raise
            else:
                self._status('stopped', 'controller_operation_failed' if failure else None)

    def run(self, max_runtime=None):
        if max_runtime is not None and (not math.isfinite(max_runtime) or max_runtime <= 0):
            raise ControllerError('invalid_max_runtime')
        verify_identity(self.settings.expected_cm5_serial, self.identity_reader)
        self.preflight = self.hardware.preflight()
        fallback = self.preflight.get('selection')
        if fallback not in CHOICES:
            raise ControllerError('unknown_live_boot_selection')
        self.settings = replace(self.settings, boot_fallback=fallback)
        secure_directory(self.state_dir)
        secure_directory(self.run_dir)
        started = self.clock()
        with self.lock_factory(self.run_dir / 'controller.lock'), self._hardware_session():
                self.events = EventRing(self.run_dir / 'events.jsonl')
                last_good = load_last_good(self.state_dir / 'state.json')
                while not self.stop.is_set():
                    elapsed = self.clock() - started
                    if max_runtime is not None and elapsed >= max_runtime:
                        break
                    observation, self.last_sample = self.probe.collect(self._current())
                    if self._expired(started, max_runtime):
                        break
                    elapsed = self.clock() - started
                    if self.policy is None:
                        self.policy = self.policy_factory(self.settings.policy, last_good=last_good,
                                                          profile_uuid=validated_profile(observation))
                    self._record_transition()
                    if elapsed < self.settings.startup_grace_seconds:
                        self._status('startup_grace')
                    elif not self.owned and observation.protected:
                        self._status('protected_wait')
                    else:
                        if not self.owned:
                            self.hardware.acquire()
                            self.owned = True
                            # Re-read hardware ownership before policy sees a sample.
                            observation, self.last_sample = self.probe.collect(self._current())
                            if self._expired(started, max_runtime):
                                break
                        actions = self.policy.observe(observation)
                        self._record_transition()
                        for action in actions:
                            if self._expired(started, max_runtime):
                                self.stop.set()
                                break
                            if isinstance(action, self.select_type):
                                if action.choice not in CHOICES:
                                    raise ControllerError('invalid_selection_action')
                                self._event('select_requested', choice=action.choice, reason=action.reason)
                                rollback = isinstance(action.reason, str) and action.reason.startswith('rollback:')
                                if not rollback:
                                    fresh, public = self.probe.collect(self._current())
                                    self.last_sample = public
                                    self._record_transition()
                                    if self._expired(started, max_runtime):
                                        self.stop.set()
                                        break
                                    profile_changed = (observation.sta_uuid is not None and fresh.sta_uuid is not None
                                                       and fresh.sta_uuid != observation.sta_uuid)
                                    initial_comparison = action.reason == 'initial_antenna_comparison'
                                    if fresh.protected or profile_changed or (not initial_comparison and fresh.associated is True and fresh.gateway_ok is True):
                                        self.last_action = {'action': 'probe_suppressed',
                                            'reason': 'current_link_or_activity_protected',
                                            'context': public_context(self.last_sample)}
                                        self._event('select_suppressed', choice=action.choice,
                                                    reason='current_link_or_activity_protected')
                                        continue
                                prior = self._current()
                                if prior != action.choice:
                                    try:
                                        self.hardware.select(action.choice)
                                    except BaseException:
                                        self.last_action = {'action': 'selection_failed', 'choice': action.choice,
                                            'reason': action.reason, 'context': public_context(self.last_sample)}
                                        self._event('select_failed', choice=action.choice, from_antenna=prior,
                                                    reason=action.reason)
                                        raise
                                if self._current() != action.choice:
                                    raise ControllerError('selection_readback_failed')
                                self.last_action = {'action': 'selected', 'choice': action.choice,
                                    'reason': action.reason, 'context': public_context(self.last_sample)}
                                self._event('selected', choice=action.choice, from_antenna=prior,
                                            reason=action.reason, changed=prior != action.choice)
                            elif isinstance(action, self.persist_type):
                                if action.choice not in CHOICES or self._current() != action.choice:
                                    raise ControllerError('unproven_last_good_action')
                                self._event('persist_requested', choice=action.choice)
                                atomic_json(self.state_dir / 'state.json', {'last_good_antenna': action.choice})
                                self.last_action = {'action': 'persisted_last_good', 'choice': action.choice,
                                                    'context': public_context(self.last_sample)}
                                self._event('persisted_last_good', choice=action.choice)
                            else:
                                raise ControllerError('unknown_policy_action')
                        self._status('monitoring')
                    remaining = self.settings.sample_interval_seconds
                    if max_runtime is not None:
                        remaining = min(remaining, max(0, max_runtime - (self.clock() - started)))
                    if remaining > 0:
                        self.wait(remaining)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    operation = parser.add_mutually_exclusive_group(required=True)
    operation.add_argument('--check', action='store_true')
    operation.add_argument('--run', action='store_true')
    operation.add_argument('--cleanup', action='store_true')
    parser.add_argument('--config', type=Path, default=Path('/etc/bmi30-antenna-auto/config.json'))
    parser.add_argument('--state-dir', type=Path, default=Path('/var/lib/bmi30-antenna-auto'))
    parser.add_argument('--run-dir', type=Path, default=Path('/run/bmi30-antenna-auto'))
    parser.add_argument('--max-runtime', type=float)
    args = parser.parse_args(argv)
    try:
        if args.config.exists():
            if args.config.is_symlink():
                raise ControllerError('unsafe_config')
            settings = Settings.from_mapping(json.loads(args.config.read_text()))
        elif args.cleanup:
            settings = Settings()
        else:
            raise ControllerError('config_missing')
        from identity import resolve_binding
        bound_serial = resolve_binding(str(args.state_dir / 'device.json'), str(args.state_dir / 'state.json'),
                                       readonly=args.check or args.cleanup)
        verify_identity(bound_serial)
        settings = replace(settings, expected_cm5_serial=bound_serial)
        if args.run or args.cleanup:
            if not hasattr(os, 'geteuid') or os.geteuid() != 0:
                raise ControllerError('root_required')
        from hardware import AntennaHardware, cleanup_owned_overlay
        if args.cleanup:
            result = cleanup_owned_overlay(args.run_dir)
            print(json.dumps({'ok': True, 'cleanup': result}))
            return 0
        from policy import AntennaPolicy, Observation, Select, PersistLastGood
        hardware = AntennaHardware(args.run_dir, boot_fallback=None)
        stop = threading.Event()
        def request_stop(*_):
            stop.set()
        previous = {}
        if args.run:
            for signum in (signal.SIGINT, signal.SIGTERM):
                previous[signum] = signal.signal(signum, request_stop)
        try:
            controller = Controller(settings, hardware, AntennaPolicy, Observation, Select, PersistLastGood,
                                    state_dir=args.state_dir, run_dir=args.run_dir, stop_event=stop)
            if args.check:
                print(json.dumps(controller.check()))
            else:
                controller.run(max_runtime=args.max_runtime)
                print(json.dumps({'ok': True, 'stopped': True}))
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
        return 0
    except BaseException as exc:
        # Never echo subprocess stderr, NM metadata, SSIDs, BSSIDs or credentials.
        print(json.dumps({'ok': False, 'error_type': type(exc).__name__,
                          'error_code': str(exc) if isinstance(exc, ControllerError) or type(exc).__name__ == 'IdentityError' else 'operation_failed'}))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
