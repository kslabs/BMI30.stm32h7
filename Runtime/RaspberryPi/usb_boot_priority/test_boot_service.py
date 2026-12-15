import contextlib
from io import StringIO
import json
import unittest
from unittest.mock import Mock, patch

import boot_service


class StartupCheck(unittest.TestCase):
    def run_check(self, verify, boot_mounted=True):
        output = StringIO()
        with patch.object(boot_service.runpy, 'run_path', return_value={'ensure_usb_first': verify}), \
                patch.object(boot_service.Path, 'exists', return_value=True), \
                patch.object(boot_service.os.path, 'ismount', return_value=boot_mounted), \
                contextlib.redirect_stdout(output):
            boot_service.check()
        return json.loads(output.getvalue())

    def test_runs_without_restore_job_and_reports_physical_receipt(self):
        for changed in (False, True):
            receipt = {'order': '0xf2614', 'verified': True, 'changed': changed, 'sha256': '0'*64}
            verifier = Mock(return_value=receipt)
            self.assertEqual(self.run_check(verifier), receipt)
            verifier.assert_called_once_with()

    def test_missing_boot_mount_cannot_hide_a_pending_eeprom_update(self):
        verifier = Mock()
        with self.assertRaisesRegex(RuntimeError, 'partition is not mounted'):
            self.run_check(verifier, boot_mounted=False)
        verifier.assert_not_called()

    def test_physical_readback_failure_reaches_systemd(self):
        with self.assertRaisesRegex(RuntimeError, 'readback'):
            self.run_check(Mock(side_effect=RuntimeError('readback')))
