# -*- coding: utf-8 -*-
"""Clock renderer + main loop. Renders every frame on Linux and streams it to the MCU."""
from __future__ import absolute_import, division, print_function
import copy
import json
import os
import socket
import struct
import time

from . import protocol
from .canvas import Canvas
from .font import BIG3, BIG4, BIG_COLON, FONT

DEFAULTS = {
    'port': '/dev/ttyATH0',
    'baud': 230400,
    'width': 32,
    'fps': 30,
    'clock': {
        'hour24': True,
        'leading_zero': True,
        'colon': 'blink',            # blink | on
        'seconds': 'digits',         # digits = HH:MM:SS in full-height digits;
                                     # bar | dot | none = HH:MM + bottom-row seconds
        'roll_ms': 350,              # rolling-digit animation length, 0 = off
    },
    'date': {
        'enabled': True,
        'at_second': 30,             # scroll the date once a minute at this second
        'format': '%a %m/%d',
    },
    'scroll_speed': 28,              # pixels per second
    'show_ip_on_boot': True,
    'message_file': '/tmp/matrix-clock.msg',   # write text here to scroll it once
    'brightness': {
        'day': 6,
        'night': 0,
        'night_from': '22:00',
        'night_to': '07:00',
        'ldr': {'enabled': False, 'dark': 80, 'bright': 700},  # LDR divider on A0
    },
}


def merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        out[k] = merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def load_config(path):
    if path and os.path.exists(path):
        with open(path) as f:
            return merge(DEFAULTS, json.load(f))
    return merge(DEFAULTS, {})


def wlan_ip(ifname='wlan0'):
    try:
        import fcntl
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        packed = struct.pack('256s', ifname[:15].encode('ascii'))
        return socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x8915, packed)[20:24])
    except Exception:
        return None


def ease_out(p):
    return 1 - (1 - p) * (1 - p)


def hm_minutes(s):
    h, m = s.split(':')
    return int(h) * 60 + int(m)


class ClockApp(object):
    def __init__(self, transport, cfg, clock=time.time):
        self.t = transport
        self.cfg = cfg
        self.now = clock
        self.w = cfg['width']
        self.canvas = Canvas(self.w)
        self.digits = None          # digits currently shown
        self.rolls = {}             # position -> (old digit, new digit, start time)
        self.scroll = None          # (text, start time, width)
        self.queue = []             # pending scroll texts
        self.last_frame = None
        self.last_send = 0
        self.last_sync = 0
        self.last_ping = 0
        self.last_date_minute = None
        self.level = None
        self.ldr = None
        self.parser = protocol.ReplyParser()

    # ------------------------------------------------------------ rendering
    def hms(self):
        return self.cfg['clock']['seconds'] == 'digits'

    def digit_layout(self):
        """([(x, font, width) per digit], [colon x], colon bits, row clip)"""
        if self.hms():
            # [4][1][4] [1][:][1] [4][1][4] [1][:][1] [3][1][3] = 31 columns
            b = (self.w - 31) // 2
            xs = [(b, BIG4), (b + 5, BIG4), (b + 12, BIG4), (b + 17, BIG4), (b + 24, BIG3), (b + 28, BIG3)]
            return xs, [b + 10, b + 22], BIG_COLON, (0, 8)
        base = (self.w - 27) // 2
        xs = [(base, FONT), (base + 6, FONT), (base + 16, FONT), (base + 22, FONT)]
        clip = (0, 7) if self.cfg['clock']['seconds'] != 'none' else (0, 8)
        return xs, [base + 13], 0x14, clip

    def clock_digits(self, lt):
        c = self.cfg['clock']
        h = lt.tm_hour if c['hour24'] else (lt.tm_hour % 12 or 12)
        s = '%02d%02d' % (h, lt.tm_min)
        if self.hms():
            s += '%02d' % lt.tm_sec
        if not c['leading_zero'] and s[0] == '0':
            s = ' ' + s[1:]
        return s

    def render_clock(self, now, cv):
        c = self.cfg['clock']
        lt = time.localtime(now)
        frac = now - int(now)
        digits = self.clock_digits(lt)
        if self.digits is None or len(self.digits) != len(digits):
            self.digits = digits
            self.rolls = {}
        roll_s = c['roll_ms'] / 1000.0
        for i in range(len(digits)):
            if digits[i] != self.digits[i] and roll_s > 0:
                self.rolls[i] = (self.digits[i], digits[i], now)
        self.digits = digits
        xs, colons, colon_bits, clip = self.digit_layout()
        for i, (x, font) in enumerate(xs):
            r = self.rolls.get(i)
            if r and now - r[2] < roll_s:
                off = int(round(ease_out((now - r[2]) / roll_s) * 8))
                cv.draw_glyph(x, font[r[0]], -off, clip)
                cv.draw_glyph(x, font[r[1]], 8 - off, clip)
            else:
                self.rolls.pop(i, None)
                cv.draw_glyph(x, font[digits[i]], 0, clip)
        if c['colon'] == 'on' or frac < 0.5:
            for x in colons:
                cv.blit_column(x, colon_bits, 0, clip)
        sec = lt.tm_sec + frac
        if c['seconds'] == 'bar':
            cv.hline(0, int(sec * self.w / 60.0), 7)
        elif c['seconds'] == 'dot':
            cv.set(int(sec * self.w / 60.0) % self.w, 7)

    def render_scroll(self, now, cv):
        text, start, width = self.scroll
        x = self.w - int((now - start) * self.cfg['scroll_speed'])
        if x + width < 0:
            self.scroll = None
            return False
        cv.draw_text(x, text)
        return True

    def render(self, now):
        cv = self.canvas
        cv.clear()
        if self.scroll is None and self.queue:
            text = self.queue.pop(0)
            self.scroll = (text, now, Canvas.text_width(text))
        if self.scroll is not None and self.render_scroll(now, cv):
            return cv
        cv.clear()
        self.render_clock(now, cv)
        return cv

    # ------------------------------------------------------------ scheduling
    def schedule(self, now):
        lt = time.localtime(now)
        d = self.cfg['date']
        minute_key = (lt.tm_yday, lt.tm_hour, lt.tm_min)
        if d['enabled'] and lt.tm_sec == d['at_second'] and self.last_date_minute != minute_key:
            self.last_date_minute = minute_key
            self.queue.append(time.strftime(d['format'], lt))
        mf = self.cfg.get('message_file')
        if mf and os.path.exists(mf):
            try:
                with open(mf) as f:
                    text = f.read().strip()
                os.remove(mf)
                if text:
                    self.queue.append(text)
            except (IOError, OSError):
                pass

    def target_brightness(self, now):
        b = self.cfg['brightness']
        if b['ldr']['enabled'] and self.ldr is not None:
            lo, hi = b['ldr']['dark'], b['ldr']['bright']
            p = 0.0 if hi == lo else min(1.0, max(0.0, (self.ldr - lo) / float(hi - lo)))
            return int(round(b['night'] + p * (b['day'] - b['night'])))
        lt = time.localtime(now)
        m = lt.tm_hour * 60 + lt.tm_min
        a, z = hm_minutes(b['night_from']), hm_minutes(b['night_to'])
        night = (a <= m or m < z) if a > z else (a <= m < z)
        return b['night'] if night else b['day']

    # ------------------------------------------------------------ I/O
    def poll_replies(self):
        for cmd, payload in self.parser.feed(self.t.read() or b''):
            if cmd == protocol.CMD_STATUS:
                st = protocol.parse_status(payload)
                if st:
                    self.ldr = st['ldr']

    def tick(self):
        now = self.now()
        self.schedule(now)
        frame = self.render(now).to_bytes()
        out = b''
        if now - self.last_sync > 60:
            lt = time.localtime(now)
            out += protocol.time_sync(lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec)
            self.last_sync = now
        level = self.target_brightness(now)
        if level != self.level:
            out += protocol.brightness(level)
            self.level = level
        if frame != self.last_frame or now - self.last_send > 1.0:
            out += protocol.frame(frame)
            self.last_frame = frame
            self.last_send = now
        if self.cfg['brightness']['ldr']['enabled'] and now - self.last_ping > 2:
            out += protocol.ping()
            self.last_ping = now
        if out:
            self.t.write(out)
        self.poll_replies()

    def run(self, duration=None):
        if self.cfg.get('show_ip_on_boot'):
            ip = wlan_ip()
            if ip:
                self.queue.append(ip)
        period = 1.0 / self.cfg['fps']
        start = time.time()
        while duration is None or time.time() - start < duration:
            t0 = time.time()
            self.tick()
            time.sleep(max(0.0, period - (time.time() - t0)))
