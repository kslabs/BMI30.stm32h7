"""Optional post-product rejection and bounded pairing of physical ADC results.

No hardware, configuration files or environment are accessed by this module.
The original detector thresholds remain the reference for the extra gate.
"""
from __future__ import annotations

import math
from collections import deque
from copy import deepcopy
import numpy as np


COMMON_MODE_DEFAULTS = {
    'common_mode_enabled': False,
    'common_mode_require_pair': True,
    'common_mode_same_lag': True,
    'common_mode_strength': 100.0,
    'common_mode_balance': 1.0,
    'common_mode_radius': 0,
    'common_mode_min_snr': 1.5,
    'common_mode_residual_threshold': 100.0,
}
_LIMITS = {
    'common_mode_strength': (0.0, 100.0),
    'common_mode_balance': (0.1, 10.0),
    'common_mode_radius': (0, 6),
    'common_mode_min_snr': (0.0, 10.0),
    'common_mode_residual_threshold': (5.0, 100.0),
}


def common_mode_settings(source=None):
    source = source if isinstance(source, dict) else {}
    result = dict(COMMON_MODE_DEFAULTS)
    for key in ('common_mode_enabled', 'common_mode_require_pair', 'common_mode_same_lag'):
        value = source.get(key, result[key])
        result[key] = (value.strip().lower() in ('1', 'true', 'yes', 'on')
                       if isinstance(value, str) else bool(value))
    for key, (lo, hi) in _LIMITS.items():
        try:
            value = float(source.get(key, result[key]))
            if not math.isfinite(value):
                raise ValueError('nonfinite')
        except (ValueError, TypeError, OverflowError):
            value = result[key]
        value = max(lo, min(hi, value))
        result[key] = int(value) if key == 'common_mode_radius' else round(value, 3)
    return result


def common_mode_decision(product, neighbor, peak_index, trigger, neighbor_noise,
                         channel, settings, synchronized=False, valid_reference=None):
    """Return the extra candidate gate; no peak-normalized graph values allowed.

    Radius is a bounded maximum envelope, never a circular shift. A secondary
    neighbor peak contributes at its own phase even if its global peak is elsewhere.
    Only the original candidate is tested; raw noise adaptation cannot collapse
    when subtraction zeros most of the background.
    """
    cfg = common_mode_settings(settings)
    diag = {'enabled': cfg['common_mode_enabled'], 'applied': False, 'blocked': False,
            'synchronized': bool(synchronized), 'reason': 'disabled'}
    if not cfg['common_mode_enabled'] or cfg['common_mode_strength'] == 0:
        if cfg['common_mode_enabled']:
            diag['reason'] = 'zero_strength'
        return True, diag
    if not synchronized:
        diag['reason'] = 'unpaired'
        diag['blocked'] = cfg['common_mode_require_pair']
        return not diag['blocked'], diag
    try:
        p = np.asarray(product, dtype=np.float64)
        q = np.asarray(neighbor, dtype=np.float64)
        idx = int(peak_index)
        if p.ndim != 1 or q.shape != p.shape or not 0 <= idx < p.size:
            raise ValueError('shape')
        if not (np.all(np.isfinite(p)) and np.all(np.isfinite(q))) or np.any(p < 0) or np.any(q < 0):
            raise ValueError('invalid product')
        noise = float(neighbor_noise)
        threshold = float(trigger)
        if not math.isfinite(noise) or noise < 0 or not math.isfinite(threshold):
            raise ValueError('invalid threshold')
        radius = cfg['common_mode_radius']
        lo, hi = max(0, idx-radius), min(q.size, idx+radius+1)
        if valid_reference is not None:
            valid = np.asarray(valid_reference, dtype=bool)
            if valid.shape != q.shape or not valid[idx]:
                raise ValueError('unsupported reference sample')
            available = np.flatnonzero(valid[lo:hi]) + lo
        else:
            available = np.arange(lo, hi)
        neighbor_idx = int(available[np.argmax(q[available])])
        reference = float(q[neighbor_idx])
        coefficient = cfg['common_mode_strength']/100.0
        coefficient *= cfg['common_mode_balance'] if int(channel) == 0 else 1.0/cfg['common_mode_balance']
        required = max(1.0, threshold * cfg['common_mode_residual_threshold']/100.0)
        diag.update(original=float(p[idx]), neighbor=reference, neighbor_index=neighbor_idx,
                    neighbor_noise=noise, coefficient=coefficient, required=required)
        # Zero reference never provides evidence for a common-mode event.
        if reference <= 0 or reference < cfg['common_mode_min_snr'] * max(noise, 1.0):
            diag['reason'] = 'weak_neighbor'
            diag['residual'] = float(p[idx])
            return True, diag
        residual = max(0.0, float(p[idx]) - coefficient*reference)
        passed = bool(residual >= required)
        diag.update(applied=True, blocked=not passed, residual=residual,
                    reason='residual_pass' if passed else 'common_mode')
        return passed, diag
    except (ValueError, TypeError, IndexError, OverflowError):
        diag['reason'] = 'invalid_reference'
        diag['blocked'] = cfg['common_mode_require_pair']
        return not diag['blocked'], diag


def common_mode_combined_decision(product, neighbor, peak_index, trigger, neighbor_noise,
                                  channel, settings, synchronized=False,
                                  aligned_product=None, aligned_noise=0., aligned_valid=None,
                                  pair_reason=None):
    """An additional same-lag check may reject; it never cancels an existing veto."""
    cfg = common_mode_settings(settings)
    allowed, independent = common_mode_decision(
        product, neighbor, peak_index, trigger, neighbor_noise, channel, cfg, synchronized)
    diag = dict(independent)
    if pair_reason and not synchronized:
        diag['pair_reason'] = str(pair_reason)
    if not cfg['common_mode_enabled'] or not cfg['common_mode_strength'] or not synchronized:
        return allowed, diag
    if cfg['common_mode_same_lag']:
        aligned_allowed, aligned = common_mode_decision(
            product, aligned_product, peak_index, trigger, aligned_noise, channel, cfg,
            synchronized, valid_reference=aligned_valid)
        if allowed and not aligned_allowed:
            diag = dict(aligned)
            diag['reason'] = 'same_lag_' + aligned['reason']
        diag.update(independent=independent, same_lag=aligned,
                    independent_allowed=bool(allowed), same_lag_allowed=bool(aligned_allowed))
        allowed = bool(allowed and aligned_allowed)
        diag['blocked'] = not allowed
    return allowed, diag


def review_window(frame, frames):
    """Freeze one time-aligned window; missing peers remain explicitly missing."""
    window = dict(frame)
    window['confirmation_frames'] = tuple(frames)
    for ch in (0, 1):
        window[f'confirmation_products{ch}'] = tuple(f.get(f'product{ch}') for f in frames)
    return window


class DetectionReviewHistory:
    """Bounded passive context for rejected candidates; never changes detection."""
    def __init__(self):
        self.recent = (deque(maxlen=6), deque(maxlen=6))
        self.events = {}
        self.latest = None
        self.seq = 0

    def clear(self):
        for channel in self.recent:
            channel.clear()

    def note(self, channel, frame, required, contiguous, rejected):
        ch = int(channel)
        recent = self.recent[ch]
        if not contiguous:
            recent.clear()
        recent.append(frame)
        if not rejected:
            return
        self.seq += 1
        frames = tuple(recent)[-max(1, min(6, int(required))):]
        saved = review_window(frame, frames)
        decision = deepcopy(frame['decision'])
        decision.update(seq=self.seq, review_seq=self.seq, review_channel=ch,
                        event_kind='rejected', fired=False, rejected=True,
                        context_frames=len(frames), context_required=int(required))
        saved.update(review_seq=self.seq, fire_channel=ch, fire_timestamp=decision['timestamp'],
                     snapshot=decision)
        events = dict(self.events)
        events[self.seq] = saved
        for old in sorted(events)[:-32]:
            events.pop(old, None)
        self.events = events
        self.latest = (self.seq, decision, saved)


class CommonModePairer:
    """Wait at most one source frame / 150 ms for the other physical ADC.

    Off mode never uses this class. Missing peers release a marked result so the
    configured gate can reset confirmations. At most one result per ADC is retained; a new result
    for that ADC flushes its older pending result first, preserving source order.
    Generation changes must clear the pairer without releasing old results.
    """
    def __init__(self, max_wait_s=0.15):
        self.max_wait_s = max_wait_s
        self.pending = {}

    def clear(self):
        self.pending.clear()

    def flush(self, now, force=False):
        ready = []
        for ch, (result, key, started) in list(self.pending.items()):
            if force or now-started >= self.max_wait_s:
                ready.append((result, {'synchronized': False, 'reason': 'pair_timeout'}))
                del self.pending[ch]
        return ready

    @staticmethod
    def phase_key(meta, ch):
        try:
            stamps = meta['common_mode_phase_stamps']
            pair = tuple(tuple(stamps[ch*2+p]) for p in (0, 1))
            # stamp = stream token, seq, device timestamp, reserved2, length
            if any(len(s) != 5 or s[0] != meta['stream_token'] or s[4] < 2 for s in pair):
                return None
            delta = (pair[0][1]-pair[1][1]) & 0xffffffff
            if delta not in (1, 0xffffffff):
                return None
            if meta.get(f'source_seq{ch}') not in (pair[0][1], pair[1][1]):
                return None
            return pair
        except (KeyError, TypeError, IndexError):
            return None

    def feed(self, result, meta, now):
        ready = self.flush(now)
        ch = int(result[0])
        if ch in self.pending:
            old, _, _ = self.pending.pop(ch)
            ready.append((old, {'synchronized': False, 'reason': 'missing_peer'}))
        key = self.phase_key(meta, ch)
        if key is None or any(result[i] is None for i in (6,14,15)):
            ready.append((result, {'synchronized': False, 'reason': 'missing_phase_metadata'}))
            return ready
        self.pending[ch] = (result, key, now)
        other = self.pending.get(1-ch)
        if other is None or other[1] != key:
            return ready
        first = self.pending.pop(0)[0]
        second = self.pending.pop(1)[0]
        block = (first[14], first[15], second[14], second[15])
        products = (first[6], second[6])
        for original in (first, second):
            combined = list(original)
            combined[16], combined[17] = block, products
            ready.append((tuple(combined), {'synchronized': True, 'phase_stamps': key,
                                           'shifts': (int(first[3]), int(second[3]))}))
        return ready


# Pulse base-width gate (canonical source: HostTools/rpi_detection/bmi30_base_width.py).
"""Measure the base of the displayed detector-product lobe, in sample intervals.

Use the product and a finite positive noise level in the same amplitude units.
Walk outwards to the first zero or local minimum strictly below that noise.
A higher/equal minimum is skipped; a flat minimum uses its inner edge. A
positive array edge is not a measured base. Shift padding is excluded. No
amplitude fraction, smoothing, or circular wrap is introduced.
"""
from math import isfinite


def base_width_limit(value=24):
    try:
        return max(10, min(100, int(value)))
    except (ValueError, TypeError, OverflowError):
        return 24


def base_width_range(minimum, maximum):
    """Validate a pair before updating either bound or other detector settings."""
    bounds = []
    for value, low, label in ((minimum, 0, 'minimum'), (maximum, 10, 'maximum')):
        if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).strip().isdecimal():
            raise ValueError(f'Pulse base width {label} must be an integer from {low} to 100')
        number = int(value)
        if not low <= number <= 100:
            raise ValueError(f'Pulse base width {label} must be an integer from {low} to 100')
        bounds.append(number)
    if bounds[0] > bounds[1]:
        raise ValueError('Pulse base width minimum must not exceed maximum')
    return tuple(bounds)


def base_width_enabled(value=False):
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def measure_base_width(product, peak_index, shift=0, noise_level=None, noise_source=None):
    result = dict(valid=False, left=None, right=None, width=None,
                  left_kind=None, right_kind=None, reason="invalid_noise",
                  noise_level=None, noise_source=noise_source)
    try:
        noise = float(noise_level)
        if isfinite(noise):
            result["noise_level"] = noise
        if not isfinite(noise) or noise <= 0:
            return result
    except (TypeError, ValueError, OverflowError):
        return result
    result["reason"] = "invalid_signal"
    try:
        n, peak, shift = len(product), int(peak_index), int(shift)
        start, stop = max(0, -shift), min(n, n-shift)
        if not start <= peak < stop:
            return result
        top = float(product[peak])
        if not isfinite(top) or top <= 0:
            return result

        def boundary(direction):
            previous, bottom, descended, ever_descended = top, peak, False, False
            for i in range(peak + direction, stop if direction > 0 else start - 1, direction):
                value = float(product[i])
                if not isfinite(value):
                    return None, "invalid_signal"
                if value <= 0:
                    return i, "zero"
                if value < previous:
                    bottom, descended, ever_descended = i, True, True
                elif value > previous:
                    if descended:
                        if float(product[bottom]) < noise:
                            return bottom, "minimum"
                        # This valley is above/equal to noise. A following
                        # ascent is not a new minimum; await a fresh descent.
                        descended = False
                    elif not ever_descended:
                        return None, "not_peak"
                previous = value
            return None, "open_edge"

        left, left_kind = boundary(-1)
        right, right_kind = boundary(1)
        result.update(left=left, right=right, left_kind=left_kind, right_kind=right_kind)
        if left is None or right is None:
            result["reason"] = left_kind if left is None else right_kind
            return result
        result.update(valid=True, width=right-left, reason="measured")
    except (ValueError, TypeError, IndexError, OverflowError):
        pass
    return result


def base_width_decision(product, peak_index, maximum=24, enabled=False, shift=0,
                        noise_level=None, noise_source=None, *, minimum=0):
    result = measure_base_width(product, peak_index, shift, noise_level=noise_level,
                                noise_source=noise_source)
    enabled, maximum = base_width_enabled(enabled), base_width_limit(maximum)
    result.update(enabled=enabled, minimum=minimum, maximum=maximum, limit=maximum,
                  ok=not enabled or (result["valid"] and minimum <= result["width"] <= maximum))
    if enabled and result["valid"] and not result["ok"]:
        result["reason"] = "too_narrow" if result["width"] < minimum else "too_wide"
    return result


"""Shared persistent detector settings. Embedded in both standalone runtime programs."""
import copy
import hashlib
import json
import math
import os
import tempfile
from contextlib import contextmanager

_TAG_PROFILE_NAMES = ("harmonic", "barkhausen")
_TAG_PROFILE_KEY = "tag_detection_profiles"


class TagProfileConflict(ValueError):
    pass


class TagProfileUnavailable(RuntimeError):
    pass


@contextmanager
def _tag_config_lock(path):
    # The directory inode survives atomic replacement and is shared by both services.
    import fcntl
    fd = os.open(os.path.dirname(os.path.realpath(path)), os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _tag_read_json(path):
    try:
        with open(path, encoding="utf-8") as stream:
            data = json.load(stream)
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("Invalid detector configuration file")
    return data


def _tag_write_json(path, data):
    import stat
    path = os.path.realpath(path)
    try:
        previous = os.stat(path)
    except FileNotFoundError:
        previous = None
    fd, temporary = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".bmi30-profile-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            if previous and hasattr(os, "fchown"):
                if os.geteuid() == 0:
                    os.fchown(stream.fileno(), previous.st_uid, previous.st_gid)
                elif os.fstat(stream.fileno()).st_gid != previous.st_gid:
                    os.fchown(stream.fileno(), -1, previous.st_gid)
            os.chmod(temporary, stat.S_IMODE(previous.st_mode) if previous else 0o640)
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _tag_profile_view(data):
    store = data[_TAG_PROFILE_KEY]
    active = store["active"]
    if active not in _TAG_PROFILE_NAMES or not all(isinstance(store.get(name), dict) for name in _TAG_PROFILE_NAMES):
        raise ValueError("Invalid detector profile configuration")
    current = dict(store[active])
    # Accept per-key detector writes made by compatible components.
    mirror = data.get("tag_detection", {})
    current.update({key: mirror[key] for key in current if key in mirror})
    version = json.dumps([active, store["generation"], current], sort_keys=True, allow_nan=False)
    return active, hashlib.sha256(version.encode()).hexdigest(), current


def _tag_profile_commit(path, source, revision, target, draft, scope=None):
    with _tag_config_lock(path):
        data = _tag_read_json(path)
        active, token, current = _tag_profile_view(data)
        if (source, revision) != (active, token):
            raise TagProfileConflict("Settings have changed. Review the current profile and try again.")
        if target not in _TAG_PROFILE_NAMES or not isinstance(draft, dict) or draft.keys() != current.keys():
            raise ValueError("Invalid detector profile")
        for key, value in draft.items():
            expected = type(current[key])
            if expected is float and type(value) in (int, float) and math.isfinite(value):
                continue
            if type(value) is not expected or expected not in (bool, int, str):
                raise ValueError("Invalid detector profile value")
        store = data[_TAG_PROFILE_KEY]
        store[active] = dict(draft)
        selected = store[target]
        store["active"] = target
        store["generation"] += 1
        mirror = data.setdefault("tag_detection", {})
        mirror.update(selected)
        for key, value in selected.items():
            data[_TAG_ENGINE_KEYS.get(key, key)] = value
        data["det_ratio"] = selected["threshold0"]
        import time
        data["tag_detection_updated_at"] = int(time.time())
        if scope is None:
            _tag_write_json(path, data)
            return
        previous = scope._detector_settings_snapshot()
        try:
            scope._set_detector_channel_settings(selected, persist=False)
            if active != target:
                scope._rt_detector_worker_reset_for_stream("tag_profile_changed")
            _tag_write_json(path, data)
        except Exception:
            scope._set_detector_channel_settings(previous, persist=False)
            scope._rt_detector_worker_reset_for_stream("tag_profile_restored")
            raise


# Names used by the engine's persistent snapshot. The rest match the form.
_TAG_ENGINE_KEYS = {
    "ratio_noise_max_u16": "det_ratio_noise_max_u16",
    "auto_floor_u16": "det_auto_floor_u16", "auto_slope": "det_auto_slope",
    "noise_window_s": "det_noise_window_s",
}
for _ch in (0, 1):
    for _name, _engine in (("enabled", "det_channel_enabled"), ("confirm", "det_confirm_count"),
                           ("threshold", "det_ratio"), ("threshold_high", "det_ratio_high"),
                           ("auto", "det_threshold_auto"), ("noise_up", "det_noise_up"),
                           ("noise_down", "det_noise_down"), ("noise_unit", "det_noise_unit"),
                           ("burst_gate", "det_burst_gate"), ("burst_blank_s", "det_burst_blank_s"),
                           ("burst_max_ratio", "det_burst_max_ratio")):
        _TAG_ENGINE_KEYS[_name + str(_ch)] = _engine + str(_ch)

_TAG_COMMAND_ALIASES = {'enabled0': ('enabled0', 'upper_enabled', 'det_channel_enabled0'), 'enabled1': ('enabled1', 'lower_enabled', 'det_channel_enabled1'), 'confirm0': ('confirm0', 'count0', 'upper_confirm', 'det_confirm_count0'), 'confirm1': ('confirm1', 'count1', 'lower_confirm', 'det_confirm_count1'), 'confirm_phase_gate': ('confirm_phase_gate', 'confirmation_phase_gate', 'det_confirm_phase_gate'), 'confirm_sample_diversity': ('confirm_sample_diversity',), 'confirm_change_mode': ('confirm_change_mode',), 'confirm_growth_enabled': ('confirm_growth_enabled',), 'confirm_growth_ratio': ('confirm_growth_ratio',), 'impulse_guard_enabled': ('impulse_guard_enabled',), 'threshold0': ('threshold0', 'ratio0', 'upper_threshold', 'det_ratio0', 'det_threshold0'), 'threshold1': ('threshold1', 'ratio1', 'lower_threshold', 'det_ratio1', 'det_threshold1'), 'threshold_high0': ('threshold_high0', 'ratio_high0', 'upper_threshold_high', 'det_ratio_high0'), 'threshold_high1': ('threshold_high1', 'ratio_high1', 'lower_threshold_high', 'det_ratio_high1'), 'ratio_noise_max_u16': ('ratio_noise_max_u16', 'threshold_noise_max_u16', 'det_ratio_noise_max_u16'), 'auto_floor_u16': ('auto_floor_u16', 'threshold_auto_floor_u16', 'det_auto_floor_u16'), 'auto_slope': ('auto_slope', 'threshold_auto_slope', 'det_auto_slope'), 'auto0': ('auto0', 'threshold_auto0', 'upper_auto', 'det_threshold_auto0'), 'auto1': ('auto1', 'threshold_auto1', 'lower_auto', 'det_threshold_auto1'), 'noise_up0': ('noise_up0', 'upper_noise_up', 'det_noise_up0', 'det_step_idle_up0'), 'noise_up1': ('noise_up1', 'lower_noise_up', 'det_noise_up1', 'det_step_idle_up1'), 'noise_down0': ('noise_down0', 'upper_noise_down', 'det_noise_down0', 'det_step_idle_down0'), 'noise_down1': ('noise_down1', 'lower_noise_down', 'det_noise_down1', 'det_step_idle_down1'), 'noise_unit0': ('noise_unit0', 'upper_noise_unit', 'det_noise_unit0', 'det_step_idle_unit0'), 'noise_unit1': ('noise_unit1', 'lower_noise_unit', 'det_noise_unit1', 'det_step_idle_unit1'), 'burst_gate0': ('burst_gate0', 'upper_burst_gate', 'det_burst_gate0'), 'burst_gate1': ('burst_gate1', 'lower_burst_gate', 'det_burst_gate1'), 'burst_blank_s0': ('burst_blank_s0', 'upper_burst_blank_s', 'det_burst_blank_s0'), 'burst_blank_s1': ('burst_blank_s1', 'lower_burst_blank_s', 'det_burst_blank_s1'), 'burst_max_ratio0': ('burst_max_ratio0', 'upper_burst_max_ratio', 'det_burst_max_ratio0'), 'burst_max_ratio1': ('burst_max_ratio1', 'lower_burst_max_ratio', 'det_burst_max_ratio1'), 'smooth_mode': ('smooth_mode', 'input_smooth_mode', 'smoothing'), 'tag_filter_slot1': ('tag_filter_slot1',), 'tag_filter_slot2': ('tag_filter_slot2',), 'tag_filter_slot3': ('tag_filter_slot3',), 'filter_casino': ('filter_casino', 'det_filter_casino'), 'filter_barkhausen': ('filter_barkhausen', 'det_filter_barkhausen'), 'filter_microwire': ('filter_microwire', 'det_filter_microwire'), 'filter_paper': ('filter_paper', 'det_filter_paper'), 'noise_divisions': ('noise_divisions', 'det_noise_divisions'), 'noise_area_percent': ('noise_area_percent',), 'noise_guard_radius': ('noise_guard_radius', 'det_noise_guard_radius'), 'noise_skip_parts': ('noise_skip_parts', 'det_noise_skip_parts'), 'peak_index_min': ('peak_index_min', 'det_peak_index_min'), 'base_width_min': ('base_width_min',), 'base_width_max': ('base_width_max',), 'base_width_enabled': ('base_width_enabled',), 'peak_index_max': ('peak_index_max', 'det_peak_index_max'), 'barkhausen_radius': ('barkhausen_radius', 'det_barkhausen_radius'), 'barkhausen_frac': ('barkhausen_frac', 'det_barkhausen_frac'), 'barkhausen_min_width': ('barkhausen_min_width', 'det_barkhausen_min_width'), 'barkhausen_max_span': ('barkhausen_max_span', 'det_barkhausen_max_span'), 'barkhausen_min_product_level': ('barkhausen_min_product_level', 'det_barkhausen_min_product_level'), 'barkhausen_max_product_level': ('barkhausen_max_product_level', 'det_barkhausen_max_product_level'), 'barkhausen_max_total_fraction': ('barkhausen_max_total_fraction', 'det_barkhausen_max_total_fraction'), 'barkhausen_all_quarter_frac': ('barkhausen_all_quarter_frac', 'det_barkhausen_all_quarter_frac'), 'phase_max_shift': ('phase_max_shift', 'det_phase_max_shift'), 'phase_shift_penalty': ('phase_shift_penalty', 'det_phase_shift_penalty'), 'mark_window_start_frac': ('mark_window_start_frac', 'det_mark_window_start_frac'), 'mark_window_end_frac': ('mark_window_end_frac', 'det_mark_window_end_frac'), 'mark_gap': ('mark_gap', 'det_mark_gap'), 'mark_gap_tol': ('mark_gap_tol', 'det_mark_gap_tol'), 'mark_second_frac': ('mark_second_frac', 'det_mark_second_frac'), 'mark_valley_frac': ('mark_valley_frac', 'det_mark_valley_frac'), 'mark_multi_max_humps': ('mark_multi_max_humps', 'det_mark_multi_max_humps'), 'locality_max_outside_peaks': ('locality_max_outside_peaks', 'det_locality_max_outside_peaks'), 'locality_outside_peak_frac': ('locality_outside_peak_frac', 'det_locality_outside_peak_frac')}

"""Keep compatible writes from the scope, smoothing and partial Core commands."""


def _tag_engine_save(path, settings, requested=None):
    requested = set(settings if requested is None else requested)
    with _tag_config_lock(path):
        data = _tag_read_json(path)
        store = data.get(_TAG_PROFILE_KEY)
        mirror = data.get("tag_detection")
        updates = dict(settings)
        if isinstance(mirror, dict):
            for key in mirror:
                engine_key = _TAG_ENGINE_KEYS.get(key, key)
                if engine_key not in settings:
                    continue
                aliases = set(_TAG_COMMAND_ALIASES.get(key, (key,))) | {engine_key}
                if key.startswith("tag_filter_slot"):
                    aliases.add("tag_response_filter_slots")
                if key == "confirm_growth_enabled":
                    aliases.add("confirm_change_mode")
                if key == "confirm_change_mode":
                    aliases.add("confirm_growth_enabled")
                if key == "noise_window_s":
                    aliases.update(("noise_accum_s", "det_noise_accum_s"))
                if requested.isdisjoint(aliases):
                    updates.pop(engine_key, None)
                    continue
                mirror[key] = settings[engine_key]
                if store is not None and key in store[store["active"]]:
                    store[store["active"]][key] = settings[engine_key]
        data.update(updates)
        if "det_ratio0" in updates:
            data["det_ratio"] = updates["det_ratio0"]
        _tag_write_json(path, data)

