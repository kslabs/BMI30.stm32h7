"""Offline boot and copy regressions, using the same payload as the fleet installer."""
from contextlib import redirect_stdout, nullcontext
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import adoption_patch
import build
import enrollment as e


SERIAL = "1111111111111111"
DONOR = "2222222222222222"


class EnrollmentTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="bmi30-enroll-"))
        self.addCleanup(shutil.rmtree, self.root)
        self.files = build.payload()
        self.assets = self.root / build.LIB
        self.assets.mkdir(parents=True)
        for name, (data, mode) in self.files.items():
            if name.startswith(build.LIB + "/"):
                (self.root / name).write_bytes(data)

    def prepare(self, serial=SERIAL):
        mock_link = patch.object(Path, "symlink_to", autospec=True) if os.name == "nt" else nullcontext()
        with mock_link as change:
            e.prepare(self.root, serial, self.assets)
            if os.name == "nt":
                change.assert_called_once_with(
                    self.root / "etc/systemd/system/multi-user.target.wants/bmi30-agent.service", "../bmi30-agent.service")

    def enroll(self):
        self.prepare()
        private = self.root / "etc/bmi30-agent/id_ed25519"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-P", "", "-N", "",
                        "-C", f"BMI30-{SERIAL}@bmi30-tunnel", "-f", str(private)], check=True,
                       stdin=subprocess.DEVNULL)
        bind = self.root / "var/lib/bmi30-agent/bound_raspberry_serial"
        token = self.root / "var/lib/bmi30-agent/device_api_token"
        bind.write_text(SERIAL)
        token.write_text("A" * 60)
        return private, bind, token

    def test_fresh_or_masked_device_gets_agent_offline(self):
        unit = self.root / e.UNIT
        if os.name != "nt":
            unit.parent.mkdir(parents=True)
            unit.symlink_to("/dev/null")
        self.prepare()
        self.prepare()
        self.assertEqual((self.root / e.CONFIG).read_bytes(), (self.assets / "config.example.json").read_bytes())
        self.assertEqual(unit.read_bytes(), (self.assets / "bmi30-agent.service").read_bytes())
        self.assertFalse((self.root / "etc/bmi30-agent/tunnel.env").exists())
        self.assertFalse((self.root / "etc/systemd/system/multi-user.target.wants/bmi30-tunnel.service").exists())
        self.assertEqual(list((self.root / "var/lib/bmi30-agent").iterdir()), [])

    def test_preserve_valid_key_token_and_custom_interval_across_boots(self):
        private, bind, token = self.enroll()
        cfg = self.root / e.CONFIG
        settings = json.loads(cfg.read_bytes())
        settings["heartbeat_seconds"] = 75
        cfg.write_text(json.dumps(settings))
        key = private.read_bytes()
        self.prepare()
        self.assertEqual(private.read_bytes(), key)
        self.assertEqual(bind.read_text(), SERIAL)
        self.assertEqual(token.read_text(), "A" * 60)
        self.assertEqual(json.loads(cfg.read_bytes()), settings)
        self.assertEqual(list((self.root / "var/backups/bmi30-agent").iterdir()), [])

    def test_cloned_credentials_require_stock_reenrollment_before_checkin(self):
        _, bind, _ = self.enroll()
        (self.root / "etc/hostname").write_text("BMI30-" + SERIAL[-9:])
        obsolete = self.root / (e.UNIT + ".d/05-bmi30-usb-adopt.conf")
        obsolete.parent.mkdir(parents=True)
        obsolete.write_bytes(b"[Unit]\nRequires=bmi30-usb-adopt.service\nAfter=bmi30-usb-adopt.service\n")
        self.prepare(DONOR)
        self.assertFalse(bind.exists())
        self.assertFalse(obsolete.exists())
        self.assertEqual(len(list((self.root / "var/backups/bmi30-agent").glob("*/bound_raspberry_serial"))), 1)
        self.prepare(DONOR)
        self.assertFalse(bind.exists())

    def test_missing_token_invalidates_existing_fingerprint(self):
        _, bind, token = self.enroll()
        token.unlink()
        self.prepare()
        self.assertFalse(bind.exists())

    def test_mismatched_key_pair_on_matching_cm5(self):
        private, bind, _ = self.enroll()
        private.write_bytes(b"damaged private key\n")
        self.prepare()
        self.assertFalse(bind.exists())

    def test_corrupt_token_and_local_config_recover(self):
        _, bind, token = self.enroll()
        token.write_bytes(b"\xff")
        cfg = self.root / e.CONFIG
        cfg.write_text("broken")
        self.prepare()
        self.assertFalse(bind.exists())
        self.assertEqual(json.loads(cfg.read_bytes())["server_url"], "https://www.teiots.net/bmi30")
        self.assertEqual(next((self.root / "var/backups/bmi30-agent").glob("*/config.json")).read_text(), "broken")

    def test_unbound_key_is_never_bound_by_preparer(self):
        self.prepare()
        (self.root / "etc/bmi30-agent/id_ed25519").write_text("foreign-key")
        self.prepare()
        self.assertFalse((self.root / "var/lib/bmi30-agent/bound_raspberry_serial").exists())

    def test_recovery_hooks_are_idempotent_and_keep_site_changes(self):
        base = build.RPI / "utilities/migrate_system_between_disks.sh"
        alternate = base.read_bytes().replace(b"set -e", b"# site migration\nset -e", 1)
        updated = adoption_patch.render_migration(alternate)
        self.assertIn(b"# site migration", updated)
        self.assertEqual(adoption_patch.render_migration(updated), updated)
        self.assertIn(b'--target-emmc "$TARGET_ROOT_MNT"', updated)
        with self.assertRaises(ValueError):
            adoption_patch.render_migration(b"nothing")
        adopter = build.PROJECT / "host/bmi30_usb_recovery/usb_recovery_adopt.py"
        updated = adoption_patch.render_adopter(adopter.read_bytes())
        self.assertNotIn(b";mask('bmi30-agent')", updated)
        self.assertEqual(adoption_patch.render_adopter(updated), updated)

    def test_build_is_deterministic_with_startup_dependencies(self):
        self.assertIn(b"bmi30-usb-adopt.service", self.files[build.UNIT_DIR + build.SERVICE][0])
        for unit in ("bmi30-agent", "bmi30-tunnel"):
            self.assertIn(b"Requires=bmi30-inventory-prepare.service", self.files[
                build.UNIT_DIR + unit + ".service.d/10-inventory-prepare.conf"][0])
        with redirect_stdout(io.StringIO()):
            build.build(self.root / "a.tgz")
            build.build(self.root / "b.tgz")
        self.assertEqual((self.root / "a.tgz").read_bytes(), (self.root / "b.tgz").read_bytes())
        with tarfile.open(self.root / "a.tgz") as tar:
            self.assertEqual(tar.getmember(build.UNIT_DIR + "multi-user.target.wants/" + build.SERVICE).linkname,
                             "../" + build.SERVICE)


if __name__ == "__main__":
    unittest.main()
