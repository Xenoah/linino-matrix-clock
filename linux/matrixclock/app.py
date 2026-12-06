# -*- coding: utf-8 -*-
"""Clock renderer + main loop.

Linux composes every screen. With firmware v3+ (the MCU rendering engine) it
sends content only when it changes and lets the MCU animate transitions, digit
rolls, fades and scrolling at ~140 fps in grayscale; with older firmware it
renders the animations itself and streams 1-bit frames at `fps`."""
from __future__ import absolute_import, division, print_function
import copy
import json
import math
import os
import socket
import struct
import threading
import time

from . import audio, chime, protocol, voice
from .canvas import Canvas
from .compat import ascii_only
from .font import BIG3, BIG4, BIG_COLON, FONT
from .timers import Timers
from . import transitions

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
    'command_file': '/tmp/matrix-clock.cmd',   # one command per line, see ClockApp.text_command
    'brightness': {
        'day': 6,
        'night': 0,
        'night_from': '22:00',
        'night_to': '07:00',
        'ldr': {'enabled': False, 'dark': 80, 'bright': 700},  # LDR divider on A0
        'manual': None,              # 0-15 overrides schedule / LDR (set from the web UI)
    },
    'alarms': [],                    # [{"time": "07:30", "days": ["mon", ...], "enabled": true, "label": "ALARM"}]
    'ring': {'alarm': 60, 'timer': 20, 'pomodoro': 4},   # seconds the display flashes
    'buzzer': {'enabled': False, 'hz': 2000},           # piezo on the MCU (MC_BUZZER_PIN, D5)
    'speaker': {                     # amp + speaker on D6 (firmware v4+): tones and recorded speech
        'enabled': False,
        'volume': 70,                # 0-100
        'voice_dir': None,           # clips from tools/make_voice.py; default <install dir>/voice
    },
    'chime': dict(chime.DEFAULTS),   # hourly time signal (時報), see chime.py
    'transition': {'style': 'random', 'ms': 600},      # random | none | fade | gravity | crt | scan | ...
    'engine': {                      # MCU rendering engine (firmware v3+)
        'mode': 'auto',              # auto = use it when the firmware has it, off = Linux animates (1-bit)
        'gray': True,                # 8-level grayscale (bit planes)
        'fade_in': 40,               # ms for a pixel to light fully
        'fade_out': 160,             # ms for a pixel to go dark (afterglow)
        'slot_us': 1000,             # bit-plane base slot; one cycle = 7 slots
        'scroll_subpixel': False,    # blend scrolling text between pixels (softer, but blurrier)
        'linux_fps': 10,             # Linux loop rate while the MCU animates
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
        self.timers = Timers(cfg, clock)
        self.alerts = set()         # e.g. {'net'} -> status dot in the top-right corner
        self.mcu = None             # last STATUS reply from the MCU
        self.weather = None         # weather.Weather thread (optional)
        self.netmon = None          # netmon.NetMonitor thread (optional)
        self.beep_slot = None
        self.lock = threading.Lock()
        self.screen = None          # id of the screen on the panel ('clock', 'timer', 'scroll:..', 'ring:..')
        self.shown = bytearray(self.w)   # what the panel showed last frame (transition source)
        self.trans = None           # {'name', 'from', 'start', 'ms'}
        self.last_effect = None
        self.pending_fx = None      # (effect, ms, rows, cols): transition for the MCU to run next
        self.roll_req = None        # (cols, rows) of clock digits that changed this frame
        self.sent_frame = None      # last content sent to the MCU
        self.scroll_sent = None     # start time of the scroll whose window was sent
        self.fx_sent = None
        self.fx_time = 0
        self.engine_was = False
        self.chime_events = []      # [(time, 'pip' | 'hour' | 'half')], sorted
        self.chime_second = None    # last whole second checked for the time signal
        self.flash_until = 0        # seconds blink (time-signal pip) until this time
        self.wlock = threading.Lock()   # the audio thread writes too
        sp = cfg.get('speaker') or {}
        self.voice = voice.Library(sp.get('voice_dir') or os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'voice'))
        if getattr(transport, 'path', None):        # the board's tty: stream from a separate process
            self.player = audio.ProcPlayer(transport.path, start=bool(sp.get('enabled')))
        else:
            self.player = audio.Player(self.send)
        transitions.warm_up()

    def send(self, data):
        if data:
            with self.wlock:
                self.t.write(data)

    def command(self, cmd, args=None):
        """Run a control command (from the web API or the command file). Returns a result dict."""
        a = args or {}
        tm = self.timers
        if cmd == 'msg':
            return {'queued': self.message(a.get('text', ''))}
        if cmd == 'timer':
            tm.start_timer(a.get('seconds', 0), a.get('label') or 'TIMER')
        elif cmd == 'pomodoro':
            tm.start_pomodoro(a.get('work', 25), a.get('break', 5), a.get('long', 15), a.get('every', 4))
        elif cmd in ('pause', 'resume', 'cancel', 'dismiss'):
            getattr(tm, cmd)()
        elif cmd == 'snooze':
            tm.snooze(int(a.get('minutes', 5)))
        elif cmd == 'chime':                     # play the time signal now (test)
            now = self.now()
            lead = 0.0
            if self.voice_ok():                  # announce the nearest hour first
                names = voice.chime_phrase(time.localtime(now + 1800).tm_hour)
                self.speak(names)
                lead = self.voice.seconds(names) + 0.6
            self.chime_events = chime.sequence(now + lead)
        elif cmd == 'beep':
            self.send(self.beep(a.get('hz', self.cfg['buzzer']['hz']), a.get('ms', 300)) or b'')
        elif cmd == 'say':
            what = a.get('what', 'time')
            names = self.say_names(what)
            if not self.audio_ok():
                raise ValueError('speaker off or firmware < v%d' % protocol.AUDIO_FW)
            if not self.voice.available():
                raise ValueError('no voice clips installed (tools/make_voice.py)')
            if not names:
                raise ValueError('nothing to say for %r' % what)
            self.speak(names)
            return {'say': names, 'seconds': round(self.voice.seconds(names), 2)}
        elif cmd == 'hush':
            self.player.stop()
        else:
            raise ValueError('unknown command %r' % cmd)
        return tm.status()

    def text_command(self, line):
        """'timer 300 TEA' | 'pomodoro 25 5' | 'pause' | 'resume' | 'cancel' | 'dismiss' |
        'snooze 5' | 'beep' | 'chime' | 'say time' | 'say weather' | 'hush' | 'msg HELLO'"""
        parts = line.strip().split(None, 1)
        if not parts:
            return None
        cmd, rest = parts[0].lower(), (parts[1] if len(parts) > 1 else '')
        words = rest.split()
        if cmd == 'msg':
            return self.command('msg', {'text': rest})
        if cmd == 'timer':
            return self.command('timer', {'seconds': int(words[0]), 'label': ' '.join(words[1:]) or None})
        if cmd == 'pomodoro':
            keys = ('work', 'break', 'long', 'every')
            return self.command('pomodoro', dict(zip(keys, [int(w) for w in words])))
        if cmd == 'snooze':
            return self.command('snooze', {'minutes': int(words[0]) if words else 5})
        if cmd == 'say':
            return self.command('say', {'what': words[0] if words else 'time'})
        return self.command(cmd)

    def net_changed(self, online, sample, downtime):
        """NetMonitor callback: status dot + a one-time scroll."""
        if online:
            had = 'net' in self.alerts
            self.alerts.discard('net')
            if had:
                self.message('NET OK' + (' (down %d min)' % max(1, int(downtime // 60)) if downtime else ''))
        else:
            self.alerts.add('net')
            self.message('NET DOWN')

    def weather_text(self, now):
        from .weather import short_text
        w = self.weather.current(now) if self.weather else None
        return short_text(w) if w else None

    def message(self, text):
        """Queue a text to scroll once (thread-safe)."""
        text = ascii_only(text)[:200].strip()
        if text:
            with self.lock:
                self.queue.append(text)
        return text

    # ------------------------------------------------------------ rendering
    def hms(self):
        return self.cfg['clock']['seconds'] == 'digits'

    def digit_layout(self):
        """([(x, font, width) per digit], [colon x], colon bits, row clip)"""
        if self.hms():
            return self.hms_layout()
        base = (self.w - 27) // 2
        xs = [(base, FONT), (base + 6, FONT), (base + 16, FONT), (base + 22, FONT)]
        clip = (0, 7) if self.cfg['clock']['seconds'] != 'none' else (0, 8)
        return xs, [base + 13], 0x14, clip

    def hms_layout(self):
        # [4][1][4] [1][:][1] [4][1][4] [1][:][1] [3][1][3] = 31 columns
        b = (self.w - 31) // 2
        xs = [(b, BIG4), (b + 5, BIG4), (b + 12, BIG4), (b + 17, BIG4), (b + 24, BIG3), (b + 28, BIG3)]
        return xs, [b + 10, b + 22], BIG_COLON, (0, 8)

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
        engine = self.engine_on()
        roll_s = 0 if engine else c['roll_ms'] / 1000.0     # the MCU rolls digits itself
        changed = [i for i in range(len(digits)) if digits[i] != self.digits[i]]
        if roll_s > 0:
            for i in changed:
                self.rolls[i] = (self.digits[i], digits[i], now)
        old = self.digits
        self.digits = digits
        xs, colons, colon_bits, clip = self.digit_layout()
        if engine and changed and c['roll_ms'] > 0:
            cols = []
            for i in changed:
                x, font = xs[i]
                cols.extend(range(x, x + max(len(font[old[i]]), len(font[digits[i]]))))
            rows = 0
            for r in range(clip[0], clip[1]):
                rows |= 1 << r
            self.roll_req = (cols, rows)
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
        if now < self.flash_until:                    # time-signal pip: blink the seconds
            if self.hms():
                for x in range(xs[4][0], xs[5][0] + 3):
                    cv.buf[x] ^= 0xFF
            else:
                for x in range(self.w):
                    cv.buf[x] ^= 0x80

    def render_scroll(self, now, cv):
        text, start, width = self.scroll
        x = self.w - int((now - start) * self.cfg['scroll_speed'])
        if x + width < 0:
            self.scroll = None
            return False
        cv.draw_text(x, text)
        return True

    def render_timer(self, now, cv):
        tm = self.timers
        left = tm.remaining(now)
        if left is None:
            return
        if tm.paused_left is not None and (now - int(now)) >= 0.5:
            return                                   # blink while paused
        secs = int(left + 0.999)
        if secs >= 3600:                             # H:MM:SS in the clock layout
            h, rest = divmod(secs, 3600)
            digits = '%02d%02d%02d' % (min(h, 99), rest // 60, rest % 60)
            xs, colons, bits, clip = self.hms_layout()
            for (x, font), d in zip(xs, digits):
                cv.draw_glyph(x, font[d], 0, clip)
            for x in colons:
                cv.blit_column(x, bits, 0, clip)
            return
        icon = {'WORK': 'W', 'BREAK': 'B', 'SNOOZE': 'Z'}.get(tm.label, 'T')
        x0 = (self.w - 28) // 2
        cv.draw_glyph(x0, FONT[icon], 0)
        m, s = divmod(secs, 60)
        x = x0 + 7
        for dx, d in zip((0, 5, 12, 17), '%02d%02d' % (m, s)):
            cv.draw_glyph(x + dx, BIG4[d], 0)
        cv.blit_column(x + 10, BIG_COLON, 0)

    def render_ring(self, now, cv):
        r = self.timers.ringing
        text = r['label']
        width = Canvas.text_width(text)
        if width <= self.w:
            cv.draw_text((self.w - width) // 2, text)
        else:
            span = width + 8
            x = self.w - int((now - r['start']) * self.cfg['scroll_speed']) % (span + self.w)
            cv.draw_text(x, text)
        if int((now - r['start']) * 2) % 2 == 1:     # flash: invert every half second
            for i in range(self.w):
                cv.buf[i] ^= 0xFF

    def render_alerts(self, now, cv):
        if self.alerts and (now - int(now)) < 0.5:
            cv.blit_column(self.w - 1, 0x03, 0)     # blinking dot, top-right

    def compose(self, now):
        """Draw the screen that should be up now into self.canvas; return its id."""
        cv = self.canvas
        cv.clear()
        r = self.timers.ringing
        if r:
            self.render_ring(now, cv)
            return 'ring:%r' % r['start']
        with self.lock:
            if self.scroll is None and self.queue:
                text = self.queue.pop(0)
                self.scroll = (text, now, Canvas.text_width(text))
        if self.scroll is not None:
            sid = 'scroll:%r' % self.scroll[1]
            if self.render_scroll(now, cv):
                return sid
        cv.clear()
        if self.timers.mode:
            self.render_timer(now, cv)
            sid = 'timer'
        else:
            self.render_clock(now, cv)
            sid = 'clock'
        self.render_alerts(now, cv)
        return sid

    def render(self, now):
        self.roll_req = None
        sid = self.compose(now)
        cv = self.canvas
        engine = self.engine_on()
        if sid != self.screen:
            t = self.cfg.get('transition') or {}
            name = transitions.pick(t.get('style', 'random'), self.last_effect)
            ms = max(100, int(t.get('ms', 600)))
            self.trans = None
            if name:
                self.last_effect = name
                if engine:
                    self.pending_fx = (name, ms, 0xFF, None)
                else:
                    self.trans = {'name': name, 'from': bytearray(self.shown), 'start': now, 'ms': ms}
            self.screen = sid
        elif engine and self.roll_req and not self.pending_fx and now >= self.flash_until:
            cols, rows = self.roll_req
            self.pending_fx = ('slide_up', self.cfg['clock']['roll_ms'], rows, cols)
        tr = self.trans
        if tr:
            p = (now - tr['start']) * 1000.0 / tr['ms']
            if p >= 1.0 or p < 0:
                self.trans = None
            else:
                cv.buf[:] = bytearray(transitions.apply(tr['name'], tr['from'], cv.buf, p))
        self.shown[:] = cv.buf
        return cv

    # ------------------------------------------------------------ scheduling
    def schedule(self, now):
        lt = time.localtime(now)
        d = self.cfg['date']
        minute_key = (lt.tm_yday, lt.tm_hour, lt.tm_min)
        busy = self.timers.mode or self.timers.ringing
        if not busy and lt.tm_sec == d['at_second'] and self.last_date_minute != minute_key:
            self.last_date_minute = minute_key
            parts = [time.strftime(d['format'], lt)] if d['enabled'] else []
            wt = self.weather_text(now)
            if wt:
                parts.append(wt)
            if parts:
                with self.lock:
                    self.queue.append('  '.join(parts))
        mf = self.cfg.get('message_file')
        if mf and os.path.exists(mf):
            try:
                with open(mf) as f:
                    text = f.read().strip()
                os.remove(mf)
                if text:
                    self.message(text)
            except (IOError, OSError):
                pass
        cf = self.cfg.get('command_file')
        if cf and os.path.exists(cf):
            try:
                with open(cf) as f:
                    lines = f.read().splitlines()
                os.remove(cf)
            except (IOError, OSError):
                lines = []
            for line in lines:
                try:
                    self.text_command(line)
                except (ValueError, IndexError, KeyError):
                    pass

    def chime_tick(self, now):
        """Queue the time signal at hh:59:57 and play events that are due. Returns packets."""
        sec = int(now)
        if sec != self.chime_second:
            self.chime_second = sec
            self.chime_events.extend(chime.due(time.localtime(sec), sec, self.cfg['chime']))
        out = b''
        while self.chime_events and self.chime_events[0][0] <= now:
            t, kind = self.chime_events.pop(0)
            if now - t < 0.5:                         # skip anything we were too late for
                out += self.chime_fire(kind, now)
        return out

    def chime_fire(self, kind, now):
        ch = self.cfg['chime']
        quiet = chime.in_window(time.localtime(now), ch['quiet_from'], ch['quiet_to'])
        sound = ch['sound'] != 'none' and not quiet and not self.timers.ringing
        out = b''
        if kind == 'announce':                        # hh:59:50: speak so that it ends before the pips
            if sound and ch.get('voice') and self.voice_ok():
                names = voice.chime_phrase(time.localtime(now + 30).tm_hour)
                pips = int(now) + 7                   # hh:59:57
                start = max(now, pips - 0.5 - self.voice.seconds(names))
                self.chime_events.append((start, 'speak'))
                self.chime_events.sort()
        elif kind == 'speak':
            if sound:
                self.speak(voice.chime_phrase(time.localtime(now + 30).tm_hour))
        elif kind == 'pip':
            if sound and ch['sound'] == 'pips':
                out += self.beep(*chime.PIP) or b''
            if ch['visual']:
                self.flash_until = now + 0.15
        else:
            if sound:
                if kind == 'hour':
                    out += self.beep(*chime.HOUR, long_tone=chime.HOUR_SPEAKER) or b''
                else:
                    out += self.beep(*chime.HALF) or b''
            if ch['visual']:
                self.flourish(now, 'scan', 900 if kind == 'hour' else 600)
        return out

    # ------------------------------------------------------------ sound
    def audio_ok(self):
        return bool(self.cfg['speaker'].get('enabled')) and self.mcu_fw() >= protocol.AUDIO_FW

    def voice_ok(self):
        return self.audio_ok() and self.voice.available()

    def beep(self, hz, ms, long_tone=None):
        """Tone packet: a sine on the speaker if there is one, else the piezo; None if neither.
        long_tone = (hz, ms) to use on the speaker instead (a longer, fading 'poon')."""
        if self.audio_ok():
            vol = int(self.cfg['speaker'].get('volume', 70) * 2.55)
            if long_tone:
                return protocol.tone(long_tone[0], long_tone[1], vol, fade=True)
            return protocol.tone(hz, ms, vol)
        if self.cfg['buzzer']['enabled']:
            return protocol.buzz(hz, ms)
        return None

    def speak(self, names):
        data = self.voice.build(names)
        if data:
            self.player.play(data, self.cfg['speaker'].get('volume', 70))
        return bool(data)

    def say_names(self, what):
        now = self.now()
        if what == 'time':
            lt = time.localtime(now)
            return voice.time_phrase(lt.tm_hour, lt.tm_min)
        if what == 'weather':
            w = self.weather.current(now) if self.weather else None
            return voice.weather_phrase(w) if w else []
        raise ValueError('say what? (time | weather)')

    def flourish(self, now, name, ms):
        """Run a transition from what is shown into the same screen (a light sweeping across)."""
        if self.engine_on():
            self.pending_fx = (name, ms, 0xFF, None)
        else:
            self.trans = {'name': name, 'from': bytearray(self.shown), 'start': now, 'ms': ms}

    def target_brightness(self, now):
        b = self.cfg['brightness']
        if b.get('manual') is not None:
            return max(0, min(15, int(b['manual'])))
        if b['ldr']['enabled'] and self.ldr is not None:
            lo, hi = b['ldr']['dark'], b['ldr']['bright']
            p = 0.0 if hi == lo else min(1.0, max(0.0, (self.ldr - lo) / float(hi - lo)))
            return int(round(b['night'] + p * (b['day'] - b['night'])))
        lt = time.localtime(now)
        m = lt.tm_hour * 60 + lt.tm_min
        a, z = hm_minutes(b['night_from']), hm_minutes(b['night_to'])
        night = (a <= m or m < z) if a > z else (a <= m < z)
        return b['night'] if night else b['day']

    # ------------------------------------------------------------ MCU engine
    def mcu_fw(self):
        """Firmware version of the MCU if it answered a PING in the last 30 s, else 0."""
        m = self.mcu
        if not m or time.time() - m.get('time', 0) > 30:
            return 0
        return m.get('fw') or 0

    def engine_on(self):
        return self.cfg['engine']['mode'] == 'auto' and self.mcu_fw() >= protocol.ENGINE_FW

    def loop_fps(self):
        if self.engine_on() and not self.timers.ringing:
            return max(1, int(self.cfg['engine'].get('linux_fps', 10)))
        return self.cfg['fps']

    def scroll_packet(self, now, sc):
        """Window of the scrolling text around the panel; the MCU moves it between updates."""
        text, start, width = sc
        speed = self.cfg['scroll_speed']
        xf = self.w - (now - start) * speed          # screen x of the text's first column
        xi = int(math.floor(xf))
        win = Canvas(protocol.SCROLL_MAX)
        win.draw_text(xi + 1, text)                   # window column j = screen column j - 1
        return protocol.scroll(win.buf, int(round((1 - (xf - xi)) * 256)), speed)

    def engine_packets(self, now, frame):
        out = b''
        tr, self.pending_fx = self.pending_fx, None
        if tr:
            name, ms, rows, cols = tr
            out += protocol.trans(name, ms, rows, cols, self.w)
        sc = self.scroll if (self.screen or '').startswith('scroll:') else None
        if sc:
            lookahead = protocol.SCROLL_MAX - self.w - 2
            every = min(0.4, 0.5 * lookahead / max(1.0, self.cfg['scroll_speed']))
            if tr or self.scroll_sent != sc[1] or now - self.last_send > every:
                out += self.scroll_packet(now, sc)
                self.scroll_sent = sc[1]
                self.sent_frame = None
                self.last_send = now
        elif tr or frame != self.sent_frame or now - self.last_send > 1.0:
            out += protocol.frame(frame)
            self.sent_frame = frame
            self.scroll_sent = None
            self.last_send = now
        return out

    def fx_packet(self, now):
        """Engine settings, re-sent every minute in case the MCU was reset."""
        e = self.cfg['engine']
        if self.engine_on():
            key = (bool(e['gray']), int(e['fade_in']), int(e['fade_out']), int(e['slot_us']),
                   bool(e.get('scroll_subpixel')))
        else:                                         # classic look: no grayscale, no fades
            key = (False, 0, 0, int(e['slot_us']), False)
        if key == self.fx_sent and now - self.fx_time < 60:
            return b''
        self.fx_sent, self.fx_time = key, now
        return protocol.fx(*key)

    # ------------------------------------------------------------ I/O
    def poll_replies(self):
        for cmd, payload in self.parser.feed(self.t.read() or b''):
            if cmd == protocol.CMD_STATUS:
                st = protocol.parse_status(payload)
                if st:
                    self.ldr = st['ldr']
                    st['time'] = time.time()
                    self.mcu = st

    def tick(self):
        now = self.now()
        engine = self.engine_on()
        if engine != self.engine_was:                 # engine appeared / went away: resend everything
            self.engine_was = engine
            self.sent_frame = self.fx_sent = None
            self.pending_fx = None
            self.screen = None                        # and bring the screen in with a transition
        self.timers.update(now)
        self.schedule(now)
        out = self.chime_tick(now)
        frame = self.render(now).to_bytes()
        r = self.timers.ringing
        if r:
            slot = int((now - r['start']) * 2)
            if slot != self.beep_slot and slot % 2 == 0:   # beep at the start of every second
                out += self.beep(self.cfg['buzzer']['hz'], 180) or b''
            self.beep_slot = slot
        else:
            self.beep_slot = None
        if now - self.last_sync > 60:
            lt = time.localtime(now)
            out += protocol.time_sync(lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec)
            self.last_sync = now
        level = self.target_brightness(now)
        if level != self.level:
            out += protocol.brightness(level)
            self.level = level
        self.last_frame = frame                       # what the web preview shows
        engine = self.engine_was
        if self.mcu_fw() >= protocol.ENGINE_FW:
            out += self.fx_packet(now)
        if engine:
            out += self.engine_packets(now, frame)
        elif frame != self.sent_frame or now - self.last_send > 1.0:
            out += protocol.frame(frame)
            self.sent_frame = frame
            self.last_send = now
        ping_every = 2 if self.cfg['brightness']['ldr']['enabled'] else 5
        if now - self.last_ping > ping_every:      # LDR value + MCU health for the web UI
            out += protocol.ping()
            self.last_ping = now
        self.send(out)
        self.poll_replies()

    def run(self, duration=None):
        if self.cfg.get('show_ip_on_boot'):
            ip = wlan_ip()
            if ip:
                self.queue.append(ip)
        start = time.time()
        while duration is None or time.time() - start < duration:
            self.tick()
            # wake on the frame grid so a new second reaches the panel right on time
            fps = self.loop_fps()
            t = time.time()
            time.sleep(max(0.0, (math.floor(t * fps) + 1) / fps - t + 0.002))
