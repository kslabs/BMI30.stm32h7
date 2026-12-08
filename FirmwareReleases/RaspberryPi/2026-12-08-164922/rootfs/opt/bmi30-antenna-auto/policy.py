"""Pure initial antenna comparison and recovery policy; no hardware or I/O.

The caller supplies monotonic observations and executes emitted actions. Normal
policy compares both paths once after the first established link, then probes
only a failed link. A recovery trial has at most 30 seconds to acquire
three healthy observations, followed by a rolling 30 second observation window
with >=80% positive results and a healthy final observation. Recovery is bounded
by 60 seconds. Initial comparison allows 45 seconds to measure the alternate and
75 seconds total on it; returning the prior path remains capped at 90 seconds
overall. An isolated failed/unknown probe never alone requests a rollback.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
import re
import statistics
from typing import Mapping


ANTENNAS = frozenset(("internal", "external"))
DEFAULT_CONFIG = {
    "initial_comparison_enabled": True,
    "failure_confirmations": 3,
    "failure_min_seconds": 15.0,
    "candidate_timeout_seconds": 30.0,
    "success_confirmations": 3,
    "success_stable_seconds": 30.0,
    "retry_cooldown_seconds": [300.0, 600.0, 1800.0],
    "success_cooldown_seconds": 300.0,
    "maximum_sample_gap_seconds": 10.0,
}

INITIAL_WINDOW_SECONDS = 12.0
INITIAL_MAX_BASELINE_SECONDS = 15.0
INITIAL_DELIVERY_MARGIN = 0.20
INITIAL_RSSI_HYSTERESIS_DB = 3.0
INITIAL_ACQUISITION_SECONDS = 45.0
INITIAL_CANDIDATE_TOTAL_SECONDS = 75.0
INITIAL_OVERALL_SECONDS = 90.0
SETTLE_MINIMUM_DELIVERY = 0.80


@dataclass(frozen=True)
class Observation:
    timestamp: float
    associated: bool | None
    gateway_ok: bool | None
    sta_uuid: str | None = None
    bssid: str | None = None
    frequency: int | None = None
    rssi: float | None = None
    protected: bool = True
    current_antenna: str | None = None


@dataclass(frozen=True)
class Select:
    choice: str
    reason: str


@dataclass(frozen=True)
class PersistLastGood:
    choice: str


Action = Select | PersistLastGood


def _number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _profile(value: object) -> bool:
    return value is None or isinstance(value, str) and 0 < len(value) <= 128 and not any(c.isspace() for c in value)


class AntennaPolicy:
    """Deterministic recovery FSM, driven only by ``observe`` timestamps.

    Association loss or explicit local-gateway failure qualifies as an outage.
    WAN/DNS results are deliberately absent from the observation contract.
    ``None`` means unknown, never failed or successful. During a trial, a
    missing STA UUID is tolerated only while unassociated: an associated link
    must positively match the pinned existing profile before it counts.
    """

    def __init__(self, config: Mapping | None = None, *, last_good: str | None = None,
                 profile_uuid: str | None = None):
        supplied = dict(config or {})
        if supplied.keys() - DEFAULT_CONFIG.keys():
            raise ValueError("unknown_policy_config_key")
        self.config = {**DEFAULT_CONFIG, **supplied}
        if type(self.config["initial_comparison_enabled"]) is not bool:
            raise ValueError("invalid_initial_comparison_flag")
        for key in ("failure_confirmations", "success_confirmations"):
            value = self.config[key]
            if type(value) is not int or value < 3:
                raise ValueError("invalid_confirmation_count")
        for key in ("failure_min_seconds", "candidate_timeout_seconds", "success_stable_seconds",
                    "success_cooldown_seconds", "maximum_sample_gap_seconds"):
            if not _number(self.config[key]) or self.config[key] <= 0:
                raise ValueError("invalid_policy_duration")
        if self.config["failure_min_seconds"] < 15 or self.config["candidate_timeout_seconds"] > 30:
            raise ValueError("unsafe_failure_or_acquisition_window")
        if self.config["success_stable_seconds"] != 30 or self.config["success_cooldown_seconds"] < 300:
            raise ValueError("unsafe_success_or_cooldown_window")
        if self.config["maximum_sample_gap_seconds"] > 15:
            raise ValueError("unsafe_observation_gap")
        delays = self.config["retry_cooldown_seconds"]
        if not isinstance(delays, (list, tuple)) or not delays or any(not _number(x) or x < 300 for x in delays):
            raise ValueError("invalid_retry_cooldown")
        if any(b < a for a, b in zip(delays, delays[1:])):
            raise ValueError("retry_cooldown_must_not_decrease")
        self.config["retry_cooldown_seconds"] = tuple(delays)
        if last_good is not None and last_good not in ANTENNAS:
            raise ValueError("invalid_last_good_antenna")
        if not _profile(profile_uuid):
            raise ValueError("invalid_profile_binding")
        self.last_good = last_good
        self.profile_uuid = profile_uuid
        self.state = "watch"
        self.last_reason = "starting"
        self._last_timestamp: float | None = None
        self._bad_since: float | None = None
        self._bad_count = 0
        self._debounce_antenna: str | None = None
        self._debounce_profile: str | None = None
        self._good_since: float | None = None
        self._good_count = 0
        self._prior: str | None = None
        self._candidate: str | None = None
        self._trial_profile: str | None = None
        self._trial_started: float | None = None
        self._acquire_deadline: float | None = None
        self._total_deadline: float | None = None
        self._cooldown_until = 0.0
        self._failure_count = 0
        self._initial_done = not self.config["initial_comparison_enabled"]
        self._initial_retry_after = 0.0
        self._initial_baseline = None
        self._comparison_phase = None
        self._comparison_baseline = None
        self._comparison_candidate = None
        self._comparison_overall_deadline = None
        self._comparison_result = None
        self._deferred_restoration_choice = None
        self._deferred_restoration_reason = None
        self._settle_window = None

    def _validate(self, obs: Observation) -> None:
        if not isinstance(obs, Observation):
            raise ValueError("observation_required")
        if not _number(obs.timestamp) or obs.timestamp < 0:
            raise ValueError("invalid_monotonic_timestamp")
        if self._last_timestamp is not None and obs.timestamp <= self._last_timestamp:
            raise ValueError("observation_time_must_increase")
        if obs.associated is not None and type(obs.associated) is not bool:
            raise ValueError("invalid_association_signal")
        if obs.gateway_ok is not None and type(obs.gateway_ok) is not bool:
            raise ValueError("invalid_gateway_signal")
        if type(obs.protected) is not bool:
            raise ValueError("invalid_protection_signal")
        if not _profile(obs.sta_uuid):
            raise ValueError("invalid_profile_signal")
        if obs.current_antenna is not None and obs.current_antenna not in ANTENNAS:
            raise ValueError("invalid_antenna_signal")
        if obs.bssid is not None and (not isinstance(obs.bssid, str) or not re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", obs.bssid)):
            raise ValueError("invalid_BSSID_signal")
        if obs.frequency is not None and (type(obs.frequency) is not int or not 1 <= obs.frequency <= 100000):
            raise ValueError("invalid_frequency_signal")
        if obs.rssi is not None and (not _number(obs.rssi) or not -127 <= obs.rssi <= 0):
            raise ValueError("invalid_RSSI_signal")

    @staticmethod
    def _healthy(obs: Observation) -> bool:
        return obs.associated is True and obs.gateway_ok is True and obs.sta_uuid is not None

    @staticmethod
    def _failed(obs: Observation) -> bool:
        return obs.associated is False or obs.associated is True and obs.gateway_ok is False

    def _clear_debounce(self) -> None:
        self._bad_since = None
        self._bad_count = 0
        self._debounce_antenna = self._debounce_profile = None

    def _clear_trial(self) -> None:
        self._prior = self._candidate = self._trial_profile = None
        self._trial_started = self._acquire_deadline = self._total_deadline = None
        self._good_since = None
        self._good_count = 0
        self._comparison_phase = None

    def _abort(self, obs: Observation, reason: str) -> list[Action]:
        prior = self._prior
        initial_not_applied = (reason == "initial_comparison_selection_not_applied"
                               and self._comparison_phase == "candidate"
                               and self._comparison_candidate is None
                               and obs.current_antenna == prior)
        self._failure_count += 1
        delays = self.config["retry_cooldown_seconds"]
        self._cooldown_until = obs.timestamp + delays[min(self._failure_count - 1, len(delays) - 1)]
        if initial_not_applied:
            # A fresh daemon protection check can suppress the request before
            # any alternate was observed. It did not consume the comparison.
            self._initial_done = False
            self._initial_retry_after = self._cooldown_until
            self._initial_baseline = None
        self.state = "cooldown"
        self.last_reason = reason
        self._clear_debounce()
        self._clear_trial()
        if prior and obs.current_antenna != prior and (obs.protected or obs.current_antenna is None):
            # Protection forbids GPIO changes, including a rollback. The trial
            # decision is finished now; keep only a one-shot restoration order.
            self._deferred_restoration_choice = prior
            self._deferred_restoration_reason = reason
            self.last_reason = ("restoration_deferred_readback_unknown" if obs.current_antenna is None
                                else "restoration_deferred_while_protected")
            return []
        # One rollback action maximum; no redundant GPIO request when readback
        # already confirms the original selection (e.g. select failed).
        return [Select(prior, "rollback:" + reason)] if prior and obs.current_antenna != prior else []

    def observe(self, obs: Observation) -> list[Action]:
        self._validate(obs)
        previous_time = self._last_timestamp
        self._last_timestamp = obs.timestamp
        if self._deferred_restoration_choice is not None:
            choice = self._deferred_restoration_choice
            reason = self._deferred_restoration_reason
            if obs.current_antenna == choice:
                self._deferred_restoration_choice = self._deferred_restoration_reason = None
                self.last_reason = "deferred_restoration_already_applied"
                return []
            if obs.current_antenna is None:
                self.last_reason = "restoration_deferred_readback_unknown"
                return []
            if obs.protected:
                self.last_reason = "restoration_deferred_while_protected"
                return []
            self._deferred_restoration_choice = self._deferred_restoration_reason = None
            self._cooldown_until = max(self._cooldown_until, obs.timestamp + self.config["retry_cooldown_seconds"][0])
            self.last_reason = "deferred_restoration_issued"
            return [Select(choice, "rollback:" + reason)]
        stale_gap = previous_time is not None and obs.timestamp - previous_time > self.config["maximum_sample_gap_seconds"]
        if self.state in ("trial", "settle"):
            if stale_gap:
                return self._abort(obs, "candidate_observations_stale")
            return self._observe_comparison(obs) if self._comparison_phase else self._observe_trial(obs)

        if not self._initial_done:
            initial = self._observe_initial_baseline(obs, stale_gap)
            if initial is not None:
                return initial

        if self._healthy(obs):
            self.profile_uuid = obs.sta_uuid
            if self.last_good is None and obs.current_antenna in ANTENNAS:
                self.last_good = obs.current_antenna
            self.state = "watch"
            self.last_reason = "healthy_link_kept"
            self._clear_debounce()
            return []
        if obs.protected:
            self._clear_debounce()
            self.last_reason = "protected_probe_deferred"
            return []
        if obs.timestamp < self._cooldown_until:
            self.state = "cooldown"
            self._clear_debounce()
            self.last_reason = "retry_cooldown"
            return []
        if not self._failed(obs):
            self.state = "watch"
            self._clear_debounce()
            self.last_reason = "link_state_unknown"
            return []
        if obs.current_antenna not in ANTENNAS:
            self._clear_debounce()
            self.last_reason = "antenna_readback_required"
            return []
        # A profile reported during an outage is an existing profile binding,
        # never a request to activate one. The daemon must not invent a UUID.
        profile = obs.sta_uuid or self.profile_uuid
        if self.profile_uuid is not None and obs.sta_uuid is not None and obs.sta_uuid != self.profile_uuid:
            self._clear_debounce()
            self.last_reason = "profile_changed_before_trial"
            return []
        if (self._bad_since is None or stale_gap or self._debounce_antenna != obs.current_antenna
                or self._debounce_profile != profile):
            self._bad_since = obs.timestamp
            self._bad_count = 1
            self._debounce_antenna = obs.current_antenna
            self._debounce_profile = profile
        else:
            self._bad_count += 1
        self.state = "debounce"
        self.last_reason = "confirming_local_link_outage"
        if self._bad_count < self.config["failure_confirmations"] or obs.timestamp - self._bad_since < self.config["failure_min_seconds"]:
            return []
        self._prior = obs.current_antenna
        self._candidate = "external" if self._prior == "internal" else "internal"
        self._trial_profile = profile
        self._trial_started = obs.timestamp
        self._acquire_deadline = obs.timestamp + self.config["candidate_timeout_seconds"]
        self._total_deadline = self._acquire_deadline + self.config["success_stable_seconds"]
        self._good_since = None
        self._good_count = 0
        self.state = "trial"
        self._settle_window = None
        self.last_reason = "confirmed_local_link_outage"
        self._clear_debounce()
        return [Select(self._candidate, self.last_reason)]

    @staticmethod
    def _quality(obs: Observation) -> dict:
        return {"started": obs.timestamp, "antenna": obs.current_antenna,
                "profile": obs.sta_uuid, "observations": 0, "delivered": 0,
                "rssi": [], "radio_paths": set()}

    def _measure(self, quality: dict, obs: Observation) -> None:
        # Missing measurements never become failed packets or successes.
        # Explicit association loss is a failed delivery even without a UUID.
        if self._healthy(obs) or self._failed(obs):
            quality["observations"] += 1
            quality["delivered"] += int(self._healthy(obs))
        if obs.associated is True and obs.sta_uuid == quality["profile"]:
            quality["radio_paths"].add((obs.bssid, obs.frequency))
            if obs.rssi is not None:
                quality["rssi"].append(obs.rssi)

    @staticmethod
    def _quality_public(quality: dict | None) -> dict | None:
        if quality is None:
            return None
        total = quality["observations"]
        paths = quality["radio_paths"]
        single_path = len(paths) == 1 and all(value is not None for value in next(iter(paths)))
        return {"observations": total, "delivered": quality["delivered"],
                "delivery_ratio": quality["delivered"] / total if total else None,
                "rssi_samples": len(quality["rssi"]),
                "median_rssi_dbm": statistics.median(quality["rssi"]) if quality["rssi"] else None,
                "single_radio_path": single_path}

    def _observe_initial_baseline(self, obs: Observation, stale_gap: bool) -> list[Action] | None:
        if obs.timestamp < self._initial_retry_after:
            self._initial_baseline = None
            return None
        baseline = self._initial_baseline
        changed = baseline is not None and (
            stale_gap or obs.current_antenna != baseline["antenna"]
            or obs.sta_uuid is not None and obs.sta_uuid != baseline["profile"])
        if obs.protected or changed:
            self._initial_baseline = None
            baseline = None
        if obs.protected:
            return None
        if baseline is None:
            if not self._healthy(obs) or obs.current_antenna not in ANTENNAS:
                return None
            baseline = self._initial_baseline = self._quality(obs)
            self.profile_uuid = obs.sta_uuid
        self._measure(baseline, obs)
        elapsed = obs.timestamp - baseline["started"]
        if elapsed > INITIAL_MAX_BASELINE_SECONDS:
            self._initial_baseline = None
            return None
        self.state = "watch"
        self.last_reason = "initial_baseline_sampling"
        self._clear_debounce()
        if elapsed < INITIAL_WINDOW_SECONDS or baseline["observations"] < 3:
            return []
        # A real alternate measurement consumes the one comparison attempt.
        # A demonstrably suppressed request may retry only after a cooldown.
        self._initial_done = True
        self._comparison_phase = "candidate"
        self._comparison_baseline = baseline
        self._comparison_candidate = None
        self._initial_baseline = None
        self._prior = baseline["antenna"]
        self._candidate = "external" if self._prior == "internal" else "internal"
        self._trial_profile = baseline["profile"]
        self._trial_started = obs.timestamp
        self._acquire_deadline = obs.timestamp + INITIAL_ACQUISITION_SECONDS
        self._total_deadline = obs.timestamp + INITIAL_CANDIDATE_TOTAL_SECONDS
        self._comparison_overall_deadline = obs.timestamp + INITIAL_OVERALL_SECONDS
        self._good_since = None
        self._good_count = 0
        self.state = "trial"
        self._settle_window = None
        self.last_reason = "initial_antenna_comparison"
        return [Select(self._candidate, self.last_reason)]

    def _comparison_prefers_candidate(self) -> bool:
        prior = self._quality_public(self._comparison_baseline)
        candidate = self._quality_public(self._comparison_candidate)
        difference = candidate["delivery_ratio"] - prior["delivery_ratio"]
        if difference >= INITIAL_DELIVERY_MARGIN - 1e-12:
            self._comparison_result = "candidate_delivery_better"
            return True
        if difference <= -INITIAL_DELIVERY_MARGIN + 1e-12:
            self._comparison_result = "prior_delivery_better"
            return False
        prior_paths = self._comparison_baseline["radio_paths"]
        candidate_paths = self._comparison_candidate["radio_paths"]
        comparable = (prior["single_radio_path"] and candidate["single_radio_path"]
                      and prior_paths == candidate_paths and prior["rssi_samples"] >= 3
                      and candidate["rssi_samples"] >= 3)
        if comparable and candidate["median_rssi_dbm"] - prior["median_rssi_dbm"] >= INITIAL_RSSI_HYSTERESIS_DB:
            self._comparison_result = "candidate_RSSI_better"
            return True
        self._comparison_result = "prior_kept_tie_or_incomparable"
        return False

    def _observe_comparison(self, obs: Observation) -> list[Action]:
        if obs.sta_uuid is not None and obs.sta_uuid != self._trial_profile:
            return self._abort(obs, "profile_changed_trial_aborted")
        if obs.current_antenna is None:
            return self._abort(obs, "antenna_readback_lost_trial_aborted")
        if (self._comparison_phase == "candidate" and self._comparison_candidate is None
                and obs.current_antenna == self._prior):
            return self._abort(obs, "initial_comparison_selection_not_applied")
        if obs.protected and obs.current_antenna != self._candidate:
            return self._abort(obs, "protection_started_trial_aborted")
        if self._comparison_phase == "candidate":
            if obs.current_antenna != self._candidate:
                return self._abort(obs, "initial_comparison_selection_not_applied")
            if self._comparison_candidate is None:
                self._comparison_candidate = self._quality(obs)
                # The first readback may still be unassociated without a UUID.
                # Keep the known profile binding and count acquisition losses.
                self._comparison_candidate["profile"] = self._trial_profile
            quality = self._comparison_candidate
            if quality is not None:
                self._measure(quality, obs)
                ready = (obs.timestamp - quality["started"] >= INITIAL_WINDOW_SECONDS
                         and quality["delivered"] >= 3)
            else:
                ready = False
            if obs.timestamp > self._acquire_deadline:
                return self._abort(obs, "candidate_acquisition_timeout")
            if ready:
                prefers_candidate = self._comparison_prefers_candidate()
                self._comparison_phase = "winner"
                self._good_since = None
                self._good_count = 0
                if not prefers_candidate:
                    if obs.protected:
                        return self._abort(obs, "initial_comparison_prior_preferred")
                    self._candidate = self._prior
                    self._acquire_deadline = obs.timestamp + self.config["candidate_timeout_seconds"]
                    self._total_deadline = min(self._acquire_deadline + self.config["success_stable_seconds"],
                                               self._comparison_overall_deadline)
                    self.state = "trial"
                    self.last_reason = "initial_comparison_prior_preferred"
                    return [Select(self._prior, "rollback:" + self.last_reason)]
                self.last_reason = "initial_comparison_candidate_preferred"
                # The measurement already supplied >=3 proven deliveries.
                # Its final lost packet cannot force a second acquisition.
                self._good_count = quality["delivered"]
                self._start_settle(obs, "initial_winner_stabilizing")
            elif obs.timestamp >= self._acquire_deadline:
                return self._abort(obs, "candidate_acquisition_timeout")
            else:
                self.last_reason = "initial_candidate_sampling"
                return []
        healthy = (obs.current_antenna == self._candidate and self._healthy(obs)
                   and obs.sta_uuid == self._trial_profile)
        if self.state == "trial":
            if healthy:
                self._good_count += 1
                if self._good_since is None:
                    self._good_since = obs.timestamp
                if self._good_count >= 3:
                    self._start_settle(obs, "initial_winner_stabilizing")
            else:
                self._good_count = 0
                self._good_since = None
            if self.state == "trial" and obs.timestamp >= self._acquire_deadline:
                return self._abort(obs, "candidate_acquisition_timeout")
        if self.state == "settle":
            return self._observe_settle(obs, healthy, "initial_comparison_stable_retained")
        return []

    def _observe_trial(self, obs: Observation) -> list[Action]:
        if self._trial_profile is not None and obs.sta_uuid is not None and obs.sta_uuid != self._trial_profile:
            return self._abort(obs, "profile_changed_trial_aborted")
        if obs.current_antenna is None:
            return self._abort(obs, "antenna_readback_lost_trial_aborted")
        if obs.protected and obs.current_antenna != self._candidate:
            return self._abort(obs, "protection_started_trial_aborted")
        if obs.current_antenna == self._prior and self._healthy(obs):
            self.profile_uuid = obs.sta_uuid
            self._cooldown_until = obs.timestamp + self.config["success_cooldown_seconds"]
            self.state = "watch"
            self.last_reason = "prior_link_recovered_before_selection"
            self._clear_trial()
            self._clear_debounce()
            return []
        on_candidate = obs.current_antenna == self._candidate
        # New boards can boot on an external connector without an antenna and
        # never have associated. The daemon enforces a >=30s startup grace.
        # Such a trial only changes the antenna; NM may auto-reconnect an
        # existing profile. Learn its UUID after the first real link succeeds.
        if on_candidate and self._trial_profile is None and self._healthy(obs):
            self._trial_profile = obs.sta_uuid
        healthy = on_candidate and self._healthy(obs) and obs.sta_uuid == self._trial_profile
        if self.state == "trial":
            if healthy:
                if self._good_since is None:
                    self._good_since = obs.timestamp
                self._good_count += 1
                if self._good_count >= self.config["success_confirmations"] and obs.timestamp <= self._acquire_deadline:
                    self._start_settle(obs, "candidate_link_acquired_stabilizing")
            else:
                self._good_since = None
                self._good_count = 0
            if self.state == "trial" and obs.timestamp >= self._acquire_deadline:
                return self._abort(obs, "candidate_acquisition_timeout")
        if self.state == "settle":
            return self._observe_settle(obs, healthy, "candidate_stable_retained")
        return []

    def _start_settle(self, obs: Observation, reason: str) -> None:
        self.state = "settle"
        self._good_since = obs.timestamp
        self.last_reason = reason
        self._settle_window = {"started": obs.timestamp, "updated": obs.timestamp,
                               "observations": 0, "healthy": 0, "last_healthy": False,
                               "failed_count": 0, "failed_since": None, "samples": []}

    def _observe_settle(self, obs: Observation, healthy: bool, retained_reason: str) -> list[Action]:
        """Rolling quality for both trial kinds, within their original bounds."""
        if obs.timestamp > self._total_deadline:
            return self._abort(obs, "candidate_total_timeout")
        window = self._settle_window
        window["updated"] = obs.timestamp
        cutoff = obs.timestamp - self.config["success_stable_seconds"]
        window["samples"] = [(timestamp, positive) for timestamp, positive in window["samples"]
                             if timestamp >= cutoff]
        window["samples"].append((obs.timestamp, healthy))
        window["observations"] = len(window["samples"])
        window["healthy"] = sum(positive for _, positive in window["samples"])
        window["last_healthy"] = healthy
        if not healthy and self._failed(obs):
            if window["failed_since"] is None:
                window["failed_since"] = obs.timestamp
            window["failed_count"] += 1
            if (window["failed_count"] >= self.config["failure_confirmations"]
                    and obs.timestamp - window["failed_since"] >= self.config["failure_min_seconds"]):
                return self._abort(obs, "candidate_stability_lost")
        else:
            # Unknown is not positive delivery and cannot prove an outage.
            window["failed_since"] = None
            window["failed_count"] = 0
        ratio = window["healthy"] / window["observations"]
        if (healthy and obs.timestamp - window["started"] >= self.config["success_stable_seconds"]
                and window["healthy"] >= self.config["success_confirmations"]
                and ratio >= SETTLE_MINIMUM_DELIVERY):
            selected = self._candidate
            self.last_good = selected
            self.profile_uuid = self._trial_profile
            self._failure_count = 0
            self._cooldown_until = obs.timestamp + self.config["success_cooldown_seconds"]
            self.state = "watch"
            self.last_reason = retained_reason
            self._clear_trial()
            return [PersistLastGood(selected)]
        if obs.timestamp >= self._total_deadline:
            return self._abort(obs, "candidate_total_timeout")
        return []

    def public_status(self) -> dict:
        profile = self._trial_profile or self.profile_uuid
        return {"state": self.state, "reason": self.last_reason, "last_good": self.last_good,
                "prior": self._prior, "candidate": self._candidate,
                "profile_binding_hash": hashlib.sha256(profile.encode()).hexdigest()[:16] if profile else None,
                "bad_observations": self._bad_count, "candidate_healthy_observations": self._good_count,
                "cooldown_until_monotonic": self._cooldown_until, "failed_trials": self._failure_count,
                "last_observation_monotonic": self._last_timestamp,
                "candidate_acquisition_deadline": self._acquire_deadline,
                "candidate_total_deadline": self._total_deadline,
                "initial_comparison_done": self._initial_done,
                "initial_retry_after_monotonic": self._initial_retry_after,
                "comparison_phase": self._comparison_phase or ("baseline" if self._initial_baseline else None),
                "comparison_baseline": self._quality_public(self._comparison_baseline or self._initial_baseline),
                "comparison_candidate": self._quality_public(self._comparison_candidate),
                "comparison_result": self._comparison_result,
                "comparison_overall_deadline": self._comparison_overall_deadline,
                "deferred_restoration_choice": self._deferred_restoration_choice,
                "deferred_restoration_reason": self._deferred_restoration_reason,
                "settle_observations": self._settle_window["observations"] if self._settle_window else 0,
                "settle_healthy_observations": self._settle_window["healthy"] if self._settle_window else 0,
                "settle_delivery_ratio": (self._settle_window["healthy"] / self._settle_window["observations"]
                    if self._settle_window and self._settle_window["observations"] else None),
                "settle_elapsed_seconds": (self._settle_window["updated"] - self._settle_window["started"]
                    if self._settle_window else None),
                "settle_window_seconds": self.config["success_stable_seconds"],
                "settle_observation_span_seconds": (self._settle_window["samples"][-1][0]
                    - self._settle_window["samples"][0][0]
                    if self._settle_window and self._settle_window["samples"] else None),
                "settle_last_healthy": self._settle_window["last_healthy"] if self._settle_window else None,
                "settle_failed_streak": self._settle_window["failed_count"] if self._settle_window else 0,
                "policy_scope": "initial_comparison_then_local_link_failure_recovery"}
