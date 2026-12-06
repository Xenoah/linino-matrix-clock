# -*- coding: utf-8 -*-
"""Network monitor and weather tests (no network). Run: python -m unittest discover -s linux/tests"""
from __future__ import absolute_import, print_function
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from matrixclock import netmon, weather  # noqa: E402
from matrixclock.app import ClockApp, load_config  # noqa: E402
from matrixclock.transport import NullTransport  # noqa: E402

BUSYBOX_PING = """PING 1.1.1.1 (1.1.1.1): 56 data bytes
64 bytes from 1.1.1.1: seq=0 ttl=57 time=42.340 ms

--- 1.1.1.1 ping statistics ---
3 packets transmitted, 2 packets received, 33% packet loss
round-trip min/avg/max = 42.340/46.827/51.314 ms
"""
WIRELESS = """Inter-| sta-|   Quality        |   Discarded packets               | Missed | WE
 face | tus | link level noise |  nwid  crypt   frag  retry   misc | beacon | 22
 wlan0: 0000   47.  -63.  -256        0      0      0      0    336        0
"""
ROUTE = """Iface	Destination	Gateway 	Flags	RefCnt	Use	Metric	Mask		MTU	Window	IRTT
wlan0	00000000	0100A8C0	0003	0	0	0	00000000	0	0	0
wlan0	0000A8C0	00000000	0001	0	0	0	00FFFFFF	0	0	0
"""
METEO = json.dumps({
    'current': {'temperature_2m': 19.3, 'relative_humidity_2m': 60, 'weather_code': 3, 'wind_speed_10m': 4.0},
    'daily': {'temperature_2m_max': [21.4], 'temperature_2m_min': [12.2], 'precipitation_probability_max': [30]},
})


class ParseTest(unittest.TestCase):
    def test_ping(self):
        self.assertEqual(netmon.parse_ping(BUSYBOX_PING), (1 - 2 / 3.0, 46.827))
        self.assertEqual(netmon.parse_ping('3 packets transmitted, 0 packets received, 100% packet loss'), (1.0, None))
        self.assertEqual(netmon.parse_ping('ping: bad address'), (1.0, None))

    def test_wireless_and_route(self):
        self.assertEqual(netmon.parse_wireless(WIRELESS), (47.0, -63.0))
        self.assertEqual(netmon.parse_wireless(WIRELESS, 'wlan1'), (None, None))
        self.assertEqual(netmon.parse_route(ROUTE, 'little'), '192.168.0.1')
        big = ROUTE.replace('0100A8C0', 'C0A80001')     # same route as printed on the big-endian AR9331
        self.assertEqual(netmon.parse_route(big, 'big'), '192.168.0.1')


class NetMonitorTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir)

    def test_down_after_two_failures_then_up(self):
        results = iter([1.0, 1.0, 1.0, 0.0])
        t = [1000.0]

        def probe():
            t[0] += 60
            loss = next(results)
            return {'time': t[0], 'gateway': '192.168.0.1', 'gw_loss': 0.0, 'gw_ms': 2.0,
                    'inet_loss': loss, 'inet_ms': None if loss else 40.0, 'target': '1.1.1.1',
                    'dns': not loss, 'quality': 47.0, 'signal': -63.0}
        events = []
        cfg = dict(netmon.DEFAULTS, log=os.path.join(self.dir, 'net.log'))
        cfg['online'] = None
        m = netmon.NetMonitor(cfg, on_change=lambda *a: events.append(a), probe=probe)
        m.online = True
        m.step()
        self.assertEqual(events, [])                 # one failure is not "down" yet
        m.step()
        self.assertEqual(events[-1][0], False)
        m.step()
        self.assertEqual(len(events), 1)             # still down, no repeat
        m.step()
        self.assertEqual((events[-1][0], events[-1][2]), (True, 120.0))
        with open(cfg['log']) as f:
            log = f.read()
        self.assertIn('DOWN', log)
        self.assertIn('UP', log)
        self.assertEqual(len(m.snapshot()['history']), 4)

    def test_clock_shows_alert(self):
        cfg = load_config(None)
        cfg['show_ip_on_boot'] = False
        cfg['transition'] = {'style': 'none', 'ms': 600}
        app = ClockApp(NullTransport(), cfg, lambda: 0.0)
        app.net_changed(False, {}, None)
        self.assertIn('net', app.alerts)
        self.assertEqual(app.queue, ['NET DOWN'])
        app.queue = []                               # skip the scroll, look at the clock screen
        self.assertTrue(app.render(0.2).buf[31] & 0x03)
        app.queue = []
        app.scroll = None
        app.net_changed(True, {}, 300.0)
        self.assertNotIn('net', app.alerts)
        self.assertEqual(app.queue, ['NET OK (down 5 min)'])


class WeatherTest(unittest.TestCase):
    def test_parse_and_text(self):
        w = weather.parse(METEO, now=100.0)
        self.assertEqual((w['temp'], w['text'], w['max'], w['rain']), (19.3, 'Cloudy', 21.4, 30))
        self.assertEqual(weather.short_text(w), '19' + chr(176) + 'C Cloudy 21/12 30%')

    def test_url(self):
        u = weather.build_url(dict(weather.DEFAULTS, latitude=43.06, longitude=141.35))
        self.assertTrue(u.startswith('http://api.open-meteo.com/v1/forecast?latitude=43.0600&longitude=141.3500'))

    def test_fetch_failure_keeps_old_data_until_max_age(self):
        calls = []

        def fetch(url):
            calls.append(url)
            if len(calls) > 1:
                raise IOError('offline')
            return METEO
        w = weather.Weather(dict(weather.DEFAULTS), fetch=fetch)
        w.refresh()
        w.refresh()
        self.assertIn('offline', w.error)
        t = w.data['time']
        self.assertIsNotNone(w.current(t + 3600))
        self.assertIsNone(w.current(t + 7201))

    def test_weather_follows_date_scroll(self):
        cfg = load_config(None)
        cfg['show_ip_on_boot'] = False
        cfg['transition'] = {'style': 'none', 'ms': 600}
        cfg['message_file'] = cfg['command_file'] = None
        t = time.mktime(time.strptime('2026-12-06 12:34:30', '%Y-%m-%d %H:%M:%S'))
        app = ClockApp(NullTransport(), cfg, lambda: t)
        app.weather = weather.Weather(dict(weather.DEFAULTS), fetch=lambda u: METEO)
        app.weather.refresh()
        app.weather.data['time'] = t
        app.schedule(t)
        self.assertEqual(app.queue, [time.strftime('%a %m/%d', time.localtime(t)) + '  19' + chr(176) + 'C Cloudy 21/12 30%'])
        app.render(t)
        self.assertTrue(any(app.render(t + 2).buf))


if __name__ == '__main__':
    unittest.main()
