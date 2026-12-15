"""MCP4261 controls on the live Core owner's USB session."""
from contextlib import contextmanager
import json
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
    def __init__(self, scope, config_path, *, start=True):
        self.scope = scope
        self.config_path = Path(config_path)
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.session = None
        self.supported = None
        self.uid = None
        self.restored = None
        self.restore_error = None
        self.thread = None
        if start:
            self.thread = threading.Thread(target=self._restore_worker, name="pot-restore", daemon=True)
            self.thread.start()

    def _session(self):
        stream = getattr(self.scope, "stream", None)
        session = usb_session(stream)
        if session != self.session:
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
            if board["protocol"] != "BHW1" or board["mcp4261_detected"] is not True:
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
        return stream, session

    def _transaction(self, stream, session, command):
        deadline = time.monotonic() + 1
        state, old_token, _ = self._poll(stream, session)
        while state == 1:
            if self.stop.wait(.015) or time.monotonic() >= deadline:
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
            if self.stop.wait(.015):
                break
        raise TimeoutError("MCP4261 readback timed out")

    def _set(self, stream, session, channel, value, before):
        if before[channel] == value:
            return before
        after = self._transaction(stream, session, (channel << 9) | value)
        if after[channel] != value or after[1 - channel] != before[1 - channel]:
            raise OSError("MCP4261 independent-channel readback mismatch")
        return after

    def _state(self, values=None, saved=None, error=None):
        desired = (saved or {}).get("channels", {})
        return dict(available=values is not None, supported=self.supported, channels=list(values) if values is not None else [None,None],
                    auto_requested=(saved or {}).get("auto_requested", False), auto_active=False,
                    saved_channels=[desired.get("0"), desired.get("1")], restore_error=self.restore_error,
                    minimum=0, maximum=256, stm32_uid96=self.uid, error=error)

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
                return self._state(values, saved, error=config_error)
        except Exception as exc:
            return self._state(saved=saved, error=str(exc))

    def command(self, params):
        params = dict(params)
        expected_uid = params.pop("stm32_uid96", None)
        if expected_uid is not None and (not isinstance(expected_uid, str) or not UID.fullmatch(expected_uid)):
            raise ValueError("Invalid expected STM32 UID")
        if set(params) == {"auto_requested"} and type(params["auto_requested"]) is bool:
            channel = None
        elif set(params) == {"channel","value"} and type(params["channel"]) is int and params["channel"] in (0,1) and valid_position(params["value"]):
            channel = params["channel"]
        else:
            raise ValueError("Expected one channel (0 or 1) and integer code 0..256, or auto_requested true/false")
        with self._request():
            stream, session = self._bind()
            if expected_uid is not None and expected_uid != self.uid:
                raise ValueError("Attached STM32 differs from the displayed board")
            settings = load_settings(self.config_path)
            board = settings["boards"].setdefault(self.uid, {"channels": {}, "auto_requested": False})
            if not board["channels"]:
                self.restored = session
            previous = json.dumps(board, sort_keys=True)
            before = self._transaction(stream, session, READ_WIPERS)
            values = before
            if channel is None:
                board["auto_requested"] = params["auto_requested"]
            else:
                values = self._set(stream, session, channel, params["value"], before)
                board["channels"][str(channel)] = values[channel]
            self._check(stream, session)
            if previous != json.dumps(board, sort_keys=True):
                try:
                    save_settings(self.config_path, settings)
                except OSError:
                    # Preserve the last committed preferences when a file write fails.
                    # A directory sync error may follow a successful atomic replacement.
                    if load_settings(self.config_path) != settings:
                        if channel is not None and values != before:
                            self._set(stream, session, channel, before[channel], values)
                    raise
            return {"ok": True, "digital_pot": self._state(values, board)}

    def restore(self):
        with self.lock:
            stream, session = self._session()
            if self.restored == session:
                return
            settings = load_settings(self.config_path)["boards"]
            if not settings or not any(board["channels"] for board in settings.values()):
                self.restored = session
                return
            stream, session = self._bind()
            saved = settings.get(self.uid, {}).get("channels", {})
            if saved:
                values = self._transaction(stream, session, READ_WIPERS)
                # Never repeat a hardware change on a timer after any ambiguous
                # write. Reconnect or an operator command starts a new attempt.
                self.restored = session
                try:
                    for key, value in saved.items():
                        values = self._set(stream, session, int(key), value, values)
                except Exception as exc:
                    self.restore_error = str(exc)
                    raise
            self.restored = session

    def _restore_worker(self):
        while not self.stop.wait(1):
            try:
                self.restore()
            except (OSError, RuntimeError, ValueError):
                continue

    def close(self):
        self.stop.set()
        if self.thread is not None:
            self.thread.join(timeout=1.5)
