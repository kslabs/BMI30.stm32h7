"""Embedded into hotspot_info_server by portal_patch."""


def portal_digital_pot(handler, *, write=False, send_body=True):
    if handler._get_portal_session() is None or (write and (
        handler.headers.get("X-BMI30-Digital-Pot") != "1" or not bmi30_usb_origin_allowed(handler)
    )):
        handler._send_json_response({"ok": False, "error": "Not authorized."}, 403, send_body=send_body)
        return
    request = Request(f"{CORE_SERVICE_URL}/api/digital-pot")
    if write:
        try:
            length = int(handler.headers.get("Content-Length", "0"))
            if not 0 < length <= 1024:
                raise ValueError()
            body = json.loads(handler.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError()
            keys=set(body)
            if "stm32_uid96" in keys:
                uid=body["stm32_uid96"]
                if not isinstance(uid,str) or len(uid)!=24 or any(c not in "0123456789ABCDEFabcdef" for c in uid):
                    raise ValueError()
                keys.remove("stm32_uid96")
            manual = (keys == {"channel", "value"} and type(body["channel"]) is int and
                      body["channel"] in (0, 1) and type(body["value"]) is int and 0 <= body["value"] <= 256)
            automatic = keys == {"auto_requested"} and type(body["auto_requested"]) is bool
            target = (keys == {"antenna", "target"} and body["antenna"] in ("upper", "lower") and
                      type(body["target"]) is int and 0 < body["target"] < 2**53)
            period = keys == {"period_s"} and type(body["period_s"]) is int and 1 <= body["period_s"] <= 60
            if not (manual or automatic or target or period):
                raise ValueError()
        except (ValueError, UnicodeError):
            handler._send_json_response({"ok": False, "error": "Invalid digital potentiometer request."}, 400)
            return
        request = Request(f"{CORE_SERVICE_URL}/api/command", method="POST",
                          data=json.dumps({"action": "digital_pot", "params": body}).encode(),
                          headers={"Content-Type": "application/json", "X-BMI30-Source": "portal_digital_pot"})
    try:
        with urlopen(request, timeout=7) as reply:
            result = json.loads(reply.read(16384))
        if not isinstance(result, dict):
            raise ValueError()
    except HTTPError as exc:
        handler._send_json_response({"ok": False, "error": "Device readback unavailable."},
                                    exc.code if exc.code in (400, 403, 404, 409, 503) else 502, send_body=send_body)
        return
    except (OSError, ValueError):
        handler._send_json_response({"ok": False, "error": "Device readback unavailable."}, 503, send_body=send_body)
        return
    handler._send_json_response(result, send_body=send_body)
