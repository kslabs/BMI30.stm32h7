"""Integrate MCP4261 controls into the selected Core of Raspberry 2026-12-09-143832."""
import hashlib
from pathlib import Path


HOST = "home/techaid/Documents/host/bmi30_active_runtime/project/host/"
OWNER = HOST + "BMI30.001.py.2026-11-06-111748"
DRIVER = HOST + "usb_vendor/digital_pot.py"
PARENT_OWNER_SHA = "68f6fa9e20b2c73fea092103fa7a411b0cd5153bfc843d67fdfcb2a4d5f57f1c"


def patch_owner(body):
    if hashlib.sha256(body).hexdigest() != PARENT_OWNER_SHA:
        raise ValueError("Unexpected Core revision for digital potentiometer integration")
    text = body.decode("utf-8")
    additions = (
        ("        scope._relay_service = self.relay_service\n",
         """        from usb_vendor.digital_pot import DigitalPot
        self.digital_pot = DigitalPot(scope, relay_config.with_name("bmi30_digital_pot.json"))
        scope._digital_pot_service = self.digital_pot
""", False),
        ('        if parsed.path == "/api/relay":\n',
         """        if parsed.path == "/api/digital-pot":
            _send_json(self, api.digital_pot.status())
            return
""", True),
        ('            if action_l == "relay":\n',
         """            if action_l == "digital_pot":
                _send_json(self, api.digital_pot.command(params))
                return
""", True),
        ("    def _close_stream(self) -> None:\n",
         """        pot = getattr(self._scope, "_digital_pot_service", None)
        if pot is not None:
            self._attempt("digital potentiometer close", pot.close)
""", False),
    )
    for anchor, code, before in additions:
        if text.count(anchor) != 1:
            raise ValueError(f"Expected one Core integration point: {anchor.strip()}")
        text = text.replace(anchor, code + anchor if before else anchor + code)
    result = text.encode("utf-8")
    compile(result, OWNER, "exec")
    return result


def apply(files):
    """Mutate the rootfs path -> (bytes, mode) mapping. The caller updates release pins."""
    if DRIVER in files:
        raise ValueError("Unexpected pre-existing digital potentiometer driver")
    parent, mode = files[OWNER]
    owner = patch_owner(parent)
    driver = Path(__file__).with_name("digital_pot_driver.py").read_bytes()
    compile(driver, DRIVER, "exec")
    files[OWNER] = owner, mode
    files[DRIVER] = driver, 0o644
