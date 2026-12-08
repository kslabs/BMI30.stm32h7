"""Reconcile an existing CM5 hotspot after its radio associates with a wider BSS."""
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time


AP = "wlan0ap"
STA = "wlan0"
LAYOUT = Path("/run/bmi30-radio-layout/status.json")
TRANSACTION = Path("/run/bmi30-offline-hotspot-fix/station.json")
SETTINGS = Path("/home/techaid/Documents/host/bmi30_config.json")
ERRORS = (OSError, ValueError, subprocess.SubprocessError)
CHECK_ERRORS = ERRORS + (RuntimeError,)


def command(*args, timeout=4):
    p = subprocess.run(args, check=True, capture_output=True, timeout=timeout, text=True,
                       env={**os.environ, "LC_ALL": "C"})
    return p.stdout.strip()


def carrier(interface):
    try:
        return (Path("/sys/class/net") / interface / "carrier").read_text().strip() == "1"
    except OSError:
        # A netdev that is administratively down may return EINVAL.
        return False


def connection(interface):
    value = command("nmcli", "-g", "GENERAL.CON-UUID,GENERAL.CON-PATH", "dev", "show", interface)
    parts = value.splitlines()
    if (len(parts) == 2 and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", parts[0])
            and re.fullmatch(r"/org/freedesktop/NetworkManager/ActiveConnection/\d+", parts[1])):
        return tuple(parts)
    return None


def channel(interface):
    info = command("iw", "dev", interface, "info")
    match = re.search(r"^\s*channel \d+ \((\d+) MHz\), width: (\d+) MHz, center1: (\d+) MHz", info, re.M)
    return tuple(map(int, match.groups())) if match else None


def allowed():
    if not LAYOUT.is_file():
        return False
    layout = json.loads(LAYOUT.read_bytes())
    settings = json.loads(SETTINGS.read_bytes())
    return (layout.get("ok") is True and layout.get("layout") == "primary-AP-virtual-STA"
            and settings.get("channel_permissions", {}).get("hotspot", True) is True)


def pending():
    try:
        return bool(json.loads(TRANSACTION.read_bytes()).get("channel_txn"))
    except FileNotFoundError:
        return False


def restore_ap(profile):
    for attempt in range(2):
        current = connection(AP)
        if current:
            return current[0] == profile
        try:
            command("nmcli", "--wait", "14", "con", "up", "uuid", profile, "ifname", AP, timeout=17)
        except ERRORS:
            if attempt:
                raise
        time.sleep(.25)
    current = connection(AP)
    return bool(current and current[0] == profile)


def reconcile(before, station):
    ap, original = before
    if not allowed() or pending() or connection(AP) != ap or connection(STA) != station:
        return False
    current = channel(STA)
    if not current or current[0] != original[0] or current == original:
        return False
    profile = ap[0]
    fields = command("nmcli", "-g", "802-11-wireless.mode,connection.interface-name",
                     "con", "show", "uuid", profile).splitlines()
    if fields != ["ap", AP]:
        return False
    try:
        command("nmcli", "--wait", "8", "con", "down", "uuid", profile, timeout=11)
    finally:
        if allowed() and not restore_ap(profile):
            raise RuntimeError("hotspot activation was replaced or did not complete")
    if not await_router(station):
        raise RuntimeError("router activation changed while restoring hotspot")
    print(f"[HOTSPOT] Restored AP after router association ({original[1]} to {current[1]} MHz)", flush=True)
    return True


def station_ready(station):
    if connection(STA) != station or not carrier(STA):
        return False
    return (command("iw", "dev", STA, "link").startswith("Connected to ")
            and bool(command("ip", "-4", "-o", "addr", "show", "dev", STA, "scope", "global")))


def await_router(station):
    # NM retains its activation ID and address during a firmware disassociation.
    # Require two live radio reads after the AP is back before reporting success.
    streak = 0
    for _ in range(12):
        time.sleep(.5)
        if station_ready(station):
            streak += 1
            if streak == 2:
                return True
        else:
            streak = 0
    return False


class Guard:
    """Track a real standalone AP. A carrier flap on an active STA is insufficient."""

    def __init__(self):
        self.lock = threading.Lock()
        self.before = None
        self.quiet_since = None
        self.next_probe = 0.0
        self.joined_at = None
        self.handled_station = None
        self.last_cycle = float("-inf")

    def offline_ap(self):
        if not carrier(AP) or not allowed() or connection(STA):
            return None
        if command("iw", "dev", STA, "link") != "Not connected.":
            return None
        ap, band = connection(AP), channel(AP)
        return (ap, band) if ap and band else None

    def capture(self):
        # A coordinated operator transaction has already selected the AP channel.
        try:
            with self.lock:
                before = self.offline_ap()
                if before:
                    self.before = before
        except ERRORS:
            pass

    def tick(self, now):
        if not carrier(STA):
            self.joined_at = None
            if now < self.next_probe:
                return
            self.next_probe = now + 3
            with self.lock:
                ap = self.offline_ap()
                if not ap:
                    self.quiet_since = None
                    self.before = None
                elif self.quiet_since is None:
                    self.quiet_since = now
                elif now - self.quiet_since >= 15:
                    self.before = ap
            return
        self.next_probe = 0
        self.quiet_since = None
        with self.lock:
            before = self.before
        if not before:
            return
        if self.joined_at is None or pending():
            self.joined_at = now
            return
        if now - self.joined_at < 4:
            return
        station = connection(STA)
        current = channel(STA) if station and station_ready(station) else None
        if not current:
            if now - self.joined_at < 15:
                return
        elif station != self.handled_station and now - self.last_cycle >= 60:
            if current[0] == before[1][0] and current != before[1]:
                # Claim this association before touching the radio. A firmware
                # carrier bounce or a delayed NetworkManager reply cannot rearm it.
                self.handled_station = station
                self.last_cycle = now
                reconcile(before, station)
            elif now - self.joined_at < 15:
                return
        with self.lock:
            if self.before == before:
                self.before = None

    def run(self):
        while True:
            try:
                self.tick(time.monotonic())
            except CHECK_ERRORS as exc:
                print(f"[HOTSPOT] Radio transition check: {type(exc).__name__}", flush=True)
            time.sleep(1)
