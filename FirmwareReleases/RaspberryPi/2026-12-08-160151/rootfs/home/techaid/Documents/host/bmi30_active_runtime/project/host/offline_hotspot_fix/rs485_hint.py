"""Optional RS485 discovery hints. Only the acquisition owner calls EP0."""
import json
import math
import os
from pathlib import Path
import stat
import struct
import time
import uuid


DEVICE_CACHE = '/tmp/bmi30_device_state.json'
NETWORK_STATUS = '/run/bmi30-network/status.json'
MAX_AGE = 60
GET_HINT = 0x53
SET_HINT = 0x52


def _read_json(path, *, network_status=False):
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        info = os.fstat(stream.fileno())
        limit = 2 * 1024 * 1024
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return {}
        if os.name == 'posix':
            allowed = {0}
            if not network_status:
                import pwd
                try:
                    allowed.add(pwd.getpwnam('techaid').pw_uid)
                except KeyError:
                    pass
            if info.st_uid not in allowed or info.st_mode & 0o022:
                return {}
        data = stream.read(limit + 1)
    if len(data) > limit:
        return {}
    value = json.loads(data)
    return value if isinstance(value, dict) else {}


def _process_stamp(pid):
    # Field 22, counted after the final ')' of the unescaped process name.
    if type(pid) is not int or not 1 <= pid <= 0x7fffffff:
        return None
    try:
        started = Path(f'/proc/{pid}/stat').read_bytes().rsplit(b')', 1)[1].split()[19]
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        if len(boot) == 36 and started.isdigit():
            return boot + ':' + started.decode('ascii')
    except (OSError, ValueError, IndexError):
        pass
    return None


def _age(now, stamp, limit):
    return type(stamp) in (float, int) and math.isfinite(stamp) and 0 <= now - stamp < limit


def _local_offer(now, path=NETWORK_STATUS):
    try:
        status = _read_json(path, network_status=True)
        # 0.2.4 publishes checked_mono on successful ticks and keeps that old
        # timestamp on failure. Later releases also flag failed/stale ticks.
        if (status.get('rs485_wifi_enabled') is not True
                or status.get('routing_tick_ok', True) is not True or status.get('stale', False) is not False
                or not _age(now, status.get('checked_mono'), MAX_AGE)):
            return 0
        local = status['local']
        ap = local['ap']
        if (ap.get('rs485_ap_observed') is not True or ap.get('available', True) is not True
                or not ap.get('ssid') or not ap.get('bssid') or not uuid.UUID(local['ap_uuid']).int):
            return 0
        uplink = local.get('uplink')
        iface = local.get('iface') or ''
        direct = (local.get('internet', {}).get('ok') is True and not local.get('parent')
                  and local.get('id') and local.get('path') == [local['id']]
                  and ((uplink == 'wifi' and iface.startswith('wl'))
                       or (uplink == 'ethernet' and iface.startswith(('eth', 'en')))))
        channel = ap.get('rs485_ap_channel')
        if type(channel) is not int or not 1 <= channel <= 13:
            channel = 0
        return (3 if direct else 1) | (channel << 8)
    except (OSError, KeyError, TypeError, ValueError, AttributeError, RecursionError, OverflowError):
        return 0


def _decode(data, selector):
    if len(data) != 12:
        return None
    magic, version, node, flags, channel, age = struct.unpack('<4sBBBBI', data)
    if (magic != b'NWH1' or version != 1 or (node > 31 and node != 255)
            or (selector != 255 and node != selector) or flags not in (0, 1, 3)
            or channel > 13 or (not flags and channel)):
        return None
    return node, flags, age


def _seen_mask(cache):
    sensors = (cache.get('events') or {}).get('sensor_map') or {}
    status = cache.get('stat') or {}
    if sensors.get('valid') is True:
        mask = sensors.get('sync_seen_mask')
    elif status.get('direct_device_id_layout') is True and status.get('sync_layout_valid') is True:
        mask = status.get('sync_seen_mask')
    else:
        return 0
    return mask if type(mask) is int and 0 <= mask <= 0xffffffff else 0


class OwnerHints:
    def __init__(self):
        self.next_tick = self.next_probe = self.next_offer = 0.0
        self.local_id = None
        self.cursor = 0
        self.rows = {}
        # A USB reopen can create another stream in the same Linux process.
        # Start its cache projection empty even when it reconnects to legacy STM.
        self.published = None
        self.pid = os.getpid()
        self.stamp = _process_stamp(self.pid)

    def publish(self, stream, mask, now):
        self.rows = {node: row for node, row in self.rows.items()
                     if mask & (1 << node) and node != self.local_id and row[1] > now}
        rows = [[node, *row] for node, row in sorted(self.rows.items())]
        if rows != self.published:
            saved = stream._write_device_state_cache({
                '_host_only': True, 'source': 'ep0_nwh1',
                'rs485_network_hints': {'pid': self.pid, 'owner': self.stamp, 'rows': rows},
            })
            if saved:
                self.published = rows

    def step(self, stream):
        now = time.monotonic()
        if now < self.next_tick:
            return
        self.next_tick = now + 0.75
        probe = now >= self.next_probe
        assigned = self.local_id is not None and self.local_id < 32
        offer = not probe and assigned and now >= self.next_offer
        mask = _seen_mask(stream.device_state_cache)
        self.publish(stream, mask, now)
        if probe:
            selector = 255
        elif offer:
            value = _local_offer(now)
        else:
            if not assigned:
                return
            nodes = [(self.cursor + i) % 32 for i in range(32)]
            selector = next((node for node in nodes if node != self.local_id and mask & (1 << node)), None)
            if selector is None:
                return
        decoded = None
        failed = False
        if not stream._rs485_ident_lock.acquire(blocking=False):
            return
        try:
            if not stream._ep0_lock.acquire(blocking=False):
                return
            try:
                if offer:
                    self.next_offer = now + 12
                    stream._ep0_ctrl_transfer(0x40, SET_HINT, value, 0, None, timeout=35)
                    return
                if probe:
                    self.next_probe = now + MAX_AGE
                else:
                    self.cursor = (selector + 1) % 32
                packet = stream._ep0_ctrl_transfer(0xc0, GET_HINT, selector, 0, 12, timeout=35)
                decoded = _decode(bytes(packet), selector)
            except Exception as error:
                failed = True
                if probe:
                    self.local_id = None
                    self.rows.clear()
                    if getattr(error, 'errno', None) == 32 or getattr(error, 'backend_error_code', None) == -9:
                        self.next_tick = math.inf  # unsupported until the next USB session
            finally:
                stream._ep0_lock.release()
        finally:
            stream._rs485_ident_lock.release()
        if failed:
            self.publish(stream, mask, now)
            return
        if probe:
            if decoded is None:
                self.next_tick = math.inf
                self.rows.clear()
                self.publish(stream, mask, now)
            else:
                self.local_id = decoded[0]
            return
        if decoded is not None:
            node, flags, age_ms = decoded
            if flags and age_ms < MAX_AGE * 1000:
                self.rows[node] = (flags, now + MAX_AGE - age_ms / 1000)
            else:
                self.rows.pop(node, None)
        self.publish(stream, mask, now)


def preferred_peer_ids(path=DEVICE_CACHE):
    """Order currently advertised bus IDs. Identity and AP authentication belong to Wi-Fi."""
    try:
        hint = _read_json(path)['rs485_network_hints']
        owner = hint.get('owner')
        if not owner or owner != _process_stamp(hint.get('pid')):
            return ()
        rows = hint['rows']
        if not isinstance(rows, list) or len(rows) > 32:
            return ()
        now = time.monotonic()
        active = {}
        for node, flags, until in rows:
            if (type(node) is not int or not 0 <= node <= 31 or type(flags) is not int
                    or flags not in (1, 3) or type(until) not in (int, float)
                    or not 0 < until - now <= MAX_AGE):
                continue
            if node in active:
                return ()
            active[node] = flags
        return tuple(sorted(active, key=lambda node: (-active[node], node)))
    except (OSError, KeyError, TypeError, ValueError, AttributeError, RecursionError, OverflowError):
        return ()
