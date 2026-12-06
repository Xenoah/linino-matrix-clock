# -*- coding: utf-8 -*-
"""Timer / pomodoro / alarm tests. Run: python -m unittest discover -s linux/tests"""
from __future__ import absolute_import, print_function
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from matrixclock import protocol  # noqa: E402
from matrixclock.app import ClockApp, load_config  # noqa: E402
from matrixclock.font import BIG4  # noqa: E402
from matrixclock.timers import Timers, clean_alarm  # noqa: E402
from matrixclock.transport import NullTransport  # noqa: E402


def at(s):
    return time.mktime(time.strptime(s, '%Y-%m-%d %H:%M:%S'))


class Clock(object):
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def make_app(t, **over):
    cfg = load_config(None)
    cfg['show_ip_on_boot'] = False
    cfg['transition'] = {'style': 'none', 'ms': 600}
    cfg['message_file'] = cfg['command_file'] = None
    cfg.update(over)
    clk = Clock(t)
    return ClockApp(NullTransport(), cfg, clk), clk


class TimersTest(unittest.TestCase):
    def test_countdown_rings_then_clears(self):
        clk = Clock(1000.0)
        tm = Timers({'ring': {'timer': 5}}, clk)
        tm.start_timer(60)
        self.assertEqual(tm.remaining(1030.0), 30.0)
        self.assertIsNone(tm.update(1059.0))
        self.assertEqual(tm.update(1060.0), 'timer')
        self.assertIsNone(tm.mode)
        self.assertEqual(tm.ringing['label'], 'TIMER')
        tm.update(1066.0)
        self.assertIsNone(tm.ringing)

    def test_pause_resume(self):
        clk = Clock(0.0)
        tm = Timers({}, clk)
        tm.start_timer(100)
        clk.t = 40.0
        tm.pause()
        clk.t = 500.0
        self.assertEqual(tm.remaining(), 60.0)
        tm.resume()
        self.assertEqual(tm.remaining(), 60.0)
        clk.t = 520.0
        self.assertEqual(tm.remaining(), 40.0)

    def test_pomodoro_cycles_with_long_break(self):
        clk = Clock(0.0)
        tm = Timers({'ring': {'pomodoro': 1}}, clk)
        tm.start_pomodoro(work=1, brk=2, long_brk=3, every=2)
        phases = []
        t = 0.0
        for _ in range(4):
            t = tm.end
            self.assertEqual(tm.update(t), 'pomodoro')
            phases.append((tm.phase, tm.total))
        self.assertEqual(phases, [('break', 120.0), ('work', 60.0), ('break', 180.0), ('work', 60.0)])

    def test_alarm_fires_once_on_matching_day(self):
        t = at('2026-12-07 07:30:00')          # Monday
        tm = Timers({'alarms': [{'time': '7:30', 'days': ['mon', 'tue']}], 'ring': {'alarm': 30}}, Clock(t))
        self.assertEqual(tm.update(t), 'alarm')
        tm.dismiss()
        self.assertIsNone(tm.update(t + 20))   # same minute: no second ring
        self.assertIsNone(tm.update(at('2026-12-06 07:30:00')))   # Sunday not selected

    def test_snooze_starts_timer(self):
        clk = Clock(0.0)
        tm = Timers({}, clk)
        tm.start_timer(1)
        tm.update(1.0)
        tm.snooze(5)
        self.assertEqual((tm.mode, tm.label, tm.remaining()), ('timer', 'SNOOZE', 300.0))

    def test_alarm_validation(self):
        self.assertEqual(clean_alarm({'time': '6:05'})['time'], '06:05')
        self.assertRaises(ValueError, clean_alarm, {'time': '25:00'})
        self.assertRaises(ValueError, clean_alarm, {'time': '07:00', 'days': ['xyz']})


class TimerRenderTest(unittest.TestCase):
    def test_timer_screen_shows_mm_ss(self):
        app, clk = make_app(1000.0)
        app.text_command('timer 125 TEA')
        clk.t = 1000.2
        cv = app.render(clk.t)
        x = (32 - 28) // 2 + 7
        self.assertEqual(tuple(cv.buf[x:x + 4]), BIG4['0'])       # 02:05
        self.assertEqual(tuple(cv.buf[x + 5:x + 9]), BIG4['2'])
        self.assertEqual(tuple(cv.buf[x + 17:x + 21]), BIG4['5'])

    def test_long_timer_uses_hms(self):
        app, clk = make_app(0.0)
        app.command('timer', {'seconds': 2 * 3600})
        cv = app.render(0.1)
        xs, _, _, _ = app.hms_layout()
        self.assertEqual(tuple(cv.buf[xs[1][0]:xs[1][0] + 4]), BIG4['2'])

    def test_ring_flashes_and_beeps(self):
        app, clk = make_app(0.0)
        app.cfg['buzzer']['enabled'] = True
        app.command('timer', {'seconds': 1})
        clk.t = 1.0
        app.tick()
        a = app.render(1.1).copy()
        b = app.render(1.6).copy()
        self.assertEqual([x ^ 0xFF for x in a.buf], list(b.buf))   # inverted every half second
        cmds = [c for c, _ in protocol.ReplyParser().feed(b''.join(app.t.sent))]
        self.assertIn(protocol.CMD_BUZZ, cmds)
        app.command('dismiss')
        self.assertIsNone(app.timers.ringing)

    def test_date_scroll_suppressed_while_timer_runs(self):
        t = at('2026-12-06 12:34:30')
        app, clk = make_app(t)
        app.command('timer', {'seconds': 600})
        app.schedule(t)
        self.assertEqual(app.queue, [])

    def test_text_commands(self):
        app, clk = make_app(0.0)
        app.text_command('pomodoro 50 10')
        self.assertEqual((app.timers.mode, app.timers.total), ('pomodoro', 3000.0))
        app.text_command('cancel')
        self.assertIsNone(app.timers.mode)
        app.text_command('msg hello world')
        self.assertEqual(app.queue, ['hello world'])
        self.assertRaises(ValueError, app.text_command, 'bogus')

    def test_manual_brightness(self):
        app, clk = make_app(at('2026-12-06 23:00:00'))
        app.cfg['brightness']['manual'] = 12
        self.assertEqual(app.target_brightness(clk.t), 12)


if __name__ == '__main__':
    unittest.main()
