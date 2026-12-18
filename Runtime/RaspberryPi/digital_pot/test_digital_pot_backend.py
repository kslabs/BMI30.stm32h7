import ast
from concurrent.futures import ThreadPoolExecutor
import errno
import hashlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
import io
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch
from urllib.parse import urlparse
from uuid import uuid4

import backend_patch


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
BASE = "2026-12-09-143832"
TREE = f"rollback/raspberry-{BASE}:FirmwareReleases/RaspberryPi/{BASE}/rootfs/"


def original(path):
    return subprocess.check_output(["git", "show", TREE + path], cwd=ROOT)


def load_driver():
    pkg = types.ModuleType("pot_test_vendor")
    pkg.__path__ = []
    sys.modules[pkg.__name__] = pkg
    for name in ("board_info", "capabilities", "relay_control", "digital_pot"):
        mod = types.ModuleType(pkg.__name__ + "." + name)
        mod.__package__ = pkg.__name__
        sys.modules[mod.__name__] = mod
        data = ((HERE / "digital_pot_driver.py").read_bytes() if name == "digital_pot"
                else original(backend_patch.HOST + "usb_vendor/" + name + ".py"))
        exec(compile(data, name + ".py", "exec"), mod.__dict__)
    return mod


driver = load_driver()
UID = "37343830353251100028000D"


class Stream:
    def __init__(self):
        self._running = True
        self.dev = object()
        self.connected_t = 1
        self._ep0_lock = threading.RLock()
        self.disconnected = False
        self.uid = UID
        self.board = (2, 3, 4, 0)
        self.pot = True
        self.codes = [179, 179]
        self.status = 0
        self.token = 65535
        self.requests = []
        self.writes = []
        self.fault = None

    def get_communication_recovery(self, *, force):
        assert force
        return {"stm32_uid96": bytes.fromhex(self.uid)[::-1].hex()} if self.uid else {}

    def _ep0_ctrl_transfer(self, kind, cmd, value, index, length, *, timeout):
        assert timeout == 200 and cmd in (0x51, 0x55)
        if cmd == 0x51:
            assert (kind,value,index,length) == (0xC0,0,0,12)
            return b"BHW1\x01" + bytes(self.board) + bytes(3)
        if not self.pot:
            raise OSError(errno.EPIPE, "STALL")
        if kind == 0xC0:
            assert (value,index,length) == (0,0,12)
            return struct.pack("<4sBBHHH", b"POT1", 1, self.status, self.token, *self.codes)
        assert (kind,length) == (0x40,None) and 1 <= index <= 65535 and index != self.token
        self.token = index
        self.status = 2
        self.requests.append(value)
        if value == 0x8000:
            return 0
        channel = value >> 9
        code = value & 0x1ff
        assert channel in (0,1) and 0 <= code <= 256
        self.writes.append((channel, code))
        if self.fault == "verify":
            self.status = 4
        elif self.fault == "drift":
            self.codes[1-channel] -= 1
            self.codes[channel] = code
        elif self.fault == "disconnect":
            self.disconnected = True
        else:
            self.codes[channel] = code
        return 0


class DigitalPotTests(unittest.TestCase):
    def setUp(self):
        directory = Path(tempfile.gettempdir()) / ("bmi30-pot-" + uuid4().hex)
        directory.mkdir()
        self.addCleanup(shutil.rmtree, directory)
        self.file = directory / "bmi30_digital_pot.json"
        self.scope = types.SimpleNamespace(stream=Stream())
        self.service = driver.DigitalPot(self.scope, self.file, start=False)
        self.addCleanup(self.service.close)
        self.usb = self.scope.stream

    def set_wiper(self, ch, value):
        return self.service.command({"channel": ch, "value": value})["digital_pot"]

    def test_integration_matches_selected_owner_and_fails_closed(self):
        raw = original(backend_patch.OWNER)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), backend_patch.PARENT_OWNER_SHA)
        files = {backend_patch.OWNER:(raw, 0o644), "other":(b"keep", 0o755)}
        backend_patch.apply(files)
        self.assertEqual(set(files), {backend_patch.OWNER,backend_patch.DRIVER,"other"})
        self.assertEqual(files["other"], (b"keep", 0o755))
        self.assertIn(b'if parsed.path == "/api/digital-pot"', files[backend_patch.OWNER][0])
        self.assertIn(b'if action_l == "digital_pot"', files[backend_patch.OWNER][0])
        with self.assertRaises(ValueError):
            backend_patch.patch_owner(raw+b"\n")

    def test_selected_owner_http_handlers_serve_actual_endpoint(self):
        body = backend_patch.patch_owner(original(backend_patch.OWNER))
        cls, = [n for n in ast.parse(body).body if isinstance(n,ast.ClassDef) and n.name == "ServiceHandler"]
        namespace = {"BaseHTTPRequestHandler":BaseHTTPRequestHandler, "HTTPStatus":HTTPStatus,
                     "API":types.SimpleNamespace(digital_pot=self.service), "urlparse":urlparse, "json":json,
                     "_log_api_command":lambda *args:None, "_send_json":lambda handler,obj,*status: outputs.append(obj)}
        outputs = []
        exec(compile(ast.Module(body=[cls], type_ignores=[]), "<real Core HTTP handler>", "exec"),namespace)
        handler = object.__new__(namespace["ServiceHandler"])
        handler.path = "/api/digital-pot"
        handler.do_GET()
        self.assertEqual(outputs[-1]["channels"],[179,179])
        payload=json.dumps({"action":"digital_pot","params":{"channel":1,"value":128}}).encode()
        handler.path = "/api/command"
        handler.rfile = io.BytesIO(payload)
        handler.headers = {"Content-Length":str(len(payload))}
        handler.do_POST()
        self.assertEqual(outputs[-1]["digital_pot"]["channels"],[179,128])

    def test_clean_start_and_status_only_read(self):
        self.service.restore()
        self.assertEqual(self.usb.requests, [])
        s = self.service.status()
        self.assertEqual(s["channels"], [179,179])
        self.assertTrue(s["available"] and s["supported"])
        self.assertEqual(s["stm32_uid96"], UID)
        self.assertFalse(s["auto_requested"] or s["auto_active"] or self.file.exists())
        self.assertEqual(self.usb.requests, [0x8000])

    def test_endpoints_and_persistence_without_overwriting_other_channel(self):
        first = self.set_wiper(1,256)
        self.assertEqual(first["channels"], [179,256])
        self.assertEqual(first["saved_channels"], [None,256])
        self.assertEqual(self.set_wiper(0,0)["channels"], [0,256])
        auto = self.service.command({"auto_requested":True})["digital_pot"]
        self.assertTrue(auto["auto_requested"])
        self.assertFalse(auto["auto_active"])
        self.assertEqual(self.set_wiper(0,0)["saved_channels"], [0,256])
        self.assertEqual(self.usb.writes, [(1,256),(0,0)])
        self.assertEqual(json.loads(self.file.read_bytes())["boards"][UID], {"channels":{"0":0,"1":256},"auto_requested":True})

    def test_concurrent_commands_keep_both_confirmed_preferences(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks = [pool.submit(self.set_wiper, i, v) for i,v in enumerate((22,244))]
            for task in tasks:
                task.result()
        self.assertEqual(self.usb.codes,[22,244])
        self.assertEqual(self.service.status()["saved_channels"],[22,244])

    def test_bad_types_do_not_visit_usb(self):
        invalid = [{"channel":0,"value":True},{"channel":True,"value":1},{"channel":1,"value":257},
                   {"channel":2,"value":0},{"channel":0,"value":-1},{"value":5},
                   {"auto_requested":1},{"channel":0,"value":5,"auto_requested":False}]
        for request in invalid:
            with self.assertRaises(ValueError):
                self.service.command(request)
        self.assertEqual(self.usb.requests, [])

    def test_unavailable_hardware_old_firmware_and_lost_uid(self):
        self.usb.board = (1,2,2,1)
        self.assertIs(self.service.status()["supported"],False)
        self.usb.connected_t += 1
        self.usb.board = (2,3,4,0)
        self.usb.pot = False
        self.assertIs(self.service.status()["supported"],False)
        self.usb.connected_t += 1
        self.usb.uid = None
        self.usb.pot = True
        with self.assertRaises(RuntimeError):
            self.set_wiper(0,0)
        self.assertEqual(self.usb.requests, [])
        self.assertFalse(self.file.exists())

    def test_restore_only_owned_channel_on_same_uid_once(self):
        self.service.restore()
        self.set_wiper(1,0)
        self.usb.codes = [30,200]
        self.service.restore()
        self.assertEqual(self.usb.codes,[30,200])
        self.usb.connected_t += 1
        self.usb.uid = "000000000000000000000001"
        self.service.restore()
        self.assertEqual(self.usb.codes,[30,200])
        self.usb.connected_t += 1
        self.usb.uid = UID
        self.service.restore()
        self.assertEqual(self.usb.codes,[30,0])
        self.usb.codes[1] = 100
        self.service.restore()
        self.assertEqual(self.usb.codes,[30,100])
        self.assertEqual(self.usb.writes,[(1,0),(1,0)])

    def test_failed_or_unverified_hardware_never_persists(self):
        for failure in ("verify","drift","disconnect"):
            self.usb.disconnected = False
            self.usb.connected_t += 1
            self.usb.fault = failure
            self.usb.codes = [179,179]
            with self.assertRaises((OSError,RuntimeError)):
                self.set_wiper(1,120)
            self.assertFalse(self.file.exists())

    def test_failed_atomic_save_restores_only_changed_channel(self):
        with patch.object(driver, "save_settings", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.set_wiper(1,42)
        self.assertEqual(self.usb.writes,[(1,42),(1,179)])
        self.assertFalse(self.file.exists())

    def test_corrupt_storage_is_preserved_and_no_hardware_write(self):
        self.file.write_bytes(b"corrupt")
        status = self.service.status()
        self.assertEqual(status["channels"], [179,179])
        self.assertTrue(status["error"])
        with self.assertRaises(ValueError):
            self.set_wiper(0,10)
        self.assertEqual(self.usb.writes,[])
        self.assertEqual(self.file.read_bytes(),b"corrupt")

    def test_command_from_old_browser_targets_no_replacement_board(self):
        self.usb.uid = "000000000000000000000001"
        with self.assertRaisesRegex(ValueError, "displayed board"):
            self.service.command({"stm32_uid96":UID,"channel":1,"value":128})
        self.assertEqual(self.usb.requests, [])
        self.assertFalse(self.file.exists())

    def test_confirmed_capability_visible_during_read_failure(self):
        self.assertTrue(self.service.status()["available"])
        self.usb.codes = [0,257]
        s=self.service.status()
        self.assertTrue(s["supported"])
        self.assertFalse(s["available"])
        self.assertEqual(s["channels"],[None,None])
        self.assertTrue(s["error"])


if __name__ == "__main__":
    unittest.main()
