"""Route the mono strip using the board attached to the detector's USB owner."""
import threading
import time

from .board_info import read_board_info
from .capabilities import FeatureUnavailable, for_stream
from .relay_control import usb_session


def decode_level(payload):
    raw = bytes(payload)
    if len(raw) != 5 or raw[:4] != b'MON1' or raw[4] > 1:
        raise ValueError('Invalid STM32 mono strip status')
    return bool(raw[4])


class MonoLed:
    def __init__(self, scope, *, start=True, clock=time.monotonic):
        self.scope = scope
        self.clock = clock
        self._wake = threading.Event()
        self._closed = False
        self._session = None
        self._route = None
        self._requested = (None, False)
        self._level = None
        self._refresh_at = 0.0
        self._retry_at = 0.0
        self._state = {}
        self._thread = None
        if start:
            self._thread = threading.Thread(target=self._run, name='mono-strip', daemon=True)
            self._thread.start()

    def request(self, on):
        # Called by both the PWM callback and the portal. Never do USB I/O here.
        value = (usb_session(getattr(self.scope, 'stream', None)), bool(on))
        if value != self._requested:
            self._requested = value
            self._wake.set()

    def snapshot(self):
        state = self._state
        session = state.get('session')
        if session is None or session != usb_session(getattr(self.scope, 'stream', None)):
            return dict(available=False, backend='', gpio=None, gpiochip=None, pin=None, level=0)
        return {k: v for k, v in state.items() if k != 'session'}

    def _publish(self, *, error=None):
        legacy = self._route == 'legacy'
        stm = self._route == 'v1.1'
        gpio = getattr(self.scope, '_det_gpio_pin_b', None) if legacy else None
        backend = getattr(self.scope, '_det_gpio_backend', '') if legacy else ('stm32' if stm else '')
        self._state = dict(session=self._session, available=bool(backend and self._level is not None),
                           backend=backend or '', pin=f'GPIO{gpio}' if legacy else ('PD12' if stm else None),
                           gpio=gpio, gpiochip=getattr(self.scope, '_det_gpio_chip_index', None) if legacy else None,
                           level=int(bool(self._level)), error=error)

    def _release_legacy(self):
        if self._route == 'legacy' and getattr(self.scope, '_det_gpio_backend', None):
            self.scope._release_legacy_mono_gpio()
            self.scope._det_gpio_backend = None
            self.scope._det_gpio_chip = None
            self.scope._det_gpio_chip_index = None

    def _read(self, features):
        return features.read('mono_strip', decode_level, 0xC0, 0x54, 0, 0, 5, timeout=100)

    def _desired(self, session):
        request_session, requested = self._requested
        return bool(request_session == session and requested and not self._closed
                    and not getattr(self.scope, '_recovery_outputs_inhibited', False))

    def service(self):
        stream = getattr(self.scope, 'stream', None)
        session = usb_session(stream)
        if session != self._session:
            self._release_legacy()
            self._session, self._route, self._level = session, None, None
            self._retry_at = self._refresh_at = 0.0
            self._state = {}
        now = self.clock()
        if session is None or now < self._retry_at or self._route == 'unknown':
            return
        if self._route is None:
            self._route = read_board_info(stream._ep0_ctrl_transfer, timeout=100)['hardware_revision']
            if self._route == 'unknown':
                self._publish(error='Hardware revision unavailable')
                return
        if session != usb_session(getattr(self.scope, 'stream', None)):
            return
        on = self._desired(session)
        if self._route == 'legacy':
            if not getattr(self.scope, '_det_gpio_backend', None):
                self.scope._claim_legacy_mono_gpio()
                if not self.scope._det_gpio_backend:
                    raise OSError('Legacy GPIO unavailable')
            if self._level != on:
                self.scope._write_legacy_mono_gpio(on)
                self._level = on
                self._publish()
            return
        if self._level == on and (not on or now < self._refresh_at):
            return
        features = for_stream(stream)
        # Only the firmware that returns a valid MON1 record may receive writes.
        if features.supported('mono_strip') is not True:
            self._read(features)
        if session != usb_session(getattr(self.scope, 'stream', None)):
            return
        on = self._desired(session)  # A stop can arrive while waiting for the initial capability read.
        features.transfer('mono_strip', 0x40, 0x54, int(on), 0, None, timeout=100)
        if self._read(features) != on:
            raise OSError('STM32 mono strip level differs from command')
        self._level = on
        self._refresh_at = self.clock() + 0.75
        self._publish()

    def poll(self):
        try:
            self.service()
        except FeatureUnavailable:
            self._level = None
            self._retry_at = float('inf')  # cleared when the stream reconnects
            self._publish(error='STM32 firmware lacks mono strip control')
        except Exception as exc:
            # Keep the requested state. Failed writes and readbacks must retry.
            self._level = None
            self._retry_at = self.clock() + 0.2
            self._publish(error=str(exc))

    def _run(self):
        while not self._closed:
            self._wake.clear()
            self.poll()
            self._wake.wait(0.1)
        self._shutdown()

    def _shutdown(self):
        # An interrupted transfer may already have turned the strip on.
        if (self._route == 'v1.1' and self._retry_at != float('inf')
                and self._session == usb_session(getattr(self.scope, 'stream', None))):
            self._level = None
            self._retry_at = 0.0
            self.poll()
        self._release_legacy()
        self._state = {}

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._wake.set()
        if self._thread is None:
            self._shutdown()
        else:
            self._thread.join(timeout=1.0)
