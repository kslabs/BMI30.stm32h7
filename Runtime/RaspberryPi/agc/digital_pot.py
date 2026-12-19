"""MCP4261 controls on the live Core owner's USB session."""
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import re
import struct
import tempfile
import threading
import time

from .board_info import read_board_info
from .capabilities import FeatureUnavailable, for_stream
from .relay_control import canonical_com1_uid, usb_session


REQUEST = 0x55
READ_WIPERS = 0x8000
FEATURE = "digital_pot"
UID = re.compile(r"[0-9A-F]{24}")


def valid_position(value):
    return type(value) is int and 0 <= value <= 256


ANTENNAS = ("upper", "lower")  # detector order. Wiper order is reversed.
MAX_TARGET = (1 << 53) - 1  # exact integers in the browser
DEFAULT_PERIOD_S = 2
DEADBAND_PERCENT = 5


def valid_period(value):
    return type(value) is int and 1 <= value <= 60


class MeanCycle:
    """One antenna at a constant gain. Settle for half a period, then average."""
    def __init__(self, now):
        self.start = self.last = now
        self.total = 0.0
        self.count = 0

    def observe(self, now, period, level):
        if now - self.last > min(period / 2, 1.0):
            # Do not finish an old window when detector results resume.
            self.start = now
            self.total = 0.0
            self.count = 0
        self.last = now
        elapsed = now - self.start
        if elapsed < period / 2:
            return None
        self.total += level
        self.count += 1
        if elapsed < period:
            return None
        return self.total / self.count, self.count


def gain(code):
    """Magnitude of the inverting amplifier, nominal A to W+B resistance."""
    return (1000.0 + 50000.0 * (256 - code) / 256) / 15000.0


def valid_target(value):
    return type(value) is int and 0 < value <= MAX_TARGET


def decode_pot(data):
    raw = bytes(data)
    if len(raw) != 12:
        raise ValueError("Invalid POT1 reply length")
    magic, version, status, token, w0, w1 = struct.unpack("<4sBBHHH", raw)
    if magic != b"POT1" or version != 1 or status > 4:
        raise ValueError("Invalid POT1 reply")
    if status == 2 and (w0 > 256 or w1 > 256):
        raise ValueError("POT1 returned an invalid wiper code")
    return status, token, (w0, w1)


def load_settings(path):
    try:
        obj = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {"version": 1, "boards": {}}
    if not isinstance(obj, dict) or type(obj.get("version")) is not int or obj["version"] != 1 or not isinstance(obj.get("boards"), dict):
        raise ValueError("Invalid digital potentiometer settings")
    for uid, board in obj["boards"].items():
        if not UID.fullmatch(uid) or not isinstance(board, dict) or type(board.get("auto_requested")) is not bool:
            raise ValueError("Invalid saved digital potentiometer board")
        targets = board.get("targets", {})
        if not isinstance(targets, dict) or any(k not in ANTENNAS or not valid_target(v) for k,v in targets.items()):
            raise ValueError("Invalid AGC target")
        if not valid_period(board.get("period_s", DEFAULT_PERIOD_S)):
            raise ValueError("Invalid AGC period")
        # Previous releases saved a placeholder checkbox. Never arm it on upgrade.
        if len(targets) != 2:
            board["auto_requested"] = False
        channels = board.get("channels")
        if not isinstance(channels, dict) or any(k not in ("0", "1") or not valid_position(v) for k, v in channels.items()):
            raise ValueError("Invalid saved digital potentiometer positions")
    return obj


def save_settings(path, obj):
    data = (json.dumps(obj, sort_keys=True, separators=(",", ":")) + "\n").encode()
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".digital-pot-", delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            out.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
        if hasattr(os, "O_DIRECTORY"):
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        tmp.unlink(missing_ok=True)


class DigitalPot:
    def __init__(self, scope, config_path, *, start=True, clock=time.monotonic):
        self.scope = scope
        self.clock = clock
        self.config_path = Path(config_path)
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.session = None
        self.supported = None
        self.uid = None
        self.restored = None
        self.restore_error = None
        self.thread = None
        self.wake = threading.Event()
        # The detector only touches this short lock. USB and disk operations
        # are serialized separately by self.lock, never on the detector path.
        self.data_lock = threading.Lock()
        self._reset_control()
        if start:
            self.thread = threading.Thread(target=self._worker, name="pot-control", daemon=True)
            self.thread.start()

    def _reset_control(self):
        with self.data_lock:
            self.phase_safe = None
            self.values = None
            self.targets = {}
            self.period_s = DEFAULT_PERIOD_S
            self.enabled = False
            self.failed = None
            self._clear_windows()

    def _generation(self):
        return (getattr(self.scope, "_rt_det_worker_generation", None),
                getattr(getattr(self.scope, "_rpi_averaging", None), "epoch", None))

    def _clear_windows(self):
        # Caller holds data_lock. A new gain or detector generation invalidates
        # both incomplete measurements and corrections still waiting for USB.
        self.generation = self._generation()
        self.pending = {}
        self.cycles = {}
        self.samples = {}
        self.last_seq = {}

    def _session(self):
        stream = getattr(self.scope, "stream", None)
        session = usb_session(stream)
        if session != self.session:
            self._reset_control()
            self.session = session
            self.uid = self.supported = self.restored = None
            self.restore_error = None
        if session is None:
            raise RuntimeError("STM32 disconnected")
        return stream, session

    def _check(self, stream, session):
        if self.stop.is_set() or self.scope.stream is not stream or usb_session(stream) != session:
            raise RuntimeError("USB session changed")

    @contextmanager
    def _bus(self, stream, session):
        if not stream._ep0_lock.acquire(timeout=.2):
            raise TimeoutError("STM32 control endpoint busy")
        try:
            self._check(stream, session)
            yield
            self._check(stream, session)
        finally:
            stream._ep0_lock.release()

    def _poll(self, stream, session):
        with self._bus(stream, session):
            return for_stream(stream).read(FEATURE, decode_pot, 0xC0, REQUEST, 0, 0, 12, timeout=200)

    def _bind(self):
        stream, session = self._session()
        if self.supported is False:
            raise FeatureUnavailable(FEATURE)
        with self._bus(stream, session):
            board = read_board_info(stream._ep0_ctrl_transfer, timeout=200)
            if board["protocol"] == "BHW1" and board["hardware_revision"] == "unknown":
                raise RuntimeError("STM32 hardware revision pending")
            if (board["protocol"] != "BHW1" or board["hardware_revision"] != "v1.1"
                    or board["mcp4261_detected"] is not True):
                self._reset_control()
                self.supported = False
                raise FeatureUnavailable(FEATURE)
            uid = canonical_com1_uid(stream.get_communication_recovery(force=True))
            if not uid or (self.uid is not None and self.uid != uid):
                raise RuntimeError("STM32 UID unavailable or changed")
            self.uid = uid
        try:
            self._poll(stream, session)
        except FeatureUnavailable:
            self.supported = False
            raise
        self.supported = True
        if self.phase_safe is None:
            try:
                with self._bus(stream, session):
                    for_stream(stream).read("pot_phase_guard", decode_pot, 0xC0, REQUEST, 1, 0, 12, timeout=200)
                self.phase_safe = True
            except FeatureUnavailable:
                self.phase_safe = False
        return stream, session

    def _transaction(self, stream, session, command):
        deadline = time.monotonic() + 1
        state, old_token, _ = self._poll(stream, session)
        while state == 1:
            if self.stop.wait(.001) or time.monotonic() >= deadline:
                raise TimeoutError("Previous POT1 request is busy")
            state, old_token, _ = self._poll(stream, session)
        token = old_token % 65535 + 1
        if time.monotonic() >= deadline:
            raise TimeoutError("MCP4261 request expired before submission")
        with self._bus(stream, session):
            # OUT can reject a concurrent pending request. It cannot revoke the
            # capability confirmed by a valid POT1 IN on this session.
            stream._ep0_ctrl_transfer(0x40, REQUEST, command, token, None, timeout=200)
        while time.monotonic() < deadline:
            state, seen_token, values = self._poll(stream, session)
            if seen_token == token:
                if state == 2:
                    return values
                if state in (3, 4):
                    raise OSError("MCP4261 SPI read/write failed" if state == 3 else "MCP4261 verification failed")
            if self.stop.wait(.001):
                break
        raise TimeoutError("MCP4261 readback timed out")

    def _set(self, stream, session, channel, value, before):
        if before[channel] == value:
            return before
        after = self._transaction(stream, session, (channel << 9) | value)
        if after[channel] != value or after[1 - channel] != before[1 - channel]:
            raise OSError("MCP4261 independent-channel readback mismatch")
        return after

    def _configure(self, board, values):
        with self.data_lock:
            self.values = values
            self.targets = dict(board.get("targets", {}))
            self.period_s = board.get("period_s", DEFAULT_PERIOD_S)
            self.enabled = bool(board.get("auto_requested") and self.phase_safe and len(self.targets) == 2)
            self.failed = None
            self._clear_windows()

    def observe(self, channel, level, sequence):
        """Consume once per detector result. The detector's P95 stays independent."""
        name = ANTENNAS[channel]
        session = usb_session(getattr(self.scope, "stream", None))
        with self.data_lock:
            if session is None or session != self.session or self.values is None:
                return
            if self.generation != self._generation():
                self._clear_windows()
            if sequence is not None and self.last_seq.get(name) == sequence:
                return
            self.last_seq[name] = sequence
            if level is None or not math.isfinite(level) or level <= 0:
                if not self.enabled:
                    self.samples.pop(name, None)
                return
            wiper = 1 - channel
            code = self.values[wiper]
            k = gain(code)
            if not math.isfinite(level / k):
                self.samples.pop(name, None)
                return
            if not self.enabled or self.failed:
                self.samples[name] = (level, k, 1)
                return
            now = self.clock()
            if name in self.pending:
                return
            cycle = self.cycles.get(name)
            if cycle is None:
                self.cycles[name] = MeanCycle(now)
                return
            result = cycle.observe(now, self.period_s, level)
            if result is None:
                return
            mean, count = result
            self.cycles[name] = MeanCycle(now)
            if count < 2 or not math.isfinite(mean / k):
                return
            self.samples[name] = (mean, k, count)
            target = self.targets[name]
            # A larger wiper code reduces gain. Both band edges are inclusive.
            step = int(mean * 100 > target * (100 + DEADBAND_PERCENT))
            step -= int(mean * 100 < target * (100 - DEADBAND_PERCENT))
            if step and valid_position(code + step):
                self.pending[name] = (session, wiper, code, code + step, now + self.period_s / 2)
                self.wake.set()

    def snapshot(self):
        """Pair n/K with the confirmed K at observation, even after the next step."""
        with self.data_lock:
            if self.session is None or self.session != usb_session(getattr(self.scope, "stream", None)):
                return {}
            result = {}
            for channel, name in enumerate(ANTENNAS):
                code = self.values[1-channel] if self.values is not None else None
                k = gain(code) if code is not None else None
                level, k, count = self.samples.get(name, (None, k, 0))
                result[name] = dict(target=self.targets.get(name), gain=k,
                                    input_level=level / k if level is not None else None,
                                    mean=level if count > 1 else None, sample_count=count,
                                    confirmed_code=code, period_s=self.period_s,
                                    auto_active=bool(self.enabled and not self.failed))
            return result

    def _step(self, name):
        with self.lock:
            with self.data_lock:
                request = self.pending.pop(name, None)
                if request is None or not self.enabled or self.failed:
                    return
                session, wiper, old, new, expires = request
                if (session != self.session or self.values[wiper] != old or
                        self.clock() >= expires or self.generation != self._generation()):
                    self.cycles.pop(name, None)
                    return
                before = self.values
            try:
                stream = self.scope.stream
                self._check(stream, session)
                after = self._set(stream, session, wiper, new, before)
                self._check(stream, session)
                with self.data_lock:
                    self.values = after
                    # Measure the next period from successful readback, not
                    # from the earlier decision or the previous display poll.
                    self.cycles[name] = MeanCycle(self.clock())
                    self.pending.pop(name, None)
            except Exception as exc:
                # A timed-out OUT may have taken effect. Require fresh readback
                # and explicit re-arm before any further automatic write.
                with self.data_lock:
                    self.failed = str(exc) or "POT1 failed"
                    self.values = None
                    self._clear_windows()

    def _state(self, values=None, saved=None, error=None):
        saved = saved or {}
        desired = saved.get("channels", {})
        return dict(available=values is not None, supported=self.supported,
                    channels=list(values) if values is not None else [None,None],
                    gains=[gain(v) for v in values] if values is not None else [None,None],
                    auto_requested=saved.get("auto_requested", False),
                    auto_active=bool(self.enabled and not self.failed and values is not None),
                    phase_safe=self.phase_safe, targets=saved.get("targets", {}),
                    period_s=saved.get("period_s", DEFAULT_PERIOD_S),
                    saved_channels=[desired.get("0"), desired.get("1")], restore_error=self.restore_error,
                    minimum=0, maximum=256, stm32_uid96=self.uid, error=error or self.failed)

    @contextmanager
    def _request(self):
        if not self.lock.acquire(timeout=1):
            raise TimeoutError("Another digital potentiometer request is still in progress")
        try:
            yield
        finally:
            self.lock.release()

    def status(self):
        saved = None
        try:
            with self._request():
                stream, session = self._bind()
                config_error = None
                try:
                    saved = load_settings(self.config_path)["boards"].get(self.uid)
                except (OSError, ValueError) as exc:
                    config_error = str(exc)
                values = self._transaction(stream, session, READ_WIPERS)
                with self.data_lock:
                    if self.values != values:
                        self._clear_windows()
                    self.values = values
                return self._state(values, saved, error=config_error)
        except Exception as exc:
            return self._state(saved=saved, error=str(exc))

    def command(self, params):
        params = dict(params)
        expected_uid = params.pop("stm32_uid96", None)
        if expected_uid is not None and (not isinstance(expected_uid, str) or not UID.fullmatch(expected_uid)):
            raise ValueError("Invalid expected STM32 UID")
        manual = (set(params) == {"channel","value"} and type(params["channel"]) is int
                  and params["channel"] in (0,1) and valid_position(params["value"]))
        target = (set(params) == {"antenna", "target"} and params["antenna"] in ANTENNAS
                  and valid_target(params["target"]))
        toggle = set(params) == {"auto_requested"} and type(params["auto_requested"]) is bool
        period = set(params) == {"period_s"} and valid_period(params["period_s"])
        if not (manual or target or toggle or period):
            raise ValueError("Expected a wiper position, antenna target, AGC switch or period")
        with self._request():
            stream, session = self._bind()
            if expected_uid is not None and expected_uid != self.uid:
                raise ValueError("Attached STM32 differs from the displayed board")
            settings = load_settings(self.config_path)
            board = settings["boards"].setdefault(self.uid, {"channels": {}, "auto_requested": False})
            previous = json.dumps(board, sort_keys=True)
            if (target or period) and self.failed and board["auto_requested"]:
                raise ValueError("Switch AGC off before reconfiguration after a fault")
            if manual and board["auto_requested"]:
                raise ValueError("Disable AGC before changing gain manually")
            if toggle and params["auto_requested"] and (not self.phase_safe or len(board.get("targets", {})) != 2):
                raise ValueError("AGC requires phase-safe STM32 and two targets")
            before = self._transaction(stream, session, READ_WIPERS)
            values = before
            if target:
                board.setdefault("targets", {})[params["antenna"]] = params["target"]
            elif period:
                board["period_s"] = params["period_s"]
            elif toggle:
                board["auto_requested"] = params["auto_requested"]
                # Save the starting/held pair only on a user command, never per frame.
                board["channels"] = {str(w):v for w,v in enumerate(values)}
            else:
                channel = params["channel"]
                values = self._set(stream, session, channel, params["value"], before)
                board["channels"][str(channel)] = values[channel]
            self._check(stream, session)
            if previous != json.dumps(board, sort_keys=True):
                try:
                    save_settings(self.config_path, settings)
                except OSError:
                    if load_settings(self.config_path) != settings and manual and values != before:
                        self._set(stream, session, channel, before[channel], values)
                    raise
            self.restored = session
            self.restore_error = None
            self._configure(board, values)
            return {"ok": True, "digital_pot": self._state(values, board)}

    def restore(self):
        with self.lock:
            stream, session = self._session()
            if self.restored == session or self.supported is False:
                return
            stream, session = self._bind()
            board = load_settings(self.config_path)["boards"].get(self.uid, {})
            values = self._transaction(stream, session, READ_WIPERS)
            self.restored = session
            try:
                # Active AGC keeps the physical position on a service restart.
                # Its saved manual starting codes can be many steps away.
                if not (board.get("auto_requested") and self.phase_safe):
                    for key, value in board.get("channels", {}).items():
                        values = self._set(stream, session, int(key), value, values)
            except Exception as exc:
                self.restore_error = str(exc)
                raise
            self._configure(board, values)

    def _worker(self):
        while not self.stop.is_set():
            try:
                self.restore()
                for name in ANTENNAS:
                    self._step(name)
            except (OSError, RuntimeError, ValueError):
                pass
            self.wake.wait(1)
            self.wake.clear()

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.thread is not None:
            self.thread.join(timeout=1.5)
