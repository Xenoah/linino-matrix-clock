# -*- coding: utf-8 -*-
"""Countdown timer, pomodoro and daily alarms. Thread-safe: the web server calls in."""
from __future__ import absolute_import, division
import threading
import time

from .compat import ascii_only

DAYS = ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')


def parse_hm(s):
    h, m = str(s).split(':')
    h, m = int(h), int(m)
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError('bad time %r' % s)
    return h, m


def clean_alarm(a):
    """Validate an alarm dict from the web API / config."""
    h, m = parse_hm(a['time'])
    days = a.get('days') or list(DAYS)
    days = [d for d in DAYS if d in days]
    if not days:
        raise ValueError('no days')
    return {'time': '%02d:%02d' % (h, m), 'days': days, 'enabled': bool(a.get('enabled', True)),
            'label': ascii_only(a.get('label') or 'ALARM')[:24]}


class Timers(object):
    def __init__(self, cfg, clock=time.time):
        self.cfg = cfg                    # app config: uses 'alarms' and 'ring'
        self.now = clock
        self.lock = threading.Lock()
        self.mode = None                  # None | 'timer' | 'pomodoro'
        self.end = 0.0                    # end of the running countdown / pomodoro phase
        self.total = 0.0
        self.paused_left = None           # seconds left while paused
        self.label = ''
        self.phase = None                 # pomodoro: 'work' | 'break'
        self.pomo = None                  # {'work','break','long','every','done'}
        self.ringing = None               # {'kind','label','start','until'}
        self.fired = {}                   # alarm key -> 'YYYY-MM-DD HH:MM' already fired
        self.alarms = [clean_alarm(a) for a in cfg.get('alarms', [])]

    # ------------------------------------------------------------ commands
    def start_timer(self, seconds, label='TIMER'):
        seconds = int(seconds)
        if not 1 <= seconds <= 24 * 3600:
            raise ValueError('timer must be 1 s .. 24 h')
        with self.lock:
            now = self.now()
            self.mode, self.total, self.end = 'timer', float(seconds), now + seconds
            self.label, self.paused_left, self.ringing = ascii_only(label)[:24], None, None

    def start_pomodoro(self, work=25, brk=5, long_brk=15, every=4):
        work, brk, long_brk, every = int(work), int(brk), int(long_brk), int(every)
        if not (1 <= work <= 180 and 1 <= brk <= 60 and 1 <= long_brk <= 90 and 1 <= every <= 12):
            raise ValueError('bad pomodoro lengths')
        with self.lock:
            self.pomo = {'work': work, 'break': brk, 'long': long_brk, 'every': every, 'done': 0}
            self.mode, self.ringing, self.paused_left = 'pomodoro', None, None
            self._phase('work', self.now())

    def _phase(self, phase, now):
        self.phase = phase
        p = self.pomo
        minutes = p['work'] if phase == 'work' else (
            p['long'] if p['done'] and p['done'] % p['every'] == 0 else p['break'])
        self.total = minutes * 60.0
        self.end = now + self.total
        self.label = 'WORK' if phase == 'work' else 'BREAK'

    def pause(self):
        with self.lock:
            if self.mode and self.paused_left is None:
                self.paused_left = max(0.0, self.end - self.now())

    def resume(self):
        with self.lock:
            if self.mode and self.paused_left is not None:
                self.end = self.now() + self.paused_left
                self.paused_left = None

    def cancel(self):
        with self.lock:
            self.mode = self.phase = self.pomo = self.paused_left = None
            self.ringing = None

    def dismiss(self):
        with self.lock:
            self.ringing = None

    def snooze(self, minutes=5):
        with self.lock:
            if self.ringing:
                self.ringing = None
                self.mode, self.total = 'timer', minutes * 60.0
                self.end = self.now() + self.total
                self.label, self.paused_left = 'SNOOZE', None

    def set_alarms(self, alarms):
        cleaned = [clean_alarm(a) for a in alarms]
        with self.lock:
            self.alarms = cleaned
        return cleaned

    # ------------------------------------------------------------ clock tick
    def update(self, now=None):
        """Advance state; returns the kind of a ring that just started, else None."""
        now = self.now() if now is None else now
        ring = self.cfg.get('ring', {})
        with self.lock:
            started = None
            if self.ringing and now >= self.ringing['until']:
                self.ringing = None
            if self.mode and self.paused_left is None and now >= self.end:
                if self.mode == 'timer':
                    self.mode = None
                    started = self._ring('timer', self.label or 'TIMER', now, ring.get('timer', 20))
                else:
                    if self.phase == 'work':
                        self.pomo['done'] += 1
                    nxt = 'break' if self.phase == 'work' else 'work'
                    self._phase(nxt, now)
                    started = self._ring('pomodoro', self.label, now, ring.get('pomodoro', 4))
            lt = time.localtime(now)
            hm = '%02d:%02d' % (lt.tm_hour, lt.tm_min)
            day = DAYS[lt.tm_wday]
            stamp = time.strftime('%Y-%m-%d ', lt) + hm
            for i, a in enumerate(self.alarms):
                key = '%d %s' % (i, a['time'])
                if a['enabled'] and a['time'] == hm and day in a['days'] and self.fired.get(key) != stamp:
                    self.fired[key] = stamp
                    started = self._ring('alarm', a['label'], now, ring.get('alarm', 60))
            return started

    def _ring(self, kind, label, now, seconds):
        self.ringing = {'kind': kind, 'label': label, 'start': now, 'until': now + seconds}
        return kind

    # ------------------------------------------------------------ queries
    def remaining(self, now=None):
        now = self.now() if now is None else now
        if not self.mode:
            return None
        if self.paused_left is not None:
            return self.paused_left
        return max(0.0, self.end - now)

    def status(self, now=None):
        now = self.now() if now is None else now
        with self.lock:
            st = {'mode': self.mode, 'label': self.label, 'paused': self.paused_left is not None,
                  'remaining': self.remaining(now), 'total': self.total if self.mode else None,
                  'phase': self.phase, 'pomodoro': dict(self.pomo) if self.pomo else None,
                  'ringing': dict(self.ringing) if self.ringing else None,
                  'alarms': [dict(a) for a in self.alarms]}
        return st
