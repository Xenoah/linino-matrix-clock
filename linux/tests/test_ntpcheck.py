# -*- coding: utf-8 -*-
"""NTP checker tests (no network). Run: python -m unittest discover -s linux/tests"""
from __future__ import absolute_import, print_function
import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from matrixclock import ntpcheck  # noqa: E402


class FakeServer(threading.Thread):
    """Answers one SNTP request on localhost with a clock that is `skew` seconds ahead."""

    def __init__(self, skew, stratum=1, kiss=False):
        threading.Thread.__init__(self)
        self.daemon = True
        self.skew, self.stratum, self.kiss = skew, stratum, kiss
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(('127.0.0.1', 0))
        self.sock.settimeout(3)
        self.addr = self.sock.getsockname()

    def run(self):
        import time
        try:
            data, src = self.sock.recvfrom(512)
        except socket.timeout:
            return
        orig = struct.unpack('!Q', data[40:48])[0]
        now = ntpcheck.to_ntp(time.time() + self.skew)
        stratum = 0 if self.kiss else self.stratum
        reply = struct.pack('!BBbb', (0 << 6) | (4 << 3) | 4, stratum, 6, -20)
        reply += struct.pack('!II', 0, 0) + b'NICT'
        reply += struct.pack('!QQQQ', now, orig, now, now)
        self.sock.sendto(reply, src)
        self.sock.close()


class SntpTest(unittest.TestCase):
    def test_measures_offset(self):
        srv = FakeServer(skew=2.5)
        srv.start()
        res = ntpcheck.sntp_sample(srv.addr, timeout=2)
        self.assertAlmostEqual(res['offset'], 2.5, delta=0.05)
        self.assertTrue(0 <= res['delay'] < 0.5)
        self.assertEqual(res['stratum'], 1)

    def test_kiss_of_death_rejected(self):
        srv = FakeServer(skew=0, kiss=True)
        srv.start()
        self.assertRaises(ntpcheck.NtpError, ntpcheck.sntp_sample, srv.addr, 2)

    def test_timestamp_roundtrip(self):
        t = 1796529600.123456
        self.assertAlmostEqual(ntpcheck.from_ntp(ntpcheck.to_ntp(t)), t, places=5)


class CheckTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.cfg = dict(ntpcheck.DEFAULTS)
        self.cfg.update({'primary': ['127.0.0.2'], 'backup': ['127.0.0.1'], 'samples': 3,
                         'log': os.path.join(self.dir, 'ntp.log'),
                         'state': os.path.join(self.dir, 'ntp.json')})
        self.orig_sleep = ntpcheck.time.sleep
        ntpcheck.time.sleep = lambda s: None

    def tearDown(self):
        ntpcheck.time.sleep = self.orig_sleep
        shutil.rmtree(self.dir)

    def test_picks_lowest_delay_and_grades(self):
        samples = iter([{'offset': 0.030, 'delay': 0.040, 'stratum': 1, 'local': 1000.0},
                        {'offset': 0.004, 'delay': 0.010, 'stratum': 1, 'local': 1000.5},
                        {'offset': 0.020, 'delay': 0.030, 'stratum': 1, 'local': 1001.0}])
        res = ntpcheck.check(self.cfg, sample=lambda *a: next(samples))
        self.assertTrue(res['ok'])
        self.assertEqual((res['role'], res['offset_ms'], res['delay_ms'], res['grade']),
                         ('primary', 4.0, 10.0, 'excellent'))
        self.assertGreater(res['jitter_ms'], 0)

    def test_falls_back_to_backup(self):
        def sample(addr, timeout, clock):
            if self.cfg['primary'][0] == addr[0]:
                raise ntpcheck.NtpError('timeout')
            return {'offset': -0.120, 'delay': 0.02, 'stratum': 2, 'local': 2000.0}
        res = ntpcheck.check(self.cfg, sample=sample)
        self.assertEqual((res['role'], res['server'], res['grade']), ('backup', '127.0.0.1', 'fair'))
        self.assertTrue(any('timeout' in e for e in res['errors']))

    def test_all_fail(self):
        def sample(*a):
            raise ntpcheck.NtpError('timeout')
        res = ntpcheck.check(self.cfg, sample=sample)
        self.assertFalse(res['ok'])
        self.assertIn('FAILED', ntpcheck.format_line(res))

    def test_record_drift_log_and_summary(self):
        base = {'ok': True, 'role': 'primary', 'server': 'ntp.nict.jp', 'ip': '1.2.3.4',
                'stratum': 1, 'delay_ms': 10.0, 'jitter_ms': 0.5, 'samples': 4, 'errors': []}
        a = dict(base, time=10000.0, offset_ms=2.0, grade='excellent')
        b = dict(base, time=10600.0, offset_ms=-4.0, grade='excellent')   # lost 6 ms in 600 s
        ntpcheck.record(self.cfg, a)
        ntpcheck.record(self.cfg, b)
        self.assertAlmostEqual(b['drift_ppm'], 10.0)                      # local clock ran fast
        with open(self.cfg['log']) as f:
            lines = f.read().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn('drift +10.00 ppm', lines[1])
        s = ntpcheck.summarize(ntpcheck.load_state(self.cfg['state'])['history'])
        self.assertEqual((s['checks'], s['failed'], s['max_abs_ms'], s['grades']['excellent']), (2, 0, 4.0, 2))

    def test_grades(self):
        self.assertEqual([ntpcheck.grade(x) for x in (0.5, -10, 49, 199, -500)],
                         ['excellent', 'excellent', 'good', 'fair', 'poor'])


if __name__ == '__main__':
    unittest.main()
