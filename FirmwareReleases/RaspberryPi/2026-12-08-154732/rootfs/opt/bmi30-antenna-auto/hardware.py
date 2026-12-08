"""CM5 antenna GPIO ownership using validated runtime noanthogs overlays.

No boot configuration, EEPROM or pinctrl register writes. The daemon owns its
PID lock; this module owns only its unique overlay and a persistent two-line
libgpiod v1 request. All mutating operations require private root-owned /run
state. Commands, GPIO enumeration and live-DT discovery are injectable for tests.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import tempfile
import uuid

LABEL = "gpio-brcmstb@107d517c00"
OFFSETS = (5, 6)
NAMES = ("ANT1", "ANT2")
PAIRS = {"internal": (1, 0), "external": (0, 1)}
OVERLAY_PREFIX = "bmi30-antenna-auto-"
RECEIPT = "owned-overlay.json"


class HardwareError(RuntimeError):
    pass


def _need(value, message):
    if not value:
        raise HardwareError(message)


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _command(argv, *, cwd=None, timeout=10):
    return subprocess.run(argv, cwd=cwd, timeout=timeout, capture_output=True,
                          text=True, check=False)


def _run(command, argv, *, cwd=None):
    try:
        result = command(list(argv), cwd=cwd, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise HardwareError("Command unavailable or timed out: " + argv[0]) from error
    _need(result.returncode == 0, "Command failed: " + argv[0])
    _need(isinstance(result.stdout, str) and len(result.stdout) <= 65536,
          "Unexpected command output")
    return result.stdout


def _overlay_list(command):
    output = _run(command, ["dtoverlay", "-l"]).strip()
    if output == "No overlays loaded":
        return []
    lines = output.splitlines()
    _need(lines and lines[0].strip() == "Overlays (in load order):",
          "Unknown dtoverlay list format")
    names = []
    for line in lines[1:]:
        if not line.strip():
            continue
        match = re.fullmatch(r"\s*(\d+):\s+([A-Za-z0-9_.-]+)(?:\s+.*)?", line)
        _need(match and int(match[1]) == len(names), "Unknown overlay entry")
        names.append(match[2])
    _need(len(names) == len(set(names)), "Ambiguous overlay names")
    return names


def _read_pair(command):
    output = _run(command, ["pinctrl", "get", "ANT1,ANT2"])
    values = {}
    for line in output.splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(
            r"\s*\d+:\s+op\b[^|]*\|\s*(hi|lo)\b[^/]*//\s*"
            r"(ANT[12])(?:/[^=]*)?\s*=\s*output\s*", line)
        _need(match and match[2] not in values, "Unknown antenna readback format")
        values[match[2]] = 1 if match[1] == "hi" else 0
    _need(set(values) == set(NAMES), "Incomplete antenna readback")
    pair = tuple(values[name] for name in NAMES)
    _need(pair in PAIRS.values(), "Antenna state is not a supported selection")
    return pair


def _default_chips():
    try:
        import gpiod
    except ImportError as error:
        raise HardwareError("libgpiod v1 Python bindings unavailable") from error
    _need(hasattr(gpiod, "LINE_REQ_DIR_OUT"), "libgpiod v1 API required")
    return [gpiod.Chip(str(path)) for path in sorted(Path("/dev").glob("gpiochip*"))]


def _default_dt():
    base = Path("/proc/device-tree")
    compatible = (base / "compatible").read_bytes().split(b"\0")
    _need(b"raspberrypi,5-compute-module" in compatible, "This is not a CM5")
    info = {"boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "model": "CM5", "hogs": []}
    for name, offset in zip(("ant1", "ant2"), OFFSETS):
        symbol = (base / "__symbols__" / name).read_bytes().rstrip(b"\0").decode("ascii")
        _need(symbol.startswith("/") and ".." not in Path(symbol).parts,
              "Invalid live antenna symbol")
        node = base / symbol.lstrip("/")
        _need(node.name == name + "-hog" and node.parent.name == "gpio@7d517c00",
              "Unexpected live antenna controller")
        gpio = (node / "gpios").read_bytes()
        _need(len(gpio) == 8 and struct.unpack(">II", gpio) == (offset, 0)
              and (node / "gpio-hog").is_file(), "Unexpected antenna GPIO binding")
        phandle = (node / "phandle").read_bytes()
        _need(len(phandle) == 4, "Missing live antenna phandle")
        info["hogs"].append({"name": name, "path": symbol, "offset": offset,
                             "phandle": struct.unpack(">I", phandle)[0],
                             "status": ((node / "status").read_bytes().rstrip(b"\0").decode("ascii")
                                        if (node / "status").is_file() else "okay")})
    raw = (base / "__overrides__" / "noanthogs").read_bytes()
    expected = b"".join(struct.pack(">I", hog["phandle"]) + b"status=disabled\0"
                         for hog in info["hogs"])
    _need(raw == expected, "Unknown noanthogs override")
    info["noanthogs"] = True
    return info


def _dt_info(provider):
    try:
        info = provider()
    except (OSError, ValueError, UnicodeError, struct.error) as error:
        raise HardwareError("Live antenna Device Tree unavailable") from error
    _need(info.get("model") == "CM5" and info.get("noanthogs") is True,
          "Unsupported CM5 runtime antenna control")
    _need(re.fullmatch(r"[0-9a-f-]{36}", info.get("boot_id", "")), "Invalid boot identity")
    hogs = info.get("hogs", [])
    _need(len(hogs) == 2 and [h.get("name") for h in hogs] == ["ant1", "ant2"]
          and [h.get("offset") for h in hogs] == list(OFFSETS), "Unexpected antenna hog map")
    handles = [h.get("phandle") for h in hogs]
    _need(all(isinstance(v, int) and 0 < v < 0xffffffff for v in handles)
          and len(set(handles)) == 2, "Invalid antenna phandles")
    return info


def _discover(provider, *, consumers, allow_original_hogs=False):
    chips = []
    chosen = None
    try:
        chips = list(provider())
        matches = [chip for chip in chips if chip.label() == LABEL]
        _need(len(matches) == 1, "AON antenna controller absent or ambiguous")
        chosen = matches[0]
        count = chosen.num_lines()
        _need(isinstance(count, int) and 7 <= count <= 256, "Invalid AON line count")
        names = [chosen.get_line(index).name() for index in range(count)]
        _need(all(names.count(name) == 1 and names[offset] == name
                  for name, offset in zip(NAMES, OFFSETS)), "Antenna line names/offsets differ")
        for offset, expected in zip(OFFSETS, consumers):
            line = chosen.get_line(offset)
            # libgpiod v1: direction output=2, active-high=1. Validate the
            # complete v1 API before any mutation; no global gpiochip number.
            _need(callable(getattr(line, "is_used", None)) and line.active_state() == 1,
                  "Unsupported or inverted GPIO line")
            if expected is None:
                unused = not line.is_used() and line.consumer() in (None, "")
                original_hog = (allow_original_hogs and line.is_used()
                                and line.consumer() == "ant" + str(OFFSETS.index(offset) + 1)
                                and line.direction() == 2)
                _need(unused or original_hog, "Antenna line still owned")
            else:
                _need(line.is_used() and line.consumer() == expected and line.direction() == 2,
                      "Unexpected antenna GPIO consumer/direction")
        identity = {"name": chosen.name(), "label": LABEL, "num_lines": count,
                    "offsets": list(OFFSETS), "names": list(NAMES)}
        for chip in chips:
            if chip is not chosen:
                chip.close()
        return chosen, identity
    except Exception:
        for chip in chips:
            try:
                chip.close()
            except Exception:
                pass
        raise


def validate_noanthogs_overlay(raw, hog_phandles):
    """Accept only the qualified two-status FDT; reject extra writes/fixups."""
    _need(isinstance(raw, bytes) and 40 <= len(raw) <= 65536, "Invalid overlay size")
    try:
        magic, total, structure, strings, reserve, version, compatible, cpu, strings_size, structure_size = struct.unpack_from(">10I", raw)
    except struct.error as error:
        raise HardwareError("Invalid FDT header") from error
    _need(magic == 0xd00dfeed and version == 17 and compatible == 16 and cpu == 0,
          "Unsupported FDT header")
    _need(40 <= reserve and reserve + 16 <= structure and structure % 4 == 0
          and structure + structure_size <= strings and strings + strings_size == total
          and total <= len(raw), "Invalid FDT sections")
    _need(raw[reserve:reserve + 16] == bytes(16), "Overlay reserves memory")
    _need(raw[total:] in (b"", b" noanthogs=true\0"), "Unknown FDT trailer")
    table = raw[strings:total]
    nodes = {}; stack = []; offset = structure; end = structure + structure_size; finished = False
    while offset < end:
        _need(offset + 4 <= end, "Truncated FDT token")
        token = struct.unpack_from(">I", raw, offset)[0]; offset += 4
        if token == 1:
            zero = raw.find(b"\0", offset, end); _need(zero >= offset, "Unterminated node")
            try:
                name = raw[offset:zero].decode("ascii")
            except UnicodeError as error:
                raise HardwareError("Invalid node name") from error
            _need("/" not in name and (bool(stack) or name == ""), "Invalid node path")
            offset = (zero + 4) & ~3; stack.append(name); path = "/".join(stack)
            _need(path not in nodes and len(nodes) < 16, "Duplicate/excess FDT node")
            nodes[path] = {}
        elif token == 2:
            _need(bool(stack), "Unbalanced FDT node"); stack.pop()
        elif token == 3:
            _need(stack and offset + 8 <= end, "Property outside FDT node")
            length, name_offset = struct.unpack_from(">II", raw, offset); offset += 8
            _need(name_offset < len(table) and offset + length <= end, "Invalid FDT property")
            zero = table.find(b"\0", name_offset); _need(zero >= name_offset, "Invalid FDT string")
            try:
                key = table[name_offset:zero].decode("ascii")
            except UnicodeError as error:
                raise HardwareError("Invalid FDT property name") from error
            properties = nodes["/".join(stack)]
            _need(key not in properties, "Duplicate FDT property")
            properties[key] = raw[offset:offset + length]; offset = (offset + length + 3) & ~3
        elif token == 9:
            _need(not stack and offset == end, "Unexpected FDT termination"); finished = True; break
        else:
            raise HardwareError("Unsupported FDT token")
    _need(finished and nodes.get("") == {}, "Invalid FDT root")
    fragments = [path for path in nodes if re.fullmatch(r"/fragment[-@][0-9a-fA-F]+", path)]
    _need(len(fragments) == 2 and len(nodes) == 5, "Overlay has extra/missing targets")
    targets = []
    for path in fragments:
        properties = nodes[path]
        _need(set(properties) == {"target"} and len(properties["target"]) == 4,
              "Overlay target is not an exact live phandle")
        targets.append(struct.unpack(">I", properties["target"])[0])
        _need(nodes.get(path + "/__overlay__") == {"status": b"disabled\0"},
              "Overlay changes more than antenna hog status")
    _need(len(set(targets)) == 2 and set(targets) == set(hog_phandles), "Overlay targets different hogs")
    return {"targets": sorted(targets), "sha256": _sha(raw)}


def _private_directory(path, *, create):
    path = Path(path)
    _need(path.is_absolute() and str(path).startswith("/run/") and ".." not in path.parts,
          "State directory must be under /run")
    _need(hasattr(os, "geteuid") and os.geteuid() == 0, "Root-owned control required")
    for ancestor in [*reversed(path.parents), path]:
        _need(not ancestor.is_symlink(), "State path contains a symlink")
        if ancestor.exists() and ancestor != path:
            info = ancestor.stat()
            _need(info.st_uid == 0 and not (info.st_mode & 0o022), "Untrusted state ancestor")
    if create:
        path.mkdir(parents=True, mode=0o700, exist_ok=True)
    _need(path.is_dir() and path.stat().st_uid == 0
          and (path.stat().st_mode & 0o777) == 0o700, "State directory is not private root-owned")
    return path


def _write_exclusive(path, raw):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw); stream.flush(); os.fsync(stream.fileno())


def _read_private(path):
    info = path.lstat()
    _need(not path.is_symlink() and info.st_uid == 0 and info.st_nlink == 1
          and (info.st_mode & 0o777) == 0o600 and path.is_file(), "Untrusted owned artifact")
    return path.read_bytes()


def _choice(pair):
    for name, value in PAIRS.items():
        if tuple(pair) == value:
            return name
    raise HardwareError("Invalid antenna pair")


def cleanup_owned_overlay(state_dir, *, command=None, chip_provider=None, dt_provider=None):
    """ExecStopPost cleanup: remove only a trusted same-boot owned overlay.

    Refuse a changed overlay stack rather than removing/reapplying somebody
    else's later overlay. Retain the receipt on any failed restoration.
    """
    command = command or _command; chip_provider = chip_provider or _default_chips
    dt_provider = dt_provider or _default_dt
    path = Path(state_dir)
    if not path.exists():
        return {"removed": False, "restored": False, "reason": "no-state-directory"}
    path = _private_directory(path, create=False); receipt_path = path / RECEIPT
    if not receipt_path.exists() and not receipt_path.is_symlink():
        return {"removed": False, "restored": False, "reason": "no-owned-receipt"}
    receipt_raw = _read_private(receipt_path)
    try:
        receipt = json.loads(receipt_raw)
    except (ValueError, TypeError) as error:
        raise HardwareError("Invalid owned receipt") from error
    name = receipt.get("overlay_name", "")
    _need(receipt.get("schema") == 1 and re.fullmatch(OVERLAY_PREFIX + "[0-9a-f]{32}", name),
          "Receipt is not our overlay")
    dt = _dt_info(dt_provider)
    _need(receipt.get("boot_id") == dt["boot_id"], "Owned receipt is from another boot")
    _need(receipt.get("hog_phandles") == [h["phandle"] for h in dt["hogs"]], "Live hog identity changed")
    pid = receipt.get("pid")
    _need(isinstance(pid, int) and pid > 1, "Invalid owner PID")
    if pid != os.getpid():
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            pass
        except PermissionError as error:
            raise HardwareError("Owner PID cannot be checked") from error
        else:
            raise HardwareError("Overlay owner is still running")
    overlay_dir = _private_directory(path / "overlays", create=False)
    raw = _read_private(overlay_dir / (name + ".dtbo"))
    proof = validate_noanthogs_overlay(raw, receipt["hog_phandles"])
    _need(proof["sha256"] == receipt.get("overlay_sha256"), "Owned overlay bytes changed")
    before = receipt.get("baseline_overlays")
    _need(isinstance(before, list) and all(isinstance(v, str) for v in before)
          and len(before) == len(set(before)) and name not in before, "Invalid original overlay stack")
    current = _overlay_list(command); removed = False
    if name in current:
        _need(current == before + [name], "Overlay stack changed; manual review required")
        # A failed/partial status update may leave either original kernel hog
        # holding its line. Removing our validated status-only overlay is the
        # recovery in that case too. A foreign userspace owner still blocks it.
        chip, identity = _discover(chip_provider, consumers=(None, None),
                                   allow_original_hogs=True)
        chip.close(); _need(identity == receipt.get("chip"), "GPIO controller identity changed")
        _run(command, ["dtoverlay", "-r", name]); removed = True
    else:
        _need(current == before, "Original overlay stack changed")
    _need(_overlay_list(command) == before, "Owned overlay did not disappear")
    dt_after = _dt_info(dt_provider)
    _need(all(h["status"] in ("okay", "ok") for h in dt_after["hogs"]), "Antenna hogs did not return")
    chip, identity = _discover(chip_provider, consumers=("ant1", "ant2")); chip.close()
    _need(identity == receipt.get("chip") and _read_pair(command) == tuple(receipt.get("initial_pair", ())),
          "Original antenna fallback was not restored")
    _need(_read_private(receipt_path) == receipt_raw, "Owned receipt changed during cleanup")
    receipt_path.unlink()
    return {"removed": removed, "restored": True, "selection": _choice(receipt["initial_pair"])}


class AntennaHardware:
    def __init__(self, state_dir, boot_fallback=None, *, command=None,
                 chip_provider=None, dt_provider=None):
        _need(boot_fallback is None or boot_fallback in PAIRS, "Unknown boot fallback")
        self.state_dir = Path(state_dir); self.boot_fallback = boot_fallback
        self.command = command or _command; self.chip_provider = chip_provider or _default_chips
        self.dt_provider = dt_provider or _default_dt
        self._chip = None; self._bulk = None; self._receipt = False

    def preflight(self):
        """Read-only model, live hog ownership, selection and overlay inventory."""
        _need(self._bulk is None, "Already acquired")
        dt = _dt_info(self.dt_provider)
        _need(all(h["status"] in ("okay", "ok") for h in dt["hogs"]), "Antenna hogs not enabled")
        chip, identity = _discover(self.chip_provider, consumers=("ant1", "ant2")); chip.close()
        pair = _read_pair(self.command)
        selection = _choice(pair)
        _need(self.boot_fallback is None or pair == PAIRS[self.boot_fallback],
              "Observed antenna differs from declared boot fallback")
        overlays = _overlay_list(self.command)
        if self.boot_fallback is None:
            # Latch only a complete verified live boot state, never a public default.
            self.boot_fallback = selection
        return {"chip": identity, "selection": _choice(pair), "pair": list(pair),
                "hogs": dt["hogs"], "boot_id": dt["boot_id"], "overlays": overlays,
                "read_only": True}

    def acquire(self):
        _need(self._bulk is None and not self._receipt, "Already acquired")
        before = self.preflight()
        state = _private_directory(self.state_dir, create=True)
        _need(not (state / RECEIPT).exists() and not (state / RECEIPT).is_symlink(), "Cleanup an earlier receipt first")
        overlays = _private_directory(state / "overlays", create=True)
        work = Path(tempfile.mkdtemp(prefix="generate-", dir=overlays))
        _run(self.command, ["dtparam", "-D", "noanthogs"], cwd=work)
        generated = work / "dry_run.dtbo"
        _need(generated.is_file() and not generated.is_symlink(), "Unknown dtparam dry-run artifact")
        raw = generated.read_bytes()
        proof = validate_noanthogs_overlay(raw, [h["phandle"] for h in before["hogs"]])
        # Recheck after dry-run generation, before creating a mutation receipt.
        _need(self.preflight() == before, "Preflight state changed during dry run")
        name = OVERLAY_PREFIX + uuid.uuid4().hex
        _need(name not in before["overlays"], "Owned overlay name collision")
        _write_exclusive(overlays / (name + ".dtbo"), raw)
        receipt = {"schema": 1, "overlay_name": name, "overlay_sha256": proof["sha256"],
                   "boot_id": before["boot_id"], "pid": os.getpid(), "chip": before["chip"],
                   "hog_phandles": [h["phandle"] for h in before["hogs"]],
                   "initial_pair": before["pair"], "baseline_overlays": before["overlays"]}
        _write_exclusive(state / RECEIPT, (json.dumps(receipt, sort_keys=True) + "\n").encode())
        self._receipt = True
        try:
            _run(self.command, ["dtoverlay", "-d", str(overlays), name])
            _need(_overlay_list(self.command) == before["overlays"] + [name], "Unexpected loaded overlay stack")
            after_dt = _dt_info(self.dt_provider)
            _need(all(h["status"] == "disabled" for h in after_dt["hogs"]), "Runtime hog release did not apply")
            self._chip, identity = _discover(self.chip_provider, consumers=(None, None))
            _need(identity == before["chip"], "GPIO identity changed after hog release")
            self._bulk = self._chip.get_lines(list(OFFSETS))
            # libgpiod v1 LINE_REQ_DIR_OUT=3. Explicit defaults avoid an
            # intermediate all-low output request and preserve current pair.
            self._bulk.request(consumer=name, type=3, default_vals=before["pair"])
            _need(tuple(self._bulk.get_values()) == tuple(before["pair"]), "Initial GPIO pair readback differs")
            return {**before, "acquired": True, "read_only": False, "overlay_name": name}
        except BaseException:
            self.close()
            raise

    def current(self):
        if self._bulk is None:
            return _choice(_read_pair(self.command))
        try:
            return _choice(self._bulk.get_values())
        except BaseException:
            self.close()
            raise

    def select(self, choice):
        _need(self._bulk is not None and self._receipt, "Antenna hardware not acquired")
        try:
            _need(choice in PAIRS, "Unknown antenna selection")
            self._bulk.set_values(list(PAIRS[choice]))
            _need(self.current() == choice, "Antenna pair readback differs")
            return choice
        except BaseException:
            self.close()
            raise

    def close(self):
        """Release our line handles, then restore original hogs and selection."""
        if self._bulk is not None:
            try:
                self._bulk.release()
            except Exception:
                # Closing the chip also releases this process's line handles.
                # Successful hog/fallback readback below is the final proof.
                pass
            finally:
                self._bulk = None
        if self._chip is not None:
            try:
                self._chip.close()
            except Exception:
                pass
            finally:
                self._chip = None
        if not self._receipt:
            return {"removed": False, "restored": False, "reason": "not-acquired"}
        result = cleanup_owned_overlay(self.state_dir, command=self.command,
                                       chip_provider=self.chip_provider, dt_provider=self.dt_provider)
        self._receipt = False
        return result
