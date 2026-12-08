import configparser
import json
from pathlib import Path
import tempfile
import unittest
import ast
import struct
from unittest.mock import Mock

import communication_recovery as recovery
import patch_communication_recovery as patch


class TransportTests(unittest.TestCase):
    def setUp(self):
        namespace = {'struct': struct}
        exec(patch.PARSER, namespace)
        self.parse = namespace['parse_communication_recovery']
        import time
        namespace['time'] = time
        exec('class Transport:\n' + patch.METHODS, namespace)
        self.transport = namespace['Transport']()
        self.packet = b'COM1' + bytes([1, 1, 1, 0]) + struct.pack('<HH', 42, 2000) + bytes(range(12))
        self.transport._ep0_ctrl_transfer = Mock(return_value=self.packet)

    def test_valid_packet_keeps_uid_and_generation(self):
        value = self.parse(self.packet)
        self.assertEqual(value['generation'], 42)
        self.assertEqual(value['stm32_uid96'], bytes(range(12)).hex().upper())
        self.assertTrue(value['pending'] and value['durable'])

    def test_malformed_packet_is_ignored(self):
        for packet in (self.packet[:-1], b'BAD1' + self.packet[4:],
                       self.packet[:5] + bytes([2]) + self.packet[6:],
                       self.packet[:8] + b'\x00\x00' + self.packet[10:]):
            self.assertIsNone(self.parse(packet))

    def test_old_firmware_is_optional_and_queries_are_throttled(self):
        self.transport._ep0_ctrl_transfer.side_effect = OSError('STALL')
        self.assertIsNone(self.transport.get_communication_recovery())
        self.assertIsNone(self.transport.get_communication_recovery())
        self.assertEqual(self.transport._ep0_ctrl_transfer.call_count, 1)

    def test_ack_requires_current_durable_matching_generation(self):
        self.assertFalse(self.transport.ack_communication_recovery(43))
        self.transport._ep0_ctrl_transfer.assert_called_once_with(0xC0, 0x4F, 0, 0, 24, timeout=120)
        self.transport._ep0_ctrl_transfer.reset_mock()
        self.assertTrue(self.transport.ack_communication_recovery(42))
        self.assertEqual(self.transport._ep0_ctrl_transfer.call_args.args, (0x40, 0x50, 42, 0, None))

    def test_invalid_generation_never_touches_usb(self):
        for value in (0, 65536, True, '42'):
            with self.assertRaises(ValueError):
                self.transport.ack_communication_recovery(value)
        self.transport._ep0_ctrl_transfer.assert_not_called()


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / 'config.json'
        self.profiles = self.root / 'profiles'
        self.profiles.mkdir()
        self.state = self.root / 'state.json'
        self.config.write_text(json.dumps({'channel_permissions': {'wifi': False},
                                          'detector': {'mode': 6}, 'portal_account': {'secret': 'unchanged'}}))

    def profile(self, name, kind='wifi', mode='infrastructure', autoconnect='true'):
        path = self.profiles / name
        path.write_text('[connection]\nid=' + name + '\nuuid=' + name + '\ntype=' + kind +
                        '\nautoconnect=' + autoconnect + '\n[wifi]\nmode=' + mode +
                        '\n[wifi-security]\npsk=retain_this_secret\n')
        return path

    def prepare(self, config=None):
        return recovery.prepare_profiles(config or self.config, self.profiles, self.state)

    def read_profile(self, path):
        result = configparser.ConfigParser()
        result.read(path)
        return result

    def test_disabled_wifi_blocks_every_saved_sta_profile_across_boots(self):
        a, b = self.profile('home'), self.profile('fleet', autoconnect='false')
        ap = self.profile('hotspot', mode='ap')
        self.assertEqual(self.prepare(), 1)
        self.assertEqual(self.prepare(), 0)
        for path in (a, b):
            p = self.read_profile(path)
            self.assertEqual(p['connection']['autoconnect'], 'false')
            self.assertEqual(p['wifi-security']['psk'], 'retain_this_secret')
        self.assertEqual(self.read_profile(ap)['connection']['autoconnect'], 'true')

    def test_reenable_restores_each_profiles_original_autoconnect(self):
        a, b = self.profile('home'), self.profile('fleet', autoconnect='false')
        self.prepare()
        config = recovery.read_config(self.config)
        config['channel_permissions']['wifi'] = True
        self.config.write_text(json.dumps(config))
        self.prepare()
        self.assertEqual(self.read_profile(a)['connection']['autoconnect'], 'true')
        self.assertEqual(self.read_profile(b)['connection']['autoconnect'], 'false')

    def test_invalid_config_does_not_enable_networks(self):
        path = self.profile('home')
        self.config.write_text('{broken')
        self.prepare()
        self.assertEqual(self.read_profile(path)['connection']['autoconnect'], 'false')

    def request(self):
        return {'version': 1, 'pending': True, 'durable': True, 'generation': 7,
                'stm32_uid96': '0123456789abcdef01234567'}

    def test_ack_follows_durable_apply_and_preserves_unrelated_settings(self):
        events = []
        def apply():
            c = recovery.read_config(self.config)
            self.assertTrue(all(recovery.permissions(c).values()))
            self.assertIn('in_progress', c['communication_recovery'])
            self.assertNotIn('last_applied', c['communication_recovery'])
            events.append('apply')
        def ack(generation):
            self.assertEqual(generation, 7)
            self.assertIn('last_applied', recovery.read_config(self.config)['communication_recovery'])
            events.append('ack')
        recovery.recover(self.request(), self.config, apply=apply, prepare=self.prepare, acknowledge=ack)
        c = recovery.read_config(self.config)
        self.assertEqual(c['detector'], {'mode': 6})
        self.assertEqual(c['portal_account']['secret'], 'unchanged')
        self.assertEqual(events, ['apply', 'ack'])

    def test_replayed_request_only_retries_ack_after_user_disables_wifi(self):
        events = []
        recovery.recover(self.request(), self.config, apply=lambda: events.append('apply'),
                         prepare=self.prepare, acknowledge=lambda n: events.append('ack'))
        c = recovery.read_config(self.config)
        c['channel_permissions']['wifi'] = False
        self.config.write_text(json.dumps(c))
        recovery.recover(self.request(), self.config, apply=lambda: events.append('apply'),
                         prepare=self.prepare, acknowledge=lambda n: events.append('ack'))
        self.assertFalse(recovery.permissions(recovery.read_config(self.config))['wifi'])
        self.assertEqual(events, ['apply', 'ack', 'ack'])

    def test_apply_failure_keeps_request_unacknowledged_for_retry(self):
        events = []
        def fail():
            raise RuntimeError('service failed')
        with self.assertRaises(RuntimeError):
            recovery.recover(self.request(), self.config, apply=fail, prepare=self.prepare,
                             acknowledge=lambda n: events.append('ack'))
        self.assertEqual(events, [])
        self.assertIn('in_progress', recovery.read_config(self.config)['communication_recovery'])
        recovery.recover(self.request(), self.config, apply=lambda: events.append('apply'),
                         prepare=self.prepare, acknowledge=lambda n: events.append('ack'))
        self.assertEqual(events, ['apply', 'ack'])

    def test_nondurable_or_malformed_requests_cannot_enable_channels(self):
        for change in ({'durable': False}, {'generation': 0}, {'generation': True},
                       {'stm32_uid96': 'neighbor'}, {'pending': False}, {'version': 2}):
            request = {**self.request(), **change}
            self.assertFalse(recovery.recover(request, self.config))
            self.assertFalse(recovery.permissions(recovery.read_config(self.config))['wifi'])


if __name__ == '__main__':
    unittest.main()
