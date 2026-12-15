import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import usb_recovery_boot_order as boot


OLD = b"[all]\nBOOT_UART=1\n# original comment\nBOOT_ORDER=0xf2461\n"
NEW = OLD.replace(b"0xf2461", b"0xf2614")
SECTOR = 0x9F000


def image(config):
    blob = bytearray(b"\xff" * boot.SIZE)
    blob[:16] = b"unchanged-loader"
    section = (b"\x55\xaa\xf1\x1f" + (16 + len(config)).to_bytes(4, "big") + b"bootconf.txt"
               + bytes(4) + config)
    blob[SECTOR:SECTOR + len(section)] = section
    return bytes(blob)


def config_from(blob):
    size = int.from_bytes(blob[SECTOR + 4:SECTOR + 8], "big") - 16
    return blob[SECTOR + 24:SECTOR + 24 + size]


class PhysicalEEPROMTests(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.dir = Path(area.name)
        self.backups = self.dir / "backups"
        self.dt = self.dir / "dt"
        self.dt.mkdir()
        self.flash = image(OLD)
        self.writes = self.reads = 0
        self.tamper = self.bad_readback = self.racing = False
        self.voltage = b"throttled=0x0"
        self.active = OLD
        for obj, attr, replacement in ((boot, "BACKUPS", self.backups), (boot, "DT", self.dt),
                                       (boot, "BOOT", self.dir / "boot"), (boot, "_run", self.run_command),
                                       (boot.shutil, "which", lambda name: None)):
            mock = patch.object(obj, attr, replacement)
            mock.start()
            self.addCleanup(mock.stop)

    def run_command(self, command, *args, **unused):
        if command == "flashrom":
            self.assertEqual(args[:2], boot.SPI[1:])
            if "-w" in args:
                self.assertEqual(args[2], "-l")
                self.assertEqual(args[3].read_text(), "0009f000:0009ffff bootconf\n")
                self.assertEqual(args[4:7], ("-i", "bootconf", "-w"))
                self.flash = args[-1].read_bytes()
                self.writes += 1
            else:
                self.reads += 1
                flash = self.flash
                if self.racing and self.reads == 2 or self.bad_readback and self.writes:
                    flash = b"!" + flash[1:]
                args[-1].write_bytes(flash)
            return b""
        if command == "vcgencmd":
            return self.voltage if args[0] == "get_throttled" else self.active
        self.assertEqual(command, "rpi-eeprom-config")
        if args[0] != "--config":
            return config_from(args[0].read_bytes())
        self.assertEqual(args[2], "--out")
        candidate = image(args[1].read_bytes())
        if self.tamper:
            candidate = b"!" + candidate[1:]
        args[3].write_bytes(candidate)
        return b""

    def apply(self):
        with tempfile.TemporaryDirectory(dir=self.dir) as area:
            return boot._apply("0123456789abcdef", Path(area))

    def test_write_once_verify_physical_read_and_preserve_image_backup(self):
        result = self.apply()
        self.assertEqual(result, dict(verified=True, changed=True, order="0xf2614",
                                      sha256=hashlib.sha256(image(NEW)).hexdigest()))
        backup, = self.backups.iterdir()
        self.assertEqual(backup.read_bytes(), image(OLD))
        self.assertEqual((self.writes, self.reads), (1, 3))
        again = self.apply()
        self.assertTrue(again["verified"])
        self.assertFalse(again["changed"])
        self.assertEqual((self.writes, self.reads), (1, 4))

    def test_correct_physical_order_with_old_cached_firmware_config_requires_no_write(self):
        self.flash = image(NEW)
        self.assertFalse(self.apply()["changed"])
        self.assertEqual((self.writes, self.reads), (0, 1))
        self.assertFalse(self.backups.exists())

    def test_rejects_candidate_with_any_other_changed_bytes(self):
        self.tamper = True
        with self.assertRaisesRegex(RuntimeError, "changes more"):
            self.apply()
        self.assertFalse(self.backups.exists())
        self.assertEqual(self.writes, 0)

    def test_rereads_before_write_to_detect_conflicting_update(self):
        self.racing = True
        with self.assertRaisesRegex(RuntimeError, "changed while"):
            self.apply()
        self.assertEqual(self.writes, 0)

    def test_failed_readback_never_returns_success(self):
        self.bad_readback = True
        with self.assertRaisesRegex(RuntimeError, "Keep power on.*Backup"):
            self.apply()
        self.assertEqual(self.writes, 1)
        self.assertEqual(next(self.backups.iterdir()).read_bytes(), image(OLD))

    def test_existing_corrupt_backup_stops_before_writing(self):
        boot.BACKUPS.mkdir(mode=0o700)
        name = boot.BACKUPS / f"0123456789abcdef-{hashlib.sha256(self.flash).hexdigest()}.bin"
        name.write_bytes(b"partial")
        with self.assertRaisesRegex(RuntimeError, "backup failed"):
            self.apply()
        self.assertEqual(self.writes, 0)
        self.assertEqual(name.read_bytes(), b"partial")

    def test_active_ab_layout_requires_native_ab_support(self):
        with patch.object(boot.shutil, "which", return_value="/usr/bin/rpi-eeprom-ab"), \
                patch.object(boot.subprocess, "run") as run:
            run.return_value.returncode = 0
            with self.assertRaisesRegex(RuntimeError, "A/B"):
                self.apply()
        self.assertEqual(self.writes, 0)

    def test_refuses_to_change_signed_or_pending_or_undervoltage(self):
        path = self.dt / "chosen" / "bootloader" / "signed-boot"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"\x00\x00\x00\x01")
        with self.assertRaisesRegex(RuntimeError, "signing key"):
            self.apply()
        path.unlink()
        self.voltage = b"throttled=0x50001"
        with self.assertRaisesRegex(RuntimeError, "voltage"):
            self.apply()
        boot.BOOT.mkdir()
        (boot.BOOT / "pieeprom.upd").write_bytes(b"pending")
        with self.assertRaisesRegex(RuntimeError, "pending"):
            self.apply()
        self.assertEqual(self.writes, 0)

    def test_verify_identity_before_accessing_spi(self):
        (self.dt / "model").write_bytes(b"Raspberry Pi 5 Model B Rev 1.0\0")
        (self.dt / "compatible").write_bytes(b"brcm,bcm2712\0")
        (self.dt / "serial-number").write_bytes(b"0123456789abcdef\0")
        with self.assertRaisesRegex(RuntimeError, "identified"):
            boot._board()
        (self.dt / "model").write_bytes(b"Raspberry Pi Compute Module 5 Rev 1.0\0")
        self.assertEqual(boot._board(), "0123456789abcdef")
        (self.dt / "compatible").write_bytes(b"brcm,bcm2711\0")
        with self.assertRaisesRegex(RuntimeError, "identified"):
            boot._board()

    def test_preserves_comments_sections_crlf_and_adds_global_order_if_absent(self):
        data = b"[all]\r\nBOOT_UART=1\r\n[none]\r\n  BOOT_ORDER = 0xf41  # old\r\n"
        wanted = data.replace(b"0xf41", b"0xf2614") + b"[all]\r\nBOOT_ORDER=0xf2614\r\n"
        self.assertEqual(boot._updated_config(data), wanted)
        self.assertEqual(boot._updated_config(wanted), wanted)

    def test_fails_closed_for_unknown_config(self):
        with self.assertRaisesRegex(RuntimeError, "BOOT_ORDER"):
            boot._updated_config(b"BOOT_ORDER=broken\n")
        with self.assertRaisesRegex(RuntimeError, "unique"):
            boot._config_page(bytes(boot.SIZE), OLD)
        conflicting = bytearray(image(OLD))
        differing_config = b"[all]\nBOOT_ORDER=0xf41\n"
        conflicting[SECTOR + boot.PAGE:SECTOR + 2 * boot.PAGE] = image(differing_config)[SECTOR:SECTOR + boot.PAGE]
        with self.assertRaisesRegex(RuntimeError, "unique"):
            boot._config_page(conflicting, OLD)


if __name__ == "__main__":
    unittest.main()
