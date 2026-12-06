# -*- coding: utf-8 -*-
"""Web API tests: logic and a real HTTP round trip on localhost."""
from __future__ import absolute_import, print_function
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from matrixclock import web  # noqa: E402
from matrixclock.app import ClockApp, load_config  # noqa: E402
from matrixclock.transport import NullTransport  # noqa: E402

try:
    from urllib2 import Request, urlopen, HTTPError
except ImportError:
    from urllib.request import Request, urlopen
    from urllib.error import HTTPError


def make(dirpath):
    cfg_path = os.path.join(dirpath, 'matrix-clock.json')
    with open(cfg_path, 'w') as f:
        json.dump({'port': '/dev/ttyATH0', 'clock': {'seconds': 'digits'}}, f)
    cfg = load_config(cfg_path)
    cfg['show_ip_on_boot'] = False
    cfg['transition'] = {'style': 'none', 'ms': 600}
    cfg['message_file'] = cfg['command_file'] = None
    app = ClockApp(NullTransport(), cfg, lambda: 1000.0)
    ntp = {'state': os.path.join(dirpath, 'ntp.json'), 'interval': 600}
    return web.Api(app, cfg_path, ntp), cfg_path


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.api, self.path = make(self.dir)

    def tearDown(self):
        shutil.rmtree(self.dir)

    def test_settings_roundtrip_and_persist(self):
        s = self.api.update_settings({'clock.seconds': 'bar', 'brightness.day': 9, 'brightness.manual': None,
                                      'weather.latitude': 43.06, 'buzzer.enabled': 'true'})
        self.assertEqual((s['clock.seconds'], s['brightness.day'], s['buzzer.enabled']), ('bar', 9, True))
        self.assertEqual(self.api.app.cfg['clock']['seconds'], 'bar')
        with open(self.path) as f:
            saved = json.load(f)
        self.assertEqual(saved['port'], '/dev/ttyATH0')          # untouched keys survive
        self.assertEqual(saved['brightness']['day'], 9)
        self.assertEqual(saved['weather']['latitude'], 43.06)

    def test_settings_validation(self):
        for bad in ({'clock.seconds': 'huge'}, {'brightness.day': 99}, {'nope': 1},
                    {'brightness.night_from': '25:00'}, {'alarms': [{'time': 'x'}]}):
            self.assertRaises((ValueError, KeyError), self.api.update_settings, bad)

    def test_alarms_saved(self):
        s = self.api.update_settings({'alarms': [{'time': '6:30', 'days': ['sat', 'sun'], 'label': 'WEEKEND'}]})
        self.assertEqual(s['alarms'][0]['time'], '06:30')
        with open(self.path) as f:
            self.assertEqual(json.load(f)['alarms'][0]['days'], ['sat', 'sun'])

    def test_geocode_and_japanese_place_name(self):
        seen = []

        def fetch(url):
            seen.append(url)
            return json.dumps({'results': [{'name': u'相模原', 'admin1': u'神奈川県',
                                            'admin2': u'相模原市', 'country_code': 'JP',
                                            'latitude': 35.567, 'longitude': 139.241}]})
        res = self.api.geocode(u'相模原', fetch=fetch)['results']
        self.assertIn('name=%E7%9B%B8%E6%A8%A1%E5%8E%9F', seen[0])
        self.assertEqual(res[0]['latitude'], 35.567)
        s = self.api.update_settings({'weather.name': u'相模原市', 'weather.latitude': 35.567,
                                      'weather.longitude': 139.241})
        self.assertEqual(s['weather.name'], u'相模原市')
        with open(self.path) as f:
            self.assertEqual(json.load(f)['weather']['name'], u'相模原市')
        self.assertRaises(ValueError, self.api.geocode, '  ')

    def test_non_ascii_message_and_label(self):
        self.assertEqual(self.api.app.command('msg', {'text': u'HI あ 20°C'})['queued'], 'HI ? 20' + chr(176) + 'C')
        st = self.api.app.command('timer', {'seconds': 10, 'label': u'お茶'})
        self.assertEqual(st['label'], '??')

    def test_status_and_frame(self):
        self.api.app.tick()
        st = self.api.status()
        self.assertIn('version', st)
        self.assertEqual(len(self.api.frame()['frame']), 64)
        self.assertEqual(self.api.ntp()['rows'], [])
        self.assertEqual(self.api.net(), {'enabled': False})


class HttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.api, _ = make(cls.dir)
        cls.srv = web.start(cls.api, {'port': 0, 'token': 'secret'})
        cls.base = 'http://127.0.0.1:%d' % cls.srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        shutil.rmtree(cls.dir)

    def call(self, path, body=None, token='secret'):
        req = Request(self.base + path, data=None if body is None else json.dumps(body).encode('utf-8'),
                      headers={'Content-Type': 'application/json', 'X-Token': token})
        return json.loads(urlopen(req, timeout=5).read().decode('utf-8'))

    def test_index_served(self):
        html = urlopen(self.base + '/', timeout=5).read().decode('utf-8')
        self.assertIn('Linino Matrix Clock', html)

    def test_token_required(self):
        try:
            self.call('/api/status', token='wrong')
            self.fail('expected 401')
        except HTTPError as e:
            self.assertEqual(e.code, 401)

    def test_msg_via_query_and_cmd(self):
        self.assertEqual(self.call('/api/msg?text=HELLO')['queued'], 'HELLO')
        st = self.call('/api/cmd', {'cmd': 'timer', 'args': {'seconds': 90}})
        self.assertEqual(st['mode'], 'timer')
        self.call('/api/cmd', {'cmd': 'cancel'})

    def test_bad_request_is_400(self):
        try:
            self.call('/api/settings', {'clock.seconds': 'huge'})
            self.fail('expected 400')
        except HTTPError as e:
            self.assertEqual(e.code, 400)


if __name__ == '__main__':
    unittest.main()
