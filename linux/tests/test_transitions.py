# -*- coding: utf-8 -*-
"""Screen transition tests. Run: python -m unittest discover -s linux/tests"""
from __future__ import absolute_import, print_function
import os
import random
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from matrixclock import transitions as T  # noqa: E402
from matrixclock.app import ClockApp, load_config  # noqa: E402
from matrixclock.transport import NullTransport  # noqa: E402

OLD = bytearray([0x81, 0x42, 0x24, 0x18] * 8)
NEW = bytearray([0xFF, 0x00, 0x3C, 0x5A] * 8)


class EffectTest(unittest.TestCase):
    def test_every_effect_starts_old_and_ends_new(self):
        for name in T.NAMES:
            start = T.apply(name, OLD, NEW, 0.0)
            end = T.apply(name, OLD, NEW, 1.0)
            self.assertEqual(bytearray(end), NEW, name)
            if name != 'scan':                      # the scan bar is just off screen at p = 0
                self.assertEqual(bytearray(start), OLD, name)
            for p in (0.1, 0.3, 0.5, 0.7, 0.9):
                f = T.apply(name, OLD, NEW, p)
                self.assertEqual(len(f), 32, name)
                self.assertTrue(all(0 <= c <= 255 for c in f), name)

    def test_effects_actually_animate(self):
        for name in T.NAMES:
            mid = bytearray(T.apply(name, OLD, NEW, 0.5))
            self.assertNotEqual(mid, NEW, name)

    def test_pick(self):
        self.assertIsNone(T.pick('none'))
        self.assertEqual(T.pick('crt'), 'crt')
        rnd = random.Random(1)
        for _ in range(50):
            self.assertNotEqual(T.pick('random', last='gravity', rnd=rnd), 'gravity')


class ScreenChangeTest(unittest.TestCase):
    def make(self, style):
        cfg = load_config(None)
        cfg['show_ip_on_boot'] = False
        cfg['message_file'] = cfg['command_file'] = None
        cfg['transition'] = {'style': style, 'ms': 500}
        t = time.mktime(time.strptime('2026-12-06 12:34:10', '%Y-%m-%d %H:%M:%S'))
        return ClockApp(NullTransport(), cfg, lambda: t), t

    def test_clock_to_message_runs_a_transition(self):
        app, t = self.make('dissolve')
        app.render(t)                                    # boot: blank -> clock
        settled = bytearray(app.render(t + 1.0).buf)     # boot transition over
        self.assertIsNone(app.trans)
        app.message('HELLO')
        app.render(t + 1.25)                             # screen changes: transition starts (p = 0)
        mid = bytearray(app.render(t + 1.5).buf)         # half way
        self.assertEqual(app.trans['name'], 'dissolve')
        self.assertEqual(app.trans['from'], settled)
        self.assertNotEqual(mid, settled)
        app.render(t + 1.8)
        self.assertIsNone(app.trans)                     # 500 ms after it started it is done

    def test_none_switches_instantly(self):
        app, t = self.make('none')
        app.render(t)
        self.assertIsNone(app.trans)

    def test_timer_start_changes_screen(self):
        app, t = self.make('crt')
        app.render(t)
        app.render(t + 1)
        app.command('timer', {'seconds': 60})
        app.render(t + 1.1)
        self.assertEqual((app.screen, app.trans['name']), ('timer', 'crt'))


if __name__ == '__main__':
    unittest.main()
