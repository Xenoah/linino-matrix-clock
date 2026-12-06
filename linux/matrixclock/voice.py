# -*- coding: utf-8 -*-
"""Pre-recorded speech (VOICEVOX) assembled from short clips.

The clips are made once on a PC with tools/make_voice.py (VOICEVOX engine,
mu-law 11 kHz) and copied to the board; after that the clock speaks on its
own. Files: <dir>/index.json + <dir>/<name>.ul (raw mu-law).
"""
from __future__ import absolute_import, division
import io
import json
import os

GAP = 0.12                   # seconds of silence between clips


def _clips():
    c = {}
    for h in range(24):
        c['h%d' % h] = (u'午前%d時' % h) if h < 12 else (u'午後%d時' % (h - 12))
    c['noon'] = u'正午'
    for m in range(1, 60):
        c['m%d' % m] = u'%d分' % m
    for t in range(-15, 41):
        c['t%d' % t] = (u'マイナス%d度' % -t) if t < 0 else (u'%d度' % t)
    for p in range(0, 101, 10):
        c['p%d' % p] = u'%dパーセント' % p
    c.update({
        'oshirase': u'をお知らせします',
        'tadaima': u'ただいま',
        'choudo': u'ちょうど',
        'desu': u'です',
        'tenki': u'今日の天気は',
        'saikou': u'最高気温',
        'saitei': u'最低気温',
        'kousui': u'降水確率',
        'kion': u'今の気温は',
        'wx_clear': u'晴れ',
        'wx_partly': u'晴れ時々くもり',
        'wx_cloudy': u'くもり',
        'wx_fog': u'霧',
        'wx_drizzle': u'霧雨',
        'wx_rain': u'雨',
        'wx_snow': u'雪',
        'wx_showers': u'にわか雨',
        'wx_snowshowers': u'にわか雪',
        'wx_thunder': u'雷雨',
    })
    return c


CLIPS = _clips()             # name -> text spoken

WEATHER = (                  # Open-Meteo weather codes -> clip
    ((0, 1), 'wx_clear'), ((2,), 'wx_partly'), ((3,), 'wx_cloudy'), ((45, 48), 'wx_fog'),
    ((51, 53, 55, 56, 57), 'wx_drizzle'), ((61, 63, 65, 66, 67), 'wx_rain'), ((71, 73, 75, 77), 'wx_snow'),
    ((80, 81, 82), 'wx_showers'), ((85, 86), 'wx_snowshowers'), ((95, 96, 99), 'wx_thunder'),
)


def time_phrase(hour, minute=0):
    """'ただいま 午後3時 25分 です' / 'ただいま 午後3時 ちょうど です'"""
    return ['tadaima', 'h%d' % hour, ('m%d' % minute) if minute else 'choudo', 'desu']


def chime_phrase(hour):
    """'午後3時 をお知らせします' (noon: '正午 をお知らせします')"""
    return ['noon' if hour == 12 else 'h%d' % hour, 'oshirase']


def temp_clip(t):
    return 't%d' % max(-15, min(40, int(round(t))))


def weather_phrase(w):
    """'今日の天気は 晴れ / 最高気温 12度 / 最低気温 3度 / 降水確率 30パーセント です'"""
    out = []
    for codes, clip in WEATHER:
        if w.get('code') in codes:
            out += ['tenki', clip]
            break
    if w.get('temp') is not None:
        out += ['kion', temp_clip(w['temp'])]
    if w.get('max') is not None:
        out += ['saikou', temp_clip(w['max'])]
    if w.get('min') is not None:
        out += ['saitei', temp_clip(w['min'])]
    if w.get('rain') is not None:
        out += ['kousui', 'p%d' % (int(round(w['rain'] / 10.0)) * 10)]
    return out + ['desu'] if out else []


class Library(object):
    """The installed clips."""

    def __init__(self, path):
        self.path = path
        self.index = {}
        self.cache = {}
        try:
            with io.open(os.path.join(path, 'index.json'), encoding='utf-8') as f:
                self.index = json.load(f)
        except (IOError, OSError, ValueError):
            self.index = {}
        self.clips = self.index.get('clips', {})
        self.rate = self.index.get('rate', 11025)

    def available(self):
        return bool(self.clips)

    def info(self):
        return {'clips': len(self.clips), 'speaker': self.index.get('speaker'),
                'credit': self.index.get('credit'), 'made': self.index.get('made')}

    def clip(self, name):
        if name not in self.cache:
            with open(os.path.join(self.path, name + '.ul'), 'rb') as f:
                self.cache[name] = f.read()
            if len(self.cache) > 40:                   # keep memory small on the board
                self.cache.pop(next(iter(self.cache)))
        return self.cache[name]

    def build(self, names):
        """Concatenate clips (missing ones are skipped) with short gaps -> mu-law bytes."""
        gap = b'\xff' * int(self.rate * GAP)
        parts = [self.clip(n) for n in names if n in self.clips]
        return gap.join(parts)

    def seconds(self, names):
        n = [x for x in names if x in self.clips]
        return sum(self.clips[x]['ms'] for x in n) / 1000.0 + GAP * max(0, len(n) - 1)
