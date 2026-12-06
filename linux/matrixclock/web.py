# -*- coding: utf-8 -*-
"""Web UI + JSON API on port 8080 (Python 2.7 / 3 standard library only).

  GET  /                      web UI (www/index.html)
  GET  /api/status            everything the UI shows, in one call
  GET  /api/frame             current display frame (hex, 1 byte per column)
  GET  /api/ntp               NTP check history + 24 h summary
  GET  /api/net               network monitor history + events
  GET  /api/settings          editable settings (flat "a.b" keys)
  POST /api/settings          {"clock.seconds": "bar", ...} -> applied and saved
  POST /api/cmd               {"cmd": "timer", "args": {"seconds": 300}}
  GET|POST /api/msg?text=...  scroll a message (handy for curl)
  GET  /api/geocode?q=...     place search for the weather location

Set web.token in the config to require ?token=... or an X-Token header.
"""
from __future__ import absolute_import, division
import binascii
import json
import os
import threading
import time

try:  # Python 2
    from BaseHTTPServer import BaseHTTPRequestHandler, HTTPServer
    from SocketServer import ThreadingMixIn
    from urllib import quote
    from urllib2 import urlopen
    from urlparse import parse_qs, urlparse
except ImportError:  # Python 3
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from socketserver import ThreadingMixIn
    from urllib.parse import parse_qs, quote, urlparse
    from urllib.request import urlopen

from . import __version__, ntpcheck
from .compat import to_text
from .timers import parse_hm
from .transitions import NAMES as EFFECT_NAMES

DEFAULTS = {'enabled': True, 'port': 8080, 'token': ''}
GEOCODE_URL = 'http://geocoding-api.open-meteo.com/v1/search'
WWW = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'www')


def _bool(v):
    if isinstance(v, bool):
        return v
    if str(v).lower() in ('1', 'true', 'on', 'yes'):
        return True
    if str(v).lower() in ('0', 'false', 'off', 'no'):
        return False
    raise ValueError('not a boolean: %r' % v)


def _int(lo, hi):
    def f(v):
        v = int(v)
        if not lo <= v <= hi:
            raise ValueError('%d not in %d..%d' % (v, lo, hi))
        return v
    return f


def _float(lo, hi):
    def f(v):
        v = float(v)
        if not lo <= v <= hi:
            raise ValueError('%s not in %s..%s' % (v, lo, hi))
        return v
    return f


def _choice(*opts):
    def f(v):
        if v not in opts:
            raise ValueError('%r not in %r' % (v, opts))
        return v
    return f


def _str(n):
    def f(v):
        v = to_text(v).strip()
        if not v or len(v) > n:
            raise ValueError('text must be 1..%d chars' % n)
        return v
    return f


def _hm(v):
    h, m = parse_hm(v)
    return '%02d:%02d' % (h, m)


def _manual(v):
    return None if v in (None, '', 'null', 'auto') else _int(0, 15)(v)


# editable settings: flat key -> validator
SETTINGS = {
    'clock.seconds': _choice('digits', 'bar', 'dot', 'none'),
    'clock.colon': _choice('blink', 'on'),
    'clock.hour24': _bool,
    'clock.leading_zero': _bool,
    'clock.roll_ms': _int(0, 1000),
    'date.enabled': _bool,
    'date.format': _str(32),
    'scroll_speed': _int(5, 80),
    'brightness.day': _int(0, 15),
    'brightness.night': _int(0, 15),
    'brightness.night_from': _hm,
    'brightness.night_to': _hm,
    'brightness.manual': _manual,
    'brightness.ldr.enabled': _bool,
    'transition.style': _choice('random', 'none', *EFFECT_NAMES),
    'transition.ms': _int(100, 3000),
    'engine.mode': _choice('auto', 'off'),
    'engine.gray': _bool,
    'engine.fade_in': _int(0, 2000),
    'engine.fade_out': _int(0, 2000),
    'engine.slot_us': _int(600, 4000),
    'engine.scroll_subpixel': _bool,
    'chime.enabled': _bool,
    'chime.sound': _choice('pips', 'single', 'none'),
    'chime.visual': _bool,
    'chime.half_hour': _bool,
    'chime.voice': _bool,
    'speaker.enabled': _bool,
    'speaker.volume': _int(0, 100),
    'chime.quiet_from': _hm,
    'chime.quiet_to': _hm,
    'buzzer.enabled': _bool,
    'buzzer.hz': _int(100, 8000),
    'weather.enabled': _bool,
    'weather.latitude': _float(-90, 90),
    'weather.longitude': _float(-180, 180),
    'weather.name': _str(40),
}


def get_path(d, key):
    for k in key.split('.'):
        if not isinstance(d, dict) or k not in d:
            return None
        d = d[k]
    return d


def set_path(d, key, value):
    ks = key.split('.')
    for k in ks[:-1]:
        d = d.setdefault(k, {})
    d[ks[-1]] = value


def tail(path, n):
    try:
        with open(path) as f:
            return f.read().splitlines()[-n:]
    except (IOError, OSError):
        return []


class Api(object):
    """The logic behind the HTTP routes - kept separate so tests can call it directly."""

    def __init__(self, app, cfg_path=None, ntp_cfg=None):
        self.app = app
        self.cfg_path = cfg_path
        self.ntp_cfg = ntp_cfg or ntpcheck.config_from(app.cfg)
        self.save_lock = threading.Lock()
        self.started = time.time()

    # ---------------------------------------------------------------- reads
    def frame(self):
        f = self.app.last_frame or b''
        return {'frame': binascii.hexlify(bytes(f)).decode('ascii'), 'width': self.app.w}

    def settings(self):
        out = {}
        for key in SETTINGS:
            src = self.app.cfg
            if key.startswith('weather.') and self.app.weather is not None:
                src = {'weather': self.app.weather.cfg}
            out[key] = get_path(src, key)
        if out.get('weather.latitude') is None:
            from .weather import DEFAULTS as W
            for k in ('enabled', 'latitude', 'longitude', 'name'):
                out['weather.' + k] = W[k]
        out['alarms'] = self.app.timers.status()['alarms']
        return out

    def ntp(self, limit=None):
        hist = ntpcheck.load_state(self.ntp_cfg['state']).get('history', [])
        rows = [[round(h['time'], 1), h.get('offset_ms'), h.get('delay_ms'), h.get('jitter_ms'),
                 h.get('grade'), h.get('server'), h.get('role'), h.get('drift_ppm')] if h.get('ok')
                else [round(h['time'], 1), None, None, None, 'failed', None, None, None] for h in hist]
        if limit:
            rows = rows[-limit:]
        return {'columns': ['time', 'offset_ms', 'delay_ms', 'jitter_ms', 'grade', 'server', 'role', 'drift_ppm'],
                'rows': rows, 'summary_24h': ntpcheck.summarize(hist, time.time() - 86400),
                'summary_all': ntpcheck.summarize(hist), 'interval': self.ntp_cfg['interval']}

    def net(self, limit=None):
        nm = self.app.netmon
        if nm is None:
            return {'enabled': False}
        snap = nm.snapshot()
        rows = [[round(h['time'], 1), h.get('gw_ms'), h.get('inet_ms'), h.get('inet_loss'),
                 h.get('signal'), h.get('dns')] for h in snap['history']]
        if limit:
            rows = rows[-limit:]
        return {'enabled': True, 'online': snap['online'], 'down_since': snap['down_since'],
                'latest': snap['latest'], 'columns': ['time', 'gw_ms', 'inet_ms', 'inet_loss', 'signal', 'dns'],
                'rows': rows, 'events': tail(nm.cfg['log'], 20)}

    def status(self):
        a = self.app
        now = time.time()
        w = a.weather.current(now) if a.weather else None
        ntp = ntpcheck.load_state(self.ntp_cfg['state']).get('history', [])
        net = a.netmon.snapshot() if a.netmon else None
        return {
            'version': __version__, 'time': now,
            'local': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now)),
            'uptime': now - self.started, 'brightness': a.level, 'alerts': sorted(a.alerts),
            'timers': a.timers.status(now), 'mcu': a.mcu, 'engine': a.engine_was,
            'speaker': {'ready': a.audio_ok(), 'speaking': a.player.busy(), 'voice': a.voice.info()},
            'weather': w, 'weather_error': a.weather.error if a.weather else None,
            'weather_place': a.weather.cfg.get('name') if a.weather else None,
            'ntp': ntp[-1] if ntp else None, 'ntp_24h': ntpcheck.summarize(ntp, now - 86400),
            'net': {'online': net['online'], 'latest': net['latest']} if net else None,
            'ntp_server': self.ntp_server_status(),
        }

    def ntp_server_status(self):
        """Is busybox ntpd serving time to the LAN (-l)?"""
        try:
            for pid in os.listdir('/proc'):
                if pid.isdigit():
                    try:
                        with open('/proc/%s/cmdline' % pid) as f:
                            cmd = f.read().split('\0')
                    except (IOError, OSError):
                        continue
                    if cmd and cmd[0].endswith('ntpd'):
                        return {'running': True, 'serving': '-l' in cmd,
                                'peers': [cmd[i + 1] for i, c in enumerate(cmd[:-1]) if c == '-p']}
        except OSError:
            pass
        return {'running': False, 'serving': False, 'peers': []}

    # ---------------------------------------------------------------- writes
    def update_settings(self, changes):
        clean = {}
        for key, value in changes.items():
            if key == 'alarms':
                continue
            if key not in SETTINGS:
                raise ValueError('unknown setting %r' % key)
            clean[key] = SETTINGS[key](value)
        alarms = None
        if 'alarms' in changes:
            alarms = self.app.timers.set_alarms(changes['alarms'])
            self.app.cfg['alarms'] = alarms
        for key, value in clean.items():
            set_path(self.app.cfg, key, value)
            if key.startswith('weather.') and self.app.weather is not None:
                self.app.weather.cfg[key.split('.', 1)[1]] = value
        if self.app.weather is not None and any(k.startswith('weather.') for k in clean):
            self.app.weather.data = None
            self.app.weather.wake.set()          # fetch for the new place now
        if 'clock.seconds' in clean:
            self.app.digits = None
        self.save(clean, alarms)
        return self.settings()

    def save(self, clean, alarms):
        """Merge the changed keys into the JSON config file (other keys are kept)."""
        if not self.cfg_path or not os.path.exists(os.path.dirname(os.path.abspath(self.cfg_path))):
            return
        with self.save_lock:
            try:
                with open(self.cfg_path) as f:
                    data = json.load(f)
            except (IOError, OSError, ValueError):
                data = {}
            for key, value in clean.items():
                set_path(data, key, value)
            if alarms is not None:
                data['alarms'] = alarms
            tmp = self.cfg_path + '.tmp'
            with open(tmp, 'w') as f:
                json.dump(data, f, indent=2, sort_keys=True)
                f.write('\n')
            if os.name == 'nt' and os.path.exists(self.cfg_path):
                os.remove(self.cfg_path)
            os.rename(tmp, self.cfg_path)

    def geocode(self, query, fetch=None):
        """Place search for the weather location (Open-Meteo geocoding over HTTP)."""
        q = to_text(query).strip()
        if not q or len(q) > 60:
            raise ValueError('search text must be 1..60 chars')
        url = '%s?name=%s&count=10&language=ja&format=json' % (GEOCODE_URL, quote(q.encode('utf-8')))
        raw = (fetch or (lambda u: urlopen(u, timeout=10).read()))(url)
        data = json.loads(raw.decode('utf-8') if isinstance(raw, bytes) else raw)
        out = []
        for r in data.get('results') or []:
            out.append({'name': r.get('name'), 'admin1': r.get('admin1'), 'admin2': r.get('admin2'),
                        'country': r.get('country'), 'country_code': r.get('country_code'),
                        'latitude': r.get('latitude'), 'longitude': r.get('longitude'),
                        'population': r.get('population')})
        return {'results': out}

    def command(self, body):
        return self.app.command(body.get('cmd'), body.get('args') or {})


class Handler(BaseHTTPRequestHandler):
    api = None
    token = ''
    server_version = 'LininoMatrixClock'

    def log_message(self, *args):
        pass

    def send_json(self, obj, code=200):
        data = json.dumps(obj).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(data)

    def authorized(self, query):
        if not self.token:
            return True
        return self.headers.get('X-Token') == self.token or query.get('token', [''])[0] == self.token

    def body(self):
        n = int(self.headers.get('Content-Length') or 0)
        if not n:
            return {}
        if n > 65536:
            raise ValueError('request too large')
        raw = self.rfile.read(n)
        return json.loads(raw.decode('utf-8'))

    def route(self, method):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        path = u.path.rstrip('/') or '/'
        if path in ('/', '/index.html'):
            return self.send_file(os.path.join(WWW, 'index.html'), 'text/html; charset=utf-8')
        if not path.startswith('/api/'):
            return self.send_json({'error': 'not found'}, 404)
        if not self.authorized(q):
            return self.send_json({'error': 'token required'}, 401)
        api = self.api
        if method == 'GET':
            simple = {'/api/status': api.status, '/api/frame': api.frame, '/api/settings': api.settings}
            if path in simple:
                return self.send_json(simple[path]())
            if path == '/api/ntp':
                return self.send_json(api.ntp(int(q.get('limit', ['0'])[0]) or None))
            if path == '/api/net':
                return self.send_json(api.net(int(q.get('limit', ['0'])[0]) or None))
            if path == '/api/geocode':
                return self.send_json(api.geocode(q.get('q', [''])[0]))
        if path == '/api/msg':
            text = q.get('text', [''])[0] or (self.body().get('text', '') if method == 'POST' else '')
            return self.send_json(api.app.command('msg', {'text': text}))
        if method == 'POST':
            if path == '/api/settings':
                return self.send_json(api.update_settings(self.body()))
            if path == '/api/cmd':
                return self.send_json(api.command(self.body()))
        return self.send_json({'error': 'not found'}, 404)

    def send_file(self, path, ctype):
        try:
            with open(path, 'rb') as f:
                data = f.read()
        except (IOError, OSError):
            return self.send_json({'error': 'missing %s' % path}, 500)
        self.send_response(200)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_method(self, method):
        try:
            self.route(method)
        except (ValueError, KeyError, TypeError) as e:
            self.send_json({'error': str(e)}, 400)
        except Exception as e:  # keep serving
            self.send_json({'error': '%s: %s' % (type(e).__name__, e)}, 500)

    def do_GET(self):
        self.handle_method('GET')

    def do_POST(self):
        self.handle_method('POST')


class Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start(api, cfg):
    class BoundHandler(Handler):    # a plain subclass: Python 2's handler is a classic class
        pass
    BoundHandler.api = api
    BoundHandler.token = cfg.get('token') or ''
    srv = Server(('', int(cfg['port'])), BoundHandler)
    th = threading.Thread(target=srv.serve_forever)
    th.daemon = True
    th.start()
    return srv


def config_from(app_cfg):
    cfg = dict(DEFAULTS)
    cfg.update((app_cfg or {}).get('web', {}))
    return cfg
