"""
Tests for blacklisting by detected connection type, e.g. refusing smartphone
apps (no radio endpoint) on a network that only carries RF-originated traffic.

Connection type and callsign only become known in the RPTC packet, after
authentication. The rule under test: a blacklisted RPTC is answered with a NAK
in place of the final RPTACK, and the repeater is removed without ever being
marked connected — so it is never routable.
"""

import copy
import unittest
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hblink4 import hblink as hblink_mod
from hblink4.hblink import HBProtocol
from hblink4.models import RepeaterState
from hblink4.constants import RPTACK, MSTNAK
from hblink4.access_control import RepeaterMatcher, BlacklistError, InvalidPatternError
from hblink4.utils import detect_connection_type


RADIO_ID = b'\x00\x04\xc2\xc0'          # 312000
ADDR = ('203.0.113.55', 54001)

_DETECTION = {
    'app_software': ['PhoneApp'],          # mixed case on purpose: matching must ignore case
}

_CONFIG = {
    'global': {'user_cache': {'timeout': 600}},
    'dashboard': {'enabled': False},
    'connection_type_detection': _DETECTION,
    'repeater_configurations': {
        'patterns': [],
        'default': {'passphrase': 'k', 'slot1_talkgroups': [8], 'slot2_talkgroups': [3120]},
    },
    'blacklist': {
        'patterns': [
            {'name': 'No apps', 'description': 'Radio endpoints only',
             'match': {'connection_types': ['app']}, 'reason': 'Non-radio endpoint'},
            {'name': 'Blocked Callsigns', 'description': 'Banned operators',
             'match': {'callsigns': ['BADACTOR*']}, 'reason': 'Network abuse'},
        ]
    },
}


def rptc(callsign=b'W1AW', software=b'', package=b''):
    """Build a 302-byte RPTC packet with the given identity fields, NUL padded."""
    pkt = bytearray(b'RPTC' + RADIO_ID + b' ' * 294)
    pkt[8:16] = callsign.ljust(8, b' ')
    pkt[222:262] = software.ljust(40, b'\x00')
    pkt[262:302] = package.ljust(40, b'\x00')
    return bytes(pkt)


class TestAppDetection(unittest.TestCase):

    def test_app_software_detected(self):
        self.assertEqual(detect_connection_type(b'PhoneApp 1.2.3', b'', _CONFIG), 'app')

    def test_app_package_detected(self):
        cfg = {'connection_type_detection': {'app_packages': ['someapp']}}
        self.assertEqual(detect_connection_type(b'', b'SomeApp_iOS', cfg), 'app')

    def test_app_wins_over_hotspot_package(self):
        """An app may report a hotspot-like package; the app software must still win."""
        self.assertEqual(detect_connection_type(b'phoneapp', b'MMDVM_HS_Hat', _CONFIG), 'app')

    def test_no_app_by_default(self):
        """Without configured app patterns nothing is classified as an app."""
        self.assertEqual(detect_connection_type(b'PhoneApp', b''), 'unknown')

    def test_config_patterns_are_case_insensitive(self):
        cfg = {'connection_type_detection': {'hotspot_packages': ['MyHotspot']}}
        self.assertEqual(detect_connection_type(b'', b'myhotspot_v2', cfg), 'hotspot')

    def test_nul_padded_generic_mmdvm_is_repeater(self):
        """Exact 'MMDVM' must survive NUL padding, as real RPTC fields carry it."""
        self.assertEqual(detect_connection_type(b'', b'MMDVM' + b'\x00' * 35), 'repeater')


class TestConnectionTypeBlacklistMatcher(unittest.TestCase):

    def setUp(self):
        self.matcher = RepeaterMatcher(copy.deepcopy(_CONFIG))

    def test_type_match_raises(self):
        with self.assertRaises(BlacklistError) as ctx:
            self.matcher.check_blacklist(312000, 'W1AW', 'app')
        self.assertEqual(ctx.exception.pattern_name, 'No apps')

    def test_other_type_passes(self):
        self.matcher.check_blacklist(312000, 'W1AW', 'hotspot')

    def test_type_unknown_at_auth_does_not_block(self):
        """At auth the type is not yet known; the ID-only path must not trip."""
        self.assertIsNotNone(self.matcher.get_repeater_config(312000, None))

    def test_invalid_type_rejected_at_load(self):
        cfg = copy.deepcopy(_CONFIG)
        cfg['blacklist']['patterns'][0]['match']['connection_types'] = ['apps']
        with self.assertRaises(InvalidPatternError):
            RepeaterMatcher(cfg)


class FakeTransport:
    def __init__(self):
        self.sent = []

    def sendto(self, data, addr=None):
        self.sent.append((data, addr))


class TestBlacklistAtConfig(unittest.TestCase):

    def setUp(self):
        self._saved_config = hblink_mod.CONFIG
        hblink_mod.CONFIG = _CONFIG
        self.hb = HBProtocol()
        self.hb.transport = FakeTransport()
        self.state = RepeaterState(repeater_id=RADIO_ID, ip=ADDR[0], port=ADDR[1])
        self.state.authenticated = True
        self.state.connection_state = 'config'
        self.hb._repeaters[RADIO_ID] = self.state

    def tearDown(self):
        hblink_mod.CONFIG = self._saved_config

    def last_sent(self):
        return self.hb.transport.sent[-1][0]

    def assert_refused(self):
        self.assertTrue(self.last_sent().startswith(MSTNAK))
        self.assertNotIn(RADIO_ID, self.hb._repeaters)
        self.assertFalse(self.state.connected)
        self.assertNotEqual(self.state.connection_state, 'connected')

    def test_app_refused(self):
        with self.assertLogs('hblink4.hblink', level='WARNING') as logs:
            self.hb._handle_config(rptc(software=b'PhoneApp'), ADDR)
        self.assert_refused()
        self.assertTrue(any("No apps" in line and 'PhoneApp' in line for line in logs.output))

    def test_blacklisted_callsign_refused_and_removed(self):
        """Previously the repeater was NAKed but left registered as connected."""
        self.hb._handle_config(rptc(callsign=b'BADACTOR'), ADDR)
        self.assert_refused()

    def test_radio_accepted(self):
        self.hb._handle_config(rptc(software=b'20240210_PS4', package=b'MMDVM_HS_Hat'), ADDR)
        self.assertTrue(self.last_sent().startswith(RPTACK))
        self.assertEqual(self.hb._repeaters[RADIO_ID].connection_state, 'connected')
        self.assertEqual(self.state.connection_type, 'hotspot')


if __name__ == '__main__':
    unittest.main()
