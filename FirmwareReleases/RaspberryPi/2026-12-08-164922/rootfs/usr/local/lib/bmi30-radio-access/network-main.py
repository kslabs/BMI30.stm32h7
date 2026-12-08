"""Linux/NetworkManager adapter. Credentials never enter logs or argv."""
from __future__ import annotations
import central_wifi_runtime

import concurrent.futures
import configparser
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import time
import urllib.request
import uuid


def hardware_identity():
    """Derive the network identity from the current CM5, even after a USB move."""
    paths = (Path('/proc/device-tree/serial-number'),
             Path('/sys/firmware/devicetree/base/serial-number'))
    for path in paths:
        try:
            serial = path.read_text().strip('\x00 \t\r\n')
        except (OSError, UnicodeError):
            continue
        if re.fullmatch(r'[0-9a-fA-F]{16}', serial) and int(serial, 16):
            return 'BMI30-' + serial[-9:].upper()
    try:
        cpuinfo = Path('/proc/cpuinfo').read_text()
    except (OSError, UnicodeError):
        cpuinfo = ''
    match = re.search(r'^Serial\s*:\s*([0-9a-fA-F]{16})\s*$', cpuinfo, re.MULTILINE)
    if match and int(match.group(1), 16):
        return 'BMI30-' + match.group(1)[-9:].upper()
    # Cloned hostnames, machine-id and removable-media serials are not identities.
    raise RuntimeError('Raspberry Pi hardware serial is unavailable or invalid')


def run(*args, timeout=12, check=True):
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                            env={**os.environ, "LC_ALL": "C", "PATH": "/usr/sbin:/usr/bin:/sbin:/bin"})
    if check and result.returncode:
        # nmcli errors can contain SSIDs or secrets. Keep journal errors generic.
        raise RuntimeError(f"{args[0]} failed ({result.returncode})")
    return result.stdout.strip()


def split_terse(line):
    fields, value, escape = [], "", False
    for char in line:
        if escape:
            value += char
            escape = False
        elif char == "\\":
            escape = True
        elif char == ":":
            fields.append(value)
            value = ""
        else:
            value += char
    fields.append(value)
    return fields


def atomic(path, value, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(value)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(temp, mode)
    os.replace(temp, path)


def nm_fields(kind, identity, names, secrets=False):
    args = ["nmcli", "-t"] + (["--show-secrets"] if secrets else [])
    output = run(*args, "-f", ",".join(names), kind, "show", identity)
    return {parts[0]: ":".join(parts[1:]) for line in output.splitlines()
            if len(parts := split_terse(line)) >= 2}


def nm_value(profile, name, secrets=False):
    return nm_fields("connection", profile, [name], secrets).get(name, "")


def connection_uuid(value):
    """NetworkManager's missing-connection markers are never profile IDs."""
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value.lower()
    except (ValueError, AttributeError):
        return False


def probe(interface):
    # TLS and an exact 204 reject captive portals. Two independent providers;
    # no user data is sent. The interface binding prevents an alternate route
    # from falsely making a failed Wi-Fi uplink appear healthy.
    def one(url):
        try:
            start = time.monotonic()
            value = run("curl", "--noproxy", "*", "--interface", interface,
                        "--proto", "=https", "--connect-timeout", "3", "--max-time", "5",
                        "-s", "-o", "/dev/null", "-w", "%{http_code}", url, timeout=7)
            return value == "204", (time.monotonic() - start) * 1000
        except (RuntimeError, OSError, subprocess.TimeoutExpired):
            return False, 5000
    urls = ("https://www.gstatic.com/generate_204", "https://cp.cloudflare.com/generate_204")
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(one, urls))
    good = [ms for ok, ms in results if ok]
    return {"ok": bool(good), "rtt_ms": round(min(good), 1) if good else 5000,
            "loss": 1 - len(good) / len(results), "checks": len(results)}


class Checkpoint:
    """NM owns the timeout: a killed process cannot strand the old connection."""
    def __init__(self, interfaces=("wlan0", "wlan0ap"), timeout=150):
        import dbus
        self.dbus = dbus
        self.nm = dbus.Interface(dbus.SystemBus().get_object(
            "org.freedesktop.NetworkManager", "/org/freedesktop/NetworkManager"),
            "org.freedesktop.NetworkManager")
        paths = [self.nm.GetDeviceByIpIface(x) for x in interfaces]
        self.path = self.nm.CheckpointCreate(dbus.Array(paths, signature="o"),
                                             dbus.UInt32(timeout), dbus.UInt32(0))

    def commit(self):
        self.nm.CheckpointDestroy(self.path)

    def rollback(self):
        result = self.nm.CheckpointRollback(self.path)
        try:
            self.nm.CheckpointDestroy(self.path)
        except Exception:
            pass
        if any(int(x) != 0 for x in result.values()):
            raise RuntimeError("NetworkManager rollback incomplete")


def key_string(value):
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")


import peer_router_offer

def _tunnel_uses_station(pid):
    """Match the production SSH transport to its local address and kernel route."""
    import ipaddress
    records = run('ss', '-Htnp', 'state', 'established', 'dport', '=', ':2222', timeout=2)
    def address(endpoint):
        literal = endpoint.rsplit(':', 1)[0].strip('[]').split('%', 1)[0]
        ip = ipaddress.ip_address(literal)
        return getattr(ip, 'ipv4_mapped', None) or ip
    endpoints = []
    for row in records.splitlines():
        fields, _, owner = row.partition('users:')
        if f'"ssh",pid={pid},' in owner:
            src, dst = fields.split()[-2:]
            source, peer = address(src), address(dst)
            if not peer.is_loopback:
                endpoints.append((source, peer))
    if len(endpoints) != 1:
        return False
    source, peer = endpoints[0]
    interfaces = json.loads(run('ip', '-j', 'addr', 'show', 'dev', 'wlan0', timeout=2))
    if not any(a.get('local') == str(source) for nic in interfaces for a in nic.get('addr_info', ())):
        return False
    routes = json.loads(run('ip', '-j', 'route', 'get', str(peer), 'from', str(source), timeout=2))
    return len(routes) == 1 and routes[0].get('dev') == 'wlan0'


def _release_wifi_tunnel(active, active_uuid):
    """Let the approved tunnel agent reacquire its listener on the next uplink."""
    import select
    import signal
    import subprocess
    def main_pid():
        return int(run('systemctl', 'show', 'bmi30-tunnel.service', '-p', 'MainPID', '--value', timeout=2))
    try:
        pid = main_pid()
        if pid <= 1:
            return
        fd = os.pidfd_open(pid)
        try:
            if (Path(f'/proc/{pid}/exe').readlink() != Path('/usr/bin/ssh') or not _tunnel_uses_station(pid)
                    or run('systemctl', 'is-active', 'bmi30-agent.service', timeout=2) != 'active'
                    or main_pid() != pid or active_uuid('wlan0') != active):
                return
            # A pidfd cannot be redirected to a successor by PID reuse. Use the
            # unit's normal signal, without starting a stopped or revoked unit.
            poll = select.poll()
            poll.register(fd, select.POLLIN)
            signal.pidfd_send_signal(fd, signal.SIGTERM)
            outcome = 'closed' if poll.poll(3000) else 'close-pending'
            print('[NETWORK] roaming tunnel=' + outcome, flush=True)
        finally:
            os.close(fd)
    except (AttributeError, OSError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError):
        # Tunnel handoff is optional; the requested NetworkManager action must
        # still proceed when the process exited or inspection is unavailable.
        return


class Network:
    _peer_router_layout = 'stock'
    def __init__(self, config):
        self.config = config
        self.sta = config.get("sta", "wlan0")
        self.ap = config.get("ap", "wlan0ap")

    def _radio_previous_permissions(self):
        path = Path(self.config["portal_config"])
        return json.loads(path.read_text()).get("channel_permissions", {})

    def permissions(self):
        import radio_access_policy
        try:
            value = self._radio_previous_permissions()
        except (OSError, ValueError, TypeError):
            value = None
        return radio_access_policy.permissions(value)

    def refresh_stale_rid(self, core, opener):
        """Request one bounded cached RID EP0 read through its Core owner.

        This never scans RS485 or writes IP/RPi identity. The asynchronous
        response is deliberately ignored; only a later normal status GET can
        supply fresh membership evidence to cohesion.observe().
        """
        if (not isinstance(core, dict) or core.get("ok") is not True or core.get("stale") or core.get("busy")
                or not isinstance(core.get("connection"), dict) or core["connection"].get("connected") is not True):
            return {"attempted":False, "reason":"Core unavailable/stale/busy"}
        rid, sync = core.get("rs485_ident"), core.get("sync")
        if not isinstance(rid, dict) or not isinstance(sync, dict):
            return {"attempted":False, "reason":"Cached RID/sync unavailable"}
        entries = rid.get("nodes")
        own = sync.get("local_node_id", sync.get("device_id"))
        if not isinstance(entries, dict) or not 1 <= len(entries) <= 4 or type(own) is not int:
            return {"attempted":False, "reason":"Known RID membership unavailable/too large"}
        if rid.get("node_count", len(entries)) != len(entries):
            return {"attempted":False, "reason":"Cached RID count inconsistent"}
        now_wall, ids, updated = time.time(), [], []
        for key, entry in entries.items():
            if not isinstance(entry, dict):
                return {"attempted":False, "reason":"Invalid cached RID entry"}
            node, stamp = entry.get("node_id"), entry.get("host_updated_at")
            if (type(node) is not int or not 0 <= node <= 31 or str(node) != str(key)
                    or entry.get("complete") is not True or entry.get("short_valid") is not True
                    or entry.get("node_id_matches_status") is not True or entry.get("node_conflict")
                    or not re.fullmatch(r"[0-9A-Fa-f]{9}", str(entry.get("short_id") or entry.get("host_id") or ""))
                    or type(stamp) not in (int, float) or not float("-inf") < stamp < float("inf")
                    or now_wall-stamp < -1):
                return {"attempted":False, "reason":"Invalid cached RID membership/timestamp"}
            ids.append(node); updated.append(stamp)
        if own not in ids or len(ids) != len(set(ids)):
            return {"attempted":False, "reason":"Local RID membership unverified"}
        mask = sync.get("sync_seen_mask")
        if mask is not None and (type(mask) is not int or not 0 <= mask <= 0xFFFFFFFF
                or {i for i in range(32) if mask & (1 << i)} != set(ids)):
            return {"attempted":False, "reason":"Seen mask has unknown/inconsistent members"}
        # Refresh before the strict45s evidence TTL expires. The normal15–18s
        # tick then has a chance to pick up the asynchronous owner result.
        if all(now_wall-stamp < 30 for stamp in updated):
            return {"attempted":False, "reason":"RID host timestamps not aging yet"}
        now = time.monotonic()
        previous = getattr(self, "_last_rid_refresh_attempt", None)
        if previous is not None and now-previous < 30:
            return {"attempted":False, "reason":"Owner read cooldown"}
        self._last_rid_refresh_attempt = now
        request = urllib.request.Request("http://127.0.0.1:8765/api/command",
            data=json.dumps({"action":"rs485_ident", "params":{"request_scan":False, "device_ids":sorted(ids)}}).encode(),
            headers={"Content-Type":"application/json", "X-BMI30-Source":"network_rid_readonly_refresh"}, method="POST")
        try:
            with opener.open(request, timeout=1.5) as response:
                response.read(65536)  # old/asynchronous cache is not evidence
            return {"attempted":True, "http_completed":True, "device_ids":sorted(ids), "reason":"Await later normal status GET"}
        except (OSError, ValueError, TimeoutError):
            return {"attempted":True, "http_completed":False, "device_ids":sorted(ids), "reason":"Owner read unavailable; membership remains unknown"}

    def active(self, interface):
        try:
            return nm_fields("device", interface, ["GENERAL.CON-UUID"]).get("GENERAL.CON-UUID", "--")
        except (RuntimeError, OSError, subprocess.TimeoutExpired):
            if interface != self.ap:
                raise
            return "--"

    def station_matches(self, local):
        ident = local.get('station_uuid')
        bssid = local.get('bssid', '')
        if not (local.get('uplink') == 'wifi' and local.get('iface') == self.sta
                and re.fullmatch(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', ident or '')
                and re.fullmatch(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}', bssid)):
            return False
        link = run('iw', 'dev', self.sta, 'link', check=False)
        address = re.search(r'^Connected to ([0-9a-fA-F:]+) ', link)
        ssid = re.search(r'^\s*SSID: (.*)$', link, re.M)
        return bool(address and address[1].lower() == bssid and ssid
                    and ssid[1] == local.get('ssid') and self.active(self.sta) == ident)

    def verified_profile(self, local):
        if (not local.get('internet', {}).get('ok') or local.get('path') != [local.get('id')]
                or not self.station_matches(local)):
            return None
        ident = local['station_uuid']
        if peer_router_offer.private_profile(self,ident):
            return None
        fields = nm_fields('connection', ident, ['connection.id', 'connection.uuid',
            '802-11-wireless.mode', '802-11-wireless.ssid', '802-11-wireless-security.key-mgmt',
            '802-11-wireless-security.psk'], secrets=True)
        name = fields.get('connection.id', '')
        ssid = fields.get('802-11-wireless.ssid', '')
        security = fields.get('802-11-wireless-security.key-mgmt', '')
        psk = fields.get('802-11-wireless-security.psk', '')
        if (not name or fields.get('connection.uuid') != ident or fields.get('802-11-wireless.mode') != 'infrastructure'
                or not ssid or ssid != local['ssid'] or ssid.upper().startswith('BMI30')
                or security not in ('wpa-psk', 'sae') or not 8 <= len(psk) <= 64
                or central_wifi_runtime.central_profile(name) or not self.station_matches(local)):
            return None
        return dict(uuid=ident, ssid=ssid, security=security, psk=psk)

    def profiles(self):
        result = {}
        ranks = {}
        active = self.active(self.sta)
        names = ["connection.id", "802-11-wireless.mode", "802-11-wireless.ssid",
                 "802-11-wireless-security.key-mgmt", "802-11-wireless-security.psk", "connection.autoconnect-priority"]
        for line in run("nmcli", "-t", "-f", "UUID,TYPE,NAME", "con", "show").splitlines():
            ident, kind, profile_name = split_terse(line)
            if peer_router_offer.private_profile(self,ident):
                continue
            if central_wifi_runtime.central_profile(profile_name):
                continue
            if kind != "802-11-wireless":
                continue
            p = nm_fields("connection", ident, names, secrets=True)
            ssid = p.get("802-11-wireless.ssid", "")
            security = p.get("802-11-wireless-security.key-mgmt", "")
            if (p.get("802-11-wireless.mode") != "infrastructure" or ssid.upper().startswith("BMI30")
                    or (p.get("connection.id", "").startswith("bmi30-net-") and ident != active)
                    or security not in ("wpa-psk", "sae")):
                continue
            psk = p.get("802-11-wireless-security.psk", "")
            if 8 <= len(psk) <= 64:
                try:priority=int(p.get('connection.autoconnect-priority','0'))
                except ValueError:priority=0
                rank=(ident==active,priority)
                if ssid not in ranks or rank>ranks[ssid]:
                    ranks[ssid]=rank
                    result[ssid] = {"ssid": ssid, "psk": psk, "security": security, "uuid": ident}
        return result

    def visible(self, rescan=False):
        if run('nmcli', '-g', 'GENERAL.NM-MANAGED', 'device', 'show', self.sta, check=False).strip() == 'no':
            return []
        if rescan:
            run("nmcli", "--wait", "5", "device", "wifi", "rescan", "ifname", self.sta, check=False)
        result = []
        output = run("nmcli", "-t", "-f", "SSID,BSSID,FREQ,CHAN,SIGNAL,SECURITY", "device", "wifi",
                     "list", "ifname", self.sta, "--rescan", "no")
        for line in output.splitlines():
            values = split_terse(line)
            if len(values) == 6 and values[2].split()[0].isdigit():
                result.append(dict(zip(("ssid", "bssid", "freq", "channel", "signal", "security"),
                                       (values[0], values[1].lower(), int(values[2].split()[0]),
                                        int(values[3]), int(values[4]), values[5]))))
        return result[:256]

    def snapshot(self):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open("http://127.0.0.1/api/status", timeout=4) as response:
            portal = json.load(response)
        code = portal.get("sync_mode", {}).get("code", "")
        mode = portal.get("sync_mode", {})
        role = mode.get("value", "unknown") if mode.get("device_responded") else "unknown"
        link = run("iw", "dev", self.sta, "link", check=False)
        apinfo = run("iw", "dev", self.ap, "info", check=False)
        get = lambda text, pattern, default="": (m.group(1) if (m := re.search(pattern, text)) else default)
        signal_dbm = int(get(link, r"signal: (-?\d+)", "-100"))
        apssid = get(apinfo, r"\bssid (.+)")
        routes = json.loads(run("ip", "-j", "route"))
        defaults = sorted([r for r in routes if r.get("dst") == "default" and "linkdown" not in r.get("flags", [])],
                          key=lambda r: r.get("metric", 0))
        iface = defaults[0]["dev"] if defaults else self.sta
        addresses, broadcasts = [], []
        addr_rows = json.loads(run("ip", "-j", "-4", "address"))
        for row in addr_rows:
            for addr in row.get("addr_info", []):
                if addr.get("scope") == "global":
                    addresses.append(addr["local"])
                    if addr.get("broadcast"):
                        broadcasts.append(addr["broadcast"])
        ap_addresses = [r["prefsrc"] + "/" + r["dst"].split("/")[-1]
                        for r in routes if r.get("dev") == self.ap and r.get("prefsrc") and "/" in r["dst"]]
        ap_uuid = self.active(self.ap)
        snapshot = {"id": self.config["id"], "role": role,
                "stm32_uid96": portal.get("group_state", {}).get("stm32_uid96", ""),
                "rs485_id": int(code[1:]) if re.fullmatch(r"[MS]\d+", code) else 255,
                "code": code, "ssid": get(link, r"SSID: (.+)"),
                "bssid": get(link, r"Connected to ([0-9a-f:]+)").lower(),
                "freq": int(get(link, r"freq: (\d+)", "0")), "rssi_dbm": signal_dbm,
                "signal": max(0, min(100, 2 * (signal_dbm + 100))),
                "iface": iface, "uplink": "wifi" if iface == self.sta else "ethernet",
                "gateway": defaults[0].get("gateway") if defaults else None,
                "addresses": addresses, "broadcasts": broadcasts,
                "ap": {"ssid": apssid, "bssid": get(apinfo, r"addr ([0-9a-f:]+)").lower(),
                       "rs485_ap_observed": bool(re.search(r"(?m)^\s*type AP\s*$", apinfo)),
                       "rs485_ap_channel": int(get(apinfo, r"(?m)^\s*channel (\d+)", "0")),
                       "address": ap_addresses[0] if ap_addresses else self.config["ap_address"],
                       "available": bool(apssid and connection_uuid(ap_uuid) and re.search(r"\btype AP\b", apinfo))},
                "clients": run("iw", "dev", self.ap, "station", "dump", check=False).count("Station "),
                "station_uuid": self.active(self.sta), "ap_uuid": ap_uuid}
        neighbor_rows, core = [], {}
        try:
            gateway = defaults[0].get("gateway") if defaults else None
            if gateway:
                neighbor_rows = json.loads(run("ip", "-j", "neigh", "show", timeout=4))
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
            pass
        try:
            with opener.open("http://127.0.0.1:8765/api/status", timeout=1.5) as response:
                core = json.load(response)
        except (OSError, ValueError, TimeoutError):
            pass
        # tick() supplies its actual Internet probe before evaluating metadata,
        # then removes this private input; raw Core status is never advertised.
        refresh = self.refresh_stale_rid(core, opener)
        snapshot["_cohesion_observation"] = {"addr_rows":addr_rows, "neighbor_rows":neighbor_rows, "core":core, "rid_refresh":refresh}
        return snapshot

    def profile(self, choice, secret, protected_ap_uuid=None):
        if secret.get('uuid') and peer_router_offer.private_profile(self,secret['uuid']):
            raise RuntimeError('Private router offers cannot become saved profiles')
        if choice.get('peer_router_offer'):
            return peer_router_offer.memory_profile(self,choice,secret)
        bssid = choice["bssid"].lower()
        if not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", bssid):
            raise ValueError("Invalid station BSSID")
        name = "bmi30-net-sta-" + bssid.replace(":", "")
        ident = str(uuid.uuid5(uuid.NAMESPACE_DNS, self.config["id"] + ":sta:" + bssid))
        ap_uuid = self.active(self.ap)
        protected = {value for value in (protected_ap_uuid, ap_uuid) if connection_uuid(value)}
        if ident in protected:
            raise RuntimeError("Station profile aliases a protected AP")
        path = Path("/etc/NetworkManager/system-connections") / (name + ".nmconnection")
        # Validate both disk and loaded NM state before atomic() or con load.
        # A new UUID alone is insufficient if the existing filename is an AP.
        roles = []
        if path.is_symlink():
            raise RuntimeError("Station profile path is redirected")
        if path.exists():
            parser = configparser.ConfigParser(interpolation=None)
            parser.read(path)
            roles.append({"connection.id":parser.get("connection", "id", fallback=""),
                          "connection.uuid":parser.get("connection", "uuid", fallback=""),
                          "connection.interface-name":parser.get("connection", "interface-name", fallback=""),
                          "802-11-wireless.mode":parser.get("wifi", "mode", fallback="")})
        existing = {line.strip() for line in run("nmcli", "-t", "-f", "UUID", "con", "show").splitlines()}
        if ident in existing:
            roles.append(nm_fields("connection", ident, ["connection.id", "connection.uuid",
                         "connection.interface-name", "802-11-wireless.mode"]))
        for role in roles:
            if (role.get("connection.uuid") in protected or role.get("connection.uuid") != ident
                    or role.get("connection.id") != name or role.get("connection.interface-name") != self.sta
                    or role.get("802-11-wireless.mode") != "infrastructure"):
                raise RuntimeError("Existing target is not the owned station profile")
        data = {
            "connection": {"id": name, "uuid": ident, "type": "wifi", "interface-name": self.sta,
                           "autoconnect": "false"},
            "wifi": {"mode": "infrastructure", "ssid": key_string(choice["ssid"]),
                     "bssid": choice["bssid"], "band": "a" if choice["freq"] >= 4900 else "bg", "powersave": "2"},
            "wifi-security": {"key-mgmt": secret.get("security", "wpa-psk"), "psk": key_string(secret["psk"])},
            "ipv4": {"method": "auto", "route-metric": "600"}, "ipv6": {"method": "disabled"}}
        if choice.get('kind') == 'service':
            data['wifi']['channel'] = str(choice['channel'])
        text = "\n".join("[" + section + "]\n" + "\n".join(f"{k}={v}" for k, v in fields.items())
                         + "\n" for section, fields in data.items())
        atomic(path, text)
        run("nmcli", "con", "load", str(path))
        return ident

    def current_ap_frequency(self):
        info = run('iw', 'dev', self.ap, 'info', check=False)
        if not re.search(r'^\s*type AP\s*$', info, re.M):
            return 0
        match = re.search(r'^\s*channel \d+ \((\d+) MHz\)', info, re.M)
        return int(match[1]) if match else 0

    def wait_for_relay_station(self, choice, ident):
        # Bringing up the AP on another channel can briefly disassociate the STA.
        # Two observations of the selected connection precede the usual full
        # snapshot, parent authentication and bound WAN probe.
        expected = dict(station_uuid=ident, iface=self.sta, uplink='wifi',
                        ssid=choice['ssid'], bssid=choice['bssid'].lower())
        deadline = time.monotonic() + 12
        seen = False
        while time.monotonic() < deadline:
            matches = self.station_matches(expected)
            if matches and seen:
                return
            seen = matches
            time.sleep(.5)
        raise RuntimeError('Selected relay station did not reassociate before the deadline')

    def activate(self, choice, secret, verify_peer=None, commit=True, require_internet=True):
        import station_window
        old = self.snapshot()
        import wifi_peer_bootstrap as peer_bootstrap
        service_link = choice.get('kind') == 'service'
        private_router = bool(choice.get('peer_router_offer'))
        if service_link:
            import access_policy
            if (not commit or verify_peer is None or require_internet is not False
                    or not old.get('ap', {}).get('ssid') or old.get('ap_uuid') in ('', '--', None)
                    or old.get('clients') or 'Station ' in run('iw', 'dev', self.ap, 'station', 'dump')
                    or self.remote_desktop_active() or access_policy.offline_mode() or access_policy.maintenance()
                    or self.permissions().get('wifi', True) is not True):
                raise RuntimeError('Hotspot is busy or peer connection is disabled')
        relay = (choice.get('kind') == 'relay' or bool(choice.get('peer_router_offer'))) and verify_peer is not None and commit and require_internet or service_link
        if relay and old.get('bssid') and (old.get('clients') or
                'Station ' in run('iw', 'dev', self.ap, 'station', 'dump')):
            raise RuntimeError('AP clients are using the radio')
        same_channel_relay = bool(relay and old.get('bssid') and old.get('ap', {}).get('ssid')
                and old.get('ap_uuid') not in ('', '--', None) and choice.get('freq', 0) > 0
                and old.get('freq') == choice['freq'] and self.current_ap_frequency() == choice['freq']
                and self.active(self.ap) == old['ap_uuid'] and self.station_matches(old))
        keep_ap = station_window.standalone(old)
        if keep_ap and service_link:
            return peer_bootstrap.standalone_connect(self, old, choice, secret, verify_peer)
        if (keep_ap and choice.get('peer_window') and choice.get('kind') == 'relay' and verify_peer is not None
                and commit and require_internet):
            import uplink_radio
            return uplink_radio.connect(self, old, choice, secret, verify_peer)
        if keep_ap and not private_router and not station_window.reserve_candidate(choice.get('freq')):
            raise RuntimeError('Standalone AP is busy or uses a different channel')
        keep_ap = keep_ap or same_channel_relay
        if not connection_uuid(old.get("ap_uuid")):
            raise RuntimeError("Local AP unavailable; station switch deferred")
        ap_role = nm_fields("connection", old["ap_uuid"], ["802-11-wireless.mode", "connection.interface-name"])
        if ap_role.get("802-11-wireless.mode") != "ap" or ap_role.get("connection.interface-name") != self.ap:
            raise RuntimeError("Protected AP has the wrong connection role")
        if private_router:
            keep_ap = self.active(self.ap) == old['ap_uuid'] and self.current_ap_frequency() == choice['freq']
        previous_channel = None
        if (service_link or private_router) and not keep_ap:
            previous_channel = peer_bootstrap.saved_ap_channel(self, old)
        checkpoint = Checkpoint((self.sta,) if keep_ap else (self.sta, self.ap))
        finalized = False
        try:
            ident = self.profile(choice, secret, protected_ap_uuid=old["ap_uuid"])
            previous = old.get('station_uuid')
            if self.sta == 'wlan0' and previous != ident and connection_uuid(previous):
                _release_wifi_tunnel(previous, self.active)
            # One PHY/one channel: release AP before changing the STA channel.
            if not keep_ap:
                run("nmcli", "--wait", "10", "con", "down", "uuid", old["ap_uuid"], check=False)
            run("nmcli", "--wait", "35", "con", "up", "uuid", ident, "ifname", self.sta, timeout=40)
            if not keep_ap:
                run("nmcli", "con", "modify", *(("--temporary",) if (service_link or private_router) else ()), "uuid", old["ap_uuid"], "wifi.band",
                    "a" if choice["freq"] >= 4900 else "bg", "wifi.channel", str(choice["channel"]))
                run("nmcli", "--wait", "20", "con", "up", "uuid", old["ap_uuid"], "ifname", self.ap, timeout=25)
            if relay and not keep_ap and (old.get('bssid') or private_router):
                self.wait_for_relay_station(choice, ident)
            current = self.snapshot()
            if same_channel_relay and (current.get('ap_uuid') != old['ap_uuid']
                    or self.current_ap_frequency() != choice['freq']):
                raise RuntimeError('AP changed during station handoff')
            if keep_ap and (old['ap_uuid'] != current['ap_uuid'] or station_window.channel_frequency() != choice['freq']):
                raise RuntimeError('AP changed during station acquisition')
            if current["bssid"] != choice["bssid"].lower():
                raise RuntimeError("Associated BSSID differs from selected route")
            if service_link:
                peer_bootstrap.await_radio_link(self, choice, ident, old)
                require_internet = verify_peer(peer_bootstrap.station_gateway(self))
            elif verify_peer:
                verify_peer(current["gateway"])
            health = probe(self.sta) if require_internet or not service_link else {'ok': False}
            if require_internet and not health["ok"]:
                raise RuntimeError("Candidate has no verified internet access")
            if require_internet and (current.get('station_uuid') != ident
                    or current.get('ssid') != choice['ssid'] or not self.station_matches(current)):
                raise RuntimeError('Selected Wi-Fi link changed during verification')
            if service_link:
                peer_bootstrap.check_link(self, choice, ident, old)
            if commit:
                checkpoint.commit()
                finalized = True
            else:
                checkpoint.rollback()
                finalized = True
                self.wait_restored(old)
            # Managed relay profiles intentionally stay autoconnect=false:
            # after reboot the daemon authenticates the parent path first.
            return health
        except Exception:
            if not finalized:
                try:
                    if previous_channel:
                        peer_bootstrap.restore_ap_channel(old, previous_channel)
                finally:
                    checkpoint.rollback()
                self.wait_restored(old)
                if previous_channel and self.current_ap_frequency() != previous_channel[2]:
                    raise RuntimeError('Hotspot channel did not return after peer rollback')
            raise

    def wait_restored(self, old):
        import radio_access_policy
        if not radio_access_policy.enabled():
            return
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            link = run('iw', 'dev', self.sta, 'link', check=False).lower()
            if (self.active(self.sta) == old['station_uuid']
                    and (not old.get('bssid') or old['bssid'].lower() in link)
                    and (not connection_uuid(old.get('ap_uuid')) or self.active(self.ap) == old['ap_uuid'])):
                return
            time.sleep(1)
        raise RuntimeError('Previous station/AP is not restored after rollback')

    def remote_desktop_active(self):
        # A network change can exceed the native XRDP reconnect timeout.
        # Keep healthy links in place while an interactive session uses them.
        return bool(run("ss", "-Htn", "state", "established", "sport", "=", ":3389", check=False))

    def prepare_ap(self):
        import dns_policy
        if self.ap != 'wlan0ap':
            raise RuntimeError('Unapproved AP interface')
        active = self.active(self.ap)
        if active in ('', '--'):
            raise RuntimeError('Local AP unavailable')
        address = nm_value(active, 'ipv4.addresses')
        directory = Path('/etc/NetworkManager/dnsmasq-shared.d')
        existing = dns_policy.read_directory(directory)
        dns_policy.foreign_rules(existing)
        policy = dns_policy.render(self.config['id'])
        old = {name: existing.get(name) for name in dns_policy.OWNED_FILES}
        if address == self.config['ap_address'] and old == policy:
            return False
        dns_policy.syntax_check(policy, existing)
        if run('iw', 'dev', self.ap, 'station', 'dump', check=False).count('Station '):
            raise RuntimeError('AP DNS/subnet change deferred: connected hotspot clients')
        checkpoint = Checkpoint((self.sta, self.ap))
        changed = []
        try:
            if dns_policy.read_directory(directory) != existing:
                raise RuntimeError('DNS policy changed concurrently')
            for name in dns_policy.OWNED_FILES:
                if old[name] == policy[name]:
                    continue
                if dns_policy.read_file(directory / name) != old[name]:
                    raise RuntimeError('DNS policy changed before file write')
                backup = Path('/var/lib/bmi30-network') / ('original-' + name)
                if old[name] is not None and not backup.exists():
                    atomic(backup, old[name])
                changed.append(name)  # Intent before atomic replace/fsync.
                dns_policy.atomic_owned(directory / name, policy[name], old[name], 0o644)
            if address != self.config['ap_address']:
                run('nmcli', 'con', 'modify', 'uuid', active, 'ipv4.method', 'shared',
                    'ipv4.addresses', self.config['ap_address'])
            # Exactly one AP activation; never restart NetworkManager or eth0.
            run('nmcli', '--wait', '20', 'con', 'up', 'uuid', active, 'ifname', self.ap, timeout=25)
            snapshot = self.snapshot()
            if snapshot['ap']['address'] != self.config['ap_address']:
                raise RuntimeError('AP address verification failed')
            checkpoint.commit()
            return True
        except Exception:
            rollback_errors = []
            for name in reversed(changed):
                path = directory / name
                try:
                    current = dns_policy.read_file(path)
                    if current == policy[name]:
                        if old[name] is None:
                            dns_policy.remove_owned(path, policy[name])
                        else:
                            dns_policy.atomic_owned(path, old[name], policy[name], 0o644)
                    elif current != old[name]:
                        raise RuntimeError('Later DNS owner detected')
                except Exception:
                    rollback_errors.append(name)
            checkpoint.rollback()
            if rollback_errors:
                raise RuntimeError('DNS rollback requires manual review')
            raise
