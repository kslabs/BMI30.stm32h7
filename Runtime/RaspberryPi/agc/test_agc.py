"""Offline POT1, two-channel AGC, detector and Core/portal contract tests."""
import ast
from concurrent.futures import ThreadPoolExecutor
import errno
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
import io
import json
import math
from pathlib import Path
import shutil
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch, Mock
from urllib.parse import urlparse
from urllib.request import Request
from urllib.error import HTTPError
from uuid import uuid4

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent / "host/bmi30_split_bundles/2026-12-19-100000-agc/project"
HOST = PROJECT / "host"
CORE = HOST / "BMI30.001.py.2026-11-06-111748"
ENGINE = HOST / "BMI30.200.py.2026-11-04-185916"
sys.path.insert(0, str(HOST))
from usb_vendor import digital_pot as driver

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
        self.phase_safe = self.pot = True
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
            assert value in (0,1) and (index,length) == (0,12)
            if value and not self.phase_safe:
                raise OSError(errno.EPIPE, "STALL")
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

    def test_selected_owner_http_handlers_serve_actual_endpoint(self):
        body = CORE.read_bytes()
        cls, = [n for n in ast.parse(body).body if isinstance(n,ast.ClassDef) and n.name == "ServiceHandler"]
        namespace = {"FAVICON_PATH":"/favicon.js","BaseHTTPRequestHandler":BaseHTTPRequestHandler, "HTTPStatus":HTTPStatus,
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
        self.assertEqual(self.usb.requests, [0x8000])
        s = self.service.status()
        self.assertEqual(s["channels"], [179,179])
        self.assertTrue(s["available"] and s["supported"])
        self.assertEqual(s["stm32_uid96"], UID)
        self.assertFalse(s["auto_requested"] or s["auto_active"] or self.file.exists())
        self.assertEqual(self.usb.requests, [0x8000,0x8000])

    def test_endpoints_and_persistence_without_overwriting_other_channel(self):
        first = self.set_wiper(1,256)
        self.assertEqual(first["channels"], [179,256])
        self.assertEqual(first["saved_channels"], [None,256])
        self.assertEqual(self.set_wiper(0,0)["channels"], [0,256])
        self.assertEqual(self.set_wiper(0,0)["saved_channels"], [0,256])
        self.assertEqual(self.usb.writes, [(1,256),(0,0)])
        self.assertEqual(json.loads(self.file.read_bytes())["boards"][UID], {"channels":{"0":0,"1":256},"auto_requested":False})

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

    def test_only_pcb_11_can_enable_or_restore_agc(self):
        self.arm()
        self.assertTrue(self.service.status()["auto_active"])
        self.usb.requests.clear()
        # A future board with the same potentiometer must not inherit PCB 1.1 AGC.
        with patch.object(driver, "read_board_info", return_value={
            "protocol": "BHW1", "hardware_revision": "v1.2", "mcp4261_detected": True,
        }):
            self.usb.connected_t += 1
            with self.assertRaises(driver.FeatureUnavailable):
                self.service.restore()
            with self.assertRaises(driver.FeatureUnavailable):
                self.service.command({"auto_requested": True})
            state = self.service.status()
            self.assertIs(state["supported"], False)
            self.assertFalse(state["auto_active"])
            self.update(1, 1, 1)
            self.assertEqual(self.usb.requests, [])
        self.usb.connected_t += 1
        self.service.restore()
        self.assertTrue(self.service.status()["auto_active"])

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



    def arm(self):
        for name,value in (("upper",1200), ("lower",750)):
            self.service.command({"antenna":name, "target":value})
        state = self.service.command({"auto_requested":True})["digital_pot"]
        self.assertTrue(state["auto_active"])

    def update(self, a, b, seq):
        for ch,n in enumerate((a,b)):
            self.service.observe(ch,n,seq)
        for name in driver.ANTENNAS:
            self.service._step(name)

    def test_gain_and_effective_inputs(self):
        self.assertAlmostEqual(driver.gain(0),3.4)
        self.assertAlmostEqual(driver.gain(256),1/15)
        self.assertAlmostEqual(driver.gain(179),1.0692708333333334)
        self.assertTrue(all(driver.gain(i)>driver.gain(i+1)>0 for i in range(256)))
        self.usb.codes=[256,0]
        self.service.restore()
        self.update(340,100,1)
        snap=self.service.snapshot()
        self.assertAlmostEqual(snap["upper"]["input_level"],100)
        self.assertAlmostEqual(snap["lower"]["input_level"],1500)
        self.assertFalse(self.usb.writes)

    def test_independent_steps_no_average_equal_limit_hold(self):
        self.arm()
        saved=self.file.read_bytes()
        self.update(1199,751,1)
        self.assertEqual(self.usb.codes,[180,178])
        self.assertAlmostEqual(self.service.snapshot()["upper"]["gain"],driver.gain(179))
        self.update(1201,749,1)  # duplicate
        self.update(1200,750,2)  # equal
        self.assertEqual(self.usb.codes,[180,178])
        self.update(1201,749,3)
        self.assertEqual(self.usb.codes,[179,179])
        for i in range(4,280):
            self.update(10,10000,i)
        self.assertEqual(self.usb.codes,[256,0])
        self.assertEqual(len(self.usb.writes),260)
        self.assertEqual(saved,self.file.read_bytes())
        self.update(2000,1,280)
        self.assertEqual(self.usb.codes,[255,1])
        with self.assertRaises(ValueError):
            self.set_wiper(1,111)
        self.service.command({"auto_requested":False})
        self.update(2000,1,281)
        self.assertEqual(self.usb.codes,[255,1])
        self.assertEqual(self.service.status()["saved_channels"],[255,1])

    def test_no_stale_backlog_or_invalid_measurement(self):
        self.arm()
        for i,v in enumerate([0,None,math.inf,-1,math.nan]):
            self.update(v,v,i)
        self.assertFalse(self.usb.writes)
        for i in range(100):
            self.service.observe(0,1,100+i)
        self.service.observe(0,2000,201)
        for _ in range(4):
            self.service._step("upper")
        self.assertEqual(self.usb.writes,[(1,180)])
        self.service.observe(1,20,202)
        self.service.command({"auto_requested":False})
        self.service._step("lower")
        self.assertEqual(self.usb.writes,[(1,180)])

    def test_upgrade_older_firmware_and_target_validation(self):
        self.file.write_text(json.dumps({"version":1,"boards":{UID:{"auto_requested":True,"channels":{}}}}))
        self.usb.phase_safe=False
        self.service.restore()
        self.assertFalse(self.service.status()["auto_requested"])
        for bad in (0,True,None,-1,1.5,2**53,"2"):
            with self.assertRaises(ValueError):
                self.service.command({"antenna":"upper","target":bad})
        for name in driver.ANTENNAS:
            self.service.command({"antenna":name,"target":12})
            with self.assertRaises(ValueError):
                self.service.command({"auto_requested":True})
        self.update(100,50,1)
        self.assertFalse(self.usb.writes)

    def test_uid_reconnect_and_fault_stop(self):
        self.arm()
        self.usb.fault="drift"
        self.update(1,1,1)
        self.assertFalse(self.service.status()["auto_active"])
        self.update(1,1,2)
        self.assertEqual(len(self.usb.writes),1)
        self.usb.fault=None
        self.usb.connected_t+=1
        self.usb.uid="1"*24
        self.service.restore()
        self.update(1,1,3)
        self.assertEqual(len(self.usb.writes),1)
        self.usb.uid=UID
        self.usb.connected_t+=1
        self.service.restore()
        self.assertTrue(self.service.status()["auto_active"])
        self.update(1201,749,4)
        self.assertEqual(self.usb.codes,[178,180])

    def test_engine_uses_unsmoothed_reference_once(self):
        self.arm()
        code=ENGINE.read_text(encoding="utf-8")
        start=code.index("\tdef _update_realtime_prevbuf_detection(")
        end=code.index("\t\tsetattr(self, thr_key, int(trigger_level))",start)
        import textwrap
        env=dict(np=types.SimpleNamespace(isfinite=math.isfinite),time=time,
                 _rt_detector_named_filters_active=lambda:False,base_width_decision=lambda *a,**kw:{},
                 _rt_clamp_detector_level=int)
        exec(textwrap.dedent(code[start:end]),env)
        scope=types.SimpleNamespace(_det_enabled=True,_rt_detection_active=lambda:True,
            _digital_pot_service=self.service,_det_accumulated_reference_noise=lambda *a:5000,
            _det_channel_trigger_level=lambda *a:9999,_det_accumulated_signal_noise_ratio=lambda *a:None)
        for ch in (0,1):
            env["_update_realtime_prevbuf_detection"](scope,ch,8000,noise_far_in=1000,
                noise_part_in=1,source_seq_in=123)
            self.service._step(driver.ANTENNAS[ch])
        self.assertEqual(self.usb.codes,[180,178])

    def test_thread_without_any_portal_poll(self):
        self.arm()
        ctl=driver.DigitalPot(self.scope,self.file)
        self.addCleanup(ctl.close)
        for i in range(100):
            if ctl.enabled: break
            time.sleep(.005)
        self.assertTrue(ctl.enabled)
        ctl.observe(0,1199,1)
        ctl.observe(1,751,1)
        for i in range(100):
            if self.usb.codes==[180,178]:break
            time.sleep(.005)
        self.assertEqual(self.usb.codes,[180,178])
        ctl.close()
        self.assertFalse(ctl.thread.is_alive())

class PortalEndpoints(unittest.TestCase):
    def test_write_and_read_authorization(self):
        helpers={"json":json,"Request":Request,"HTTPError":HTTPError,"CORE_SERVICE_URL":"http://127.0.0.1:8765",
                 "bmi30_usb_origin_allowed":lambda h:h.headers.get("Origin")=="http://device"}
        upstream=Mock()
        helpers["urlopen"]=upstream
        exec(compile((HERE/"portal_endpoint.py").read_text(encoding="utf-8"),"endpoint","exec"), helpers)
        endpoint=helpers["portal_digital_pot"]
        for session,method,header,origin,expected in (
                (None,False,None,None,403),(None,True,"1","http://device",403),
                ({},True,None,"http://device",403),({},True,"1","http://other",403),
                ({},True,"1","http://device",None),({},False,None,None,None)):
            body=b'{"antenna":"upper","target":256}'
            h=types.SimpleNamespace(headers={"X-BMI30-Digital-Pot":header,"Origin":origin,"Content-Length":str(len(body))},
                              _get_portal_session=lambda:session,rfile=io.BytesIO(body),_send_json_response=Mock())
            upstream.reset_mock()
            upstream.return_value=io.BytesIO(b'{"ok":true}')
            endpoint(h,write=method)
            if expected:
                self.assertEqual(h._send_json_response.call_args.args[1],expected)
                upstream.assert_not_called()
            else:
                req=upstream.call_args.args[0]
                self.assertEqual(req.full_url,helpers["CORE_SERVICE_URL"]+("/api/command" if method else "/api/digital-pot"))
                if method:self.assertEqual(json.loads(req.data),{"action":"digital_pot","params":{"antenna":"upper","target":256}})
        for invalid in ({"channel":True,"value":180},{"channel":1,"value":257},{"channel":1,"value":3.2},{"auto_requested":1},{"channels":[0,1]}, {"antenna":"bad","target":12}, {"antenna":"lower","target":False}):
            raw=json.dumps(invalid).encode();h.rfile=io.BytesIO(raw)
            h.headers={"Origin":"http://device","X-BMI30-Digital-Pot":"1","Content-Length":str(len(raw))}
            upstream.reset_mock();endpoint(h,write=True)
            self.assertEqual(h._send_json_response.call_args.args[1],400);upstream.assert_not_called()


if __name__ == "__main__":
    unittest.main()
