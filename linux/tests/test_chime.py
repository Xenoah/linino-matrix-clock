# -*- coding: utf-8 -*-
"""Hourly time signal (時報)."""
from __future__ import absolute_import, print_function
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from matrixclock import chime, protocol as P  # noqa: E402
from matrixclock.app import ClockApp, load_config  # noqa: E402
from matrixclock.transport import NullTransport  # noqa: E402


def at(s):
    return time.mktime(time.strptime(s, '%Y-%m-%d %H:%M:%S'))


class Clock(object):
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def make_app(t, fw=0, buzzer=True):
    cfg = load_config(None)
    cfg['show_ip_on_boot'] = False
    cfg['message_file'] = cfg['command_file'] = None
    cfg['transition'] = {'style': 'none', 'ms': 600}
    cfg['buzzer']['enabled'] = buzzer
    clk = Clock(t)
    app = ClockApp(NullTransport(), cfg, clk)
    if fw:
        app.mcu = {'fw': fw, 'time': time.time()}
    return app, clk


def run(app, clk, start, end, step=0.1):
    """Tick from start to end; return [(time, hz, ms)] of buzzer packets."""
    tones = []
    i = 0
    while start + i * step < end:
        t = start + i * step + 0.002                  # the daemon wakes just after each 0.1 s
        i += 1
        clk.t = t
        del app.t.sent[:]
        app.tick()
        for cmd, pl in P.ReplyParser().feed(b''.join(app.t.sent)):
            if cmd == P.CMD_BUZZ:
                pl = bytearray(pl)
                tones.append((round(t - start, 1), pl[0] | pl[1] << 8, pl[2] | pl[3] << 8))
    return tones


class ChimeTest(unittest.TestCase):
    def test_pips_then_tone_on_the_hour(self):
        t = at('2026-12-06 14:59:55')
        app, clk = make_app(t)
        tones = run(app, clk, t, t + 6)
        self.assertEqual(tones, [(2.0, 440, 100), (3.0, 440, 100), (4.0, 440, 100), (5.0, 880, 1000)])

    def test_quiet_hours_and_no_buzzer_still_show_it(self):
        t = at('2026-12-06 22:59:55')                 # inside 22:00-07:00
        app, clk = make_app(t)
        self.assertEqual(run(app, clk, t, t + 6), [])
        t = at('2026-12-06 14:59:55')
        app, clk = make_app(t, buzzer=False)
        self.assertEqual(run(app, clk, t, t + 2.05), [])
        self.assertGreater(app.flash_until, t + 2.0)  # the seconds blink instead

    def test_pip_blinks_the_seconds(self):
        t = at('2026-12-06 14:59:57')
        app, clk = make_app(t)
        app.tick()
        lit = bytearray(app.last_frame)
        clk.t = t + 0.3
        app.tick()
        xs = app.hms_layout()[0]
        sec_cols = range(xs[4][0], xs[5][0] + 3)
        later = bytearray(app.last_frame)
        self.assertTrue(all(lit[x] ^ 0xFF == later[x] for x in sec_cols))

    def test_hour_sweeps_on_the_mcu(self):
        t = at('2026-12-06 14:59:59')
        app, clk = make_app(t, fw=3)
        run(app, clk, t - 3, t + 0.95)
        clk.t = t + 1.0
        del app.t.sent[:]
        app.tick()
        pk = P.ReplyParser().feed(b''.join(app.t.sent))
        trans = [bytearray(pl) for c, pl in pk if c == P.CMD_TRANS]
        self.assertEqual(trans[0][0], P.EFFECTS['scan'])

    def test_half_hour_and_settings(self):
        t = at('2026-12-06 10:29:59')
        app, clk = make_app(t)
        self.assertEqual(run(app, clk, t, t + 2), [])
        app.cfg['chime']['half_hour'] = True
        app.chime_second = None
        self.assertEqual(run(app, clk, t, t + 2), [(1.0, 880, 150)])
        app.cfg['chime']['enabled'] = False
        t = at('2026-12-06 14:59:55')
        self.assertEqual(run(app, clk, t, t + 6), [])

    def test_test_command_plays_now(self):
        app, clk = make_app(at('2026-12-06 12:00:10'))
        app.command('chime')
        self.assertEqual([k for _, k in app.chime_events], ['pip', 'pip', 'pip', 'hour'])
        tones = run(app, clk, clk.t, clk.t + 3.5)
        self.assertEqual([hz for _, hz, _ in tones], [440, 440, 440, 880])

    def test_window(self):
        lt = time.localtime(at('2026-12-06 06:59:00'))
        self.assertTrue(chime.in_window(lt, '22:00', '07:00'))
        self.assertFalse(chime.in_window(lt, '07:00', '22:00'))
        self.assertFalse(chime.in_window(lt, '07:00', '07:00'))


if __name__ == '__main__':
    unittest.main()
