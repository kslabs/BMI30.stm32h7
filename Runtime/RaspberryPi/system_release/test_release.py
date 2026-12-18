from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import guard
import release

ROOT = Path(__file__).resolve().parents[3]
FOLDER = ROOT/'FirmwareReleases/Publication/2026-12-18-110000'


class ServiceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.index = guard.catalog(FOLDER)
        cls.standard = cls.index['profiles']['standard']
        cls.usb = cls.index['profiles']['usb-saved']

    def test_all_variants(self):
        for profile in self.index['profiles'].values():
            release.check_profile(profile)
            release.check_profile(guard.service_profile(profile,copy=True))
            release.check_profile(guard.service_profile(profile,update=True))

    def test_no_agent(self):
        p = deepcopy(self.standard)
        del p['files']['opt/bmi30-agent/bmi30_agent.py']
        self.assertRaises(ValueError,release.check_profile,p)

    def test_broken_boot(self):
        for group,key in [('units','bmi30-agent.service'),('links',release.AGENT_LINK)]:
            p = deepcopy(self.standard)
            p[group].pop(key)
            self.assertRaises(ValueError,release.check_profile,p)

    def test_antenna_or_bluetooth_missing(self):
        for name in self.standard['effective']:
            p = deepcopy(self.standard)
            del p['files'][name]
            self.assertRaises(ValueError,release.check_profile,p)

    def test_timer_missing(self):
        p = deepcopy(self.standard)
        del p['files'][guard.UNIT_DIR+'bmi30-cleanup.timer']
        self.assertRaises(ValueError,release.check_profile,p)

    def test_lost_usb_adoption(self):
        p = deepcopy(self.usb)
        del p['links'][guard.WANTS+guard.MEDIA_UNIT]
        self.assertRaises(ValueError,release.check_profile,p)

    def test_private_asset(self):
        for key in ('etc/bmi30-agent/id_ed25519','opt/bmi30-agent/device_api_token',
                    'opt/bmi30-network/../secret','/etc/passwd','usr/local/lib/host.key'):
            p = deepcopy(self.standard)
            p['files'][key] = next(iter(p['files'].values()))
            self.assertRaises(ValueError,release.check_profile,p)

    def test_foreign_override(self):
        with patch.object(release,'differences',return_value=[]), \
             patch.object(guard,'topology',return_value={guard.UNIT_DIR+'bmi30-agent.service.d/other.conf'}):
            self.assertRaises(ValueError,guard.check_target,Path('/'),self.standard)

    def test_bit_flip(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp).resolve()
            data = b'valid'
            name = 'opt/bmi30-agent/bmi30_agent.py'
            target = path/name
            target.parent.mkdir(parents=True)
            target.write_bytes(data)
            meta = [release.sha(data),target.stat().st_mode & 0o777,len(data),0,0]
            p = {'files':{name:meta}, 'links':{}}
            with patch.object(release,'check_profile'):
                self.assertEqual(list(release.differences(path,p,ownership=False)),[])
                target.write_bytes(b'other')
                self.assertEqual(list(release.differences(path,p,ownership=False)),[name])

    def test_exact_system_archive(self):
        directory = ROOT/'archives/rollback-releases/Publication/2026-12-18-110000'
        file = directory/'BMI30-system-2026-12-18-110000.zip'
        if not file.is_file():
            self.skipTest('Full backup is stored separately')
        with zipfile.ZipFile(file) as z:
            self.assertEqual(release.validate(z),self.index)


if __name__=='__main__':
    unittest.main()
