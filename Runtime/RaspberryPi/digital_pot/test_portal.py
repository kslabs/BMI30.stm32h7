"""Exercise the actual release renderer, HTTP validation and browser controls without a board."""
import ast
import gzip
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request
from unittest.mock import Mock

import portal_patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
VERSION = "2026-12-09-143832"


def fixture_page():
    kit = ROOT / "archives/rollback-releases/RaspberryPi" / VERSION
    with tarfile.open(kit / f"BMI30-RaspberryPi-{VERSION}.tar.gz") as t:
        files = {path:(t.extractfile(path).read(), t.getmember(path).mode)
                 for path in (portal_patch.ACTIVE, portal_patch.STANDALONE)}
    original_modes = {n:mode for n, (_,mode) in files.items()}
    updated = portal_patch.apply(files)
    if {n:mode for n,(_,mode) in updated.items()} != original_modes:
        raise ValueError("Portal mode changed")
    p = updated[portal_patch.ACTIVE][0].decode()
    section = re.search(r'<section id="digital-pot".*?</section>',p,re.S)[0]
    script = re.search(r"\(function \(\) \{\{\s+const box = document.getElementById\('digital-pot'\).*?\}\}\(\)\);",p,re.S)[0]
    script = script.replace("{{","{").replace("}}","}")
    files = ast.literal_eval(re.search(r"^LANGUAGE_FILES = ([^\n]+)$",p,re.M)[1])
    tag = ast.literal_eval(re.search(r"^BMI30_I18N_BOOTSTRAP = ([^\n]+)$",p,re.M)[1])
    loader = re.search(r"src=\"/portal-assets/([^\"]+)\"", tag)[1]
    manifest = json.loads(re.search(r"^  const languageFiles = (.*);$",gzip.decompress(files[loader]).decode(),re.M)[1])
    for locale, name in manifest.items():
        dictionary = json.loads(gzip.decompress(files[name]))
        for line in portal_patch.read("portal_text.tsv").splitlines():
            row=line.split("|")
            if dictionary[row[0]] != row[portal_patch.LANGUAGES.index(locale)]:
                raise ValueError(f"{locale}: missing {row[0]}")
    return section,script,tag,{"/portal-assets/"+k:gzip.decompress(v) for k,v in files.items()}


class PortalEndpoints(unittest.TestCase):
    def test_write_and_read_authorization(self):
        helpers={"json":json,"Request":Request,"HTTPError":HTTPError,"CORE_SERVICE_URL":"http://127.0.0.1:8765",
                 "bmi30_usb_origin_allowed":lambda h:h.headers.get("Origin")=="http://device"}
        upstream=Mock()
        helpers["urlopen"]=upstream
        exec(compile(portal_patch.read("portal_endpoint.py"),"endpoint","exec"), helpers)
        endpoint=helpers["portal_digital_pot"]
        for session,method,header,origin,expected in (
                (None,False,None,None,403),(None,True,"1","http://device",403),
                ({},True,None,"http://device",403),({},True,"1","http://other",403),
                ({},True,"1","http://device",None),({},False,None,None,None)):
            body=b'{"channel":1,"value":256}'
            h=SimpleNamespace(headers={"X-BMI30-Digital-Pot":header,"Origin":origin,"Content-Length":str(len(body))},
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
                if method:self.assertEqual(json.loads(req.data),{"action":"digital_pot","params":{"channel":1,"value":256}})
        for invalid in ({"channel":True,"value":180},{"channel":1,"value":257},{"channel":1,"value":3.2},{"auto_requested":1},{"channels":[0,1]}):
            raw=json.dumps(invalid).encode();h.rfile=io.BytesIO(raw)
            h.headers={"Origin":"http://device","X-BMI30-Digital-Pot":"1","Content-Length":str(len(raw))}
            upstream.reset_mock();endpoint(h,write=True)
            self.assertEqual(h._send_json_response.call_args.args[1],400);upstream.assert_not_called()


class Browser(unittest.TestCase):
    def test_rendered_controls(self):
        section,script,tag,files=fixture_page()
        prefix="/bmi30/device/test/"
        checks=(HERE/"test_portal_browser.js").read_text(encoding="utf-8")
        page=('<!doctype html><html lang="en"><head><meta charset="utf-8">'+tag+'</head><body>'
              '<button data-panel="operation">Operating Mode</button><div class="portal-panel" id="panel-operation">'+section+
              '</div><output translate="no" id="result">pending</output><script>'+script+'</script><script>'+checks+'</script></body></html>').encode()
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path==prefix: body,kind=page,"text/html"
                elif self.path in files:body,kind=files[self.path],("text/javascript" if self.path.endswith(".js") else "application/json")
                else:self.send_error(404);return
                self.send_response(200);self.send_header("Content-Type",kind+"; charset=utf-8");self.send_header("Content-Length",str(len(body)))
                self.end_headers();self.wfile.write(body)
            def log_message(self,*args):pass
        chrome=os.environ.get("CHROME") or str(Path(os.environ.get("ProgramFiles",""))/"Google/Chrome/Application/chrome.exe")
        with ThreadingHTTPServer(("127.0.0.1",0),Handler) as server,tempfile.TemporaryDirectory() as profile:
            threading.Thread(target=server.serve_forever,daemon=True).start()
            try:
                result=subprocess.run([chrome,"--headless=new","--disable-gpu","--disable-extensions","--disable-background-networking",
                    "--no-first-run","--user-data-dir="+profile,"--virtual-time-budget=12000","--dump-dom",
                    f"http://127.0.0.1:{server.server_port}"+prefix],capture_output=True,timeout=60,check=True)
                outcome=re.search(rb'<output[^>]+id="result"[^>]*>(.*?)</output>',result.stdout,re.S)
                self.assertIsNotNone(outcome)
                self.assertEqual(outcome[1].decode(),"passed")
            finally:server.shutdown()


if __name__=="__main__":unittest.main()
