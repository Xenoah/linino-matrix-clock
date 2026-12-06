# -*- coding: utf-8 -*-
"""Current weather from Open-Meteo over plain HTTP (the board's Python 2.7.3
cannot do modern TLS). Refreshed every 15 minutes; shown after the date scroll."""
from __future__ import absolute_import, division
import json
import threading
import time

try:
    from urllib2 import urlopen  # Python 2
except ImportError:              # Python 3
    from urllib.request import urlopen

DEFAULTS = {
    'enabled': True,
    'latitude': 35.68,             # Tokyo - change in the web UI or /etc/matrix-clock.json
    'longitude': 139.77,
    'name': 'Tokyo',
    'interval': 900,
    'max_age': 7200,               # forget data older than this
    'url': 'http://api.open-meteo.com/v1/forecast',
}

DEG = chr(176)                     # degree sign, has a glyph in font.FONT

CODES = (
    ((0,), 'Clear'), ((1,), 'Mostly clear'), ((2,), 'Partly cloudy'), ((3,), 'Cloudy'),
    ((45, 48), 'Fog'), ((51, 53, 55, 56, 57), 'Drizzle'), ((61, 63, 65, 66, 67), 'Rain'),
    ((71, 73, 75, 77), 'Snow'), ((80, 81, 82), 'Showers'), ((85, 86), 'Snow showers'),
    ((95, 96, 99), 'Thunder'),
)


def describe(code):
    for codes, name in CODES:
        if code in codes:
            return name
    return '?'


def build_url(cfg):
    return ('%s?latitude=%.4f&longitude=%.4f&timezone=auto&forecast_days=1'
            '&current=temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m'
            '&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max'
            % (cfg['url'], float(cfg['latitude']), float(cfg['longitude'])))


def parse(data, now=None):
    d = json.loads(data)
    cur, day = d['current'], d.get('daily', {})

    def first(key):
        v = day.get(key) or [None]
        return v[0]
    return {
        'time': now if now is not None else time.time(),
        'temp': cur['temperature_2m'], 'humidity': cur.get('relative_humidity_2m'),
        'code': cur.get('weather_code'), 'text': describe(cur.get('weather_code')),
        'wind': cur.get('wind_speed_10m'), 'max': first('temperature_2m_max'),
        'min': first('temperature_2m_min'), 'rain': first('precipitation_probability_max'),
    }


def short_text(w):
    """e.g. '19' + deg + 'C Cloudy 21/12 30%'"""
    s = '%d%sC %s' % (int(round(w['temp'])), DEG, w['text'])
    if w.get('max') is not None and w.get('min') is not None:
        s += ' %d/%d' % (int(round(w['max'])), int(round(w['min'])))
    if w.get('rain'):
        s += ' %d%%' % w['rain']
    return s


class Weather(threading.Thread):
    def __init__(self, cfg, fetch=None):
        threading.Thread.__init__(self)
        self.daemon = True
        self.cfg = cfg
        self.fetch = fetch or (lambda url: urlopen(url, timeout=15).read())
        self.data = None
        self.error = None
        self.wake = threading.Event()

    def refresh(self):
        try:
            raw = self.fetch(build_url(self.cfg))
            self.data = parse(raw.decode('utf-8') if isinstance(raw, bytes) else raw)
            self.error = None
        except Exception as e:
            self.error = '%s: %s' % (type(e).__name__, e)
        return self.data

    def current(self, now=None):
        now = time.time() if now is None else now
        if self.data and now - self.data['time'] <= self.cfg['max_age']:
            return self.data
        return None

    def run(self):
        time.sleep(10)
        while True:
            if self.cfg.get('enabled', True):
                self.refresh()
            self.wake.wait(self.cfg['interval'])
            self.wake.clear()


def config_from(app_cfg):
    cfg = dict(DEFAULTS)
    cfg.update((app_cfg or {}).get('weather', {}))
    return cfg
