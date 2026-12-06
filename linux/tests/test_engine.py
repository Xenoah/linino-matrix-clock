# -*- coding: utf-8 -*-
"""MCU rendering engine (firmware v3+): packets and what the app sends."""
from __future__ import absolute_import, print_function
import os
import struct
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from matrixclock import protocol as P  # noqa: E402
from matrixclock import transitions  # noqa: E402
from matrixclock.app import ClockApp, load_config  # noqa: E402
from matrixclock.canvas import Canvas  # noqa: E402
from matrixclock.transport import NullTransport  # noqa: E402


def at(s):
    return time.mktime(time.strptime(s, '%Y-%m-%d %H:%M:%S'))


class Clock(object):
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def make_app(t, fw=3, **over):
    cfg = load_config(None)
    cfg['show_ip_on_boot'] = False
    cfg['message_file'] = cfg['command_file'] = None
    cfg['transition'] = {'style': 'crt', 'ms': 500}
    cfg.update(over)
    clk = Clock(t)
    app = ClockApp(NullTransport(), cfg, clk)
    if fw:
        app.mcu = {'fw': fw, 'time': time.time()}
    return app, clk


def packets(app):
    out = P.ReplyParser().feed(b''.join(app.t.sent))
    del app.t.sent[:]
    return out


class PacketTest(unittest.TestCase):
    def test_effect_names_match_the_firmware_list(self):
        self.assertEqual(sorted(P.EFFECTS), transitions.NAMES)

    def test_trans_packet(self):
        (cmd, pl), = P.ReplyParser().feed(P.trans('slide_up', 350, 0x7F, [0, 9, 31], 32))
        self.assertEqual(cmd, P.CMD_TRANS)
        self.assertEqual(bytearray(pl), bytearray([2, 350 & 255, 350 >> 8, 0x7F, 0x01, 0x02, 0x00, 0x80]))
        (cmd, pl), = P.ReplyParser().feed(P.trans('fade', 600))
        self.assertEqual(len(pl), 4)                  # no column mask = all columns

    def test_scroll_fx_gray_packets(self):
        (cmd, pl), = P.ReplyParser().feed(P.scroll(bytearray(range(80)), 128, 28))
        self.assertEqual(struct.unpack('<hH', pl[:4]), (28 * 16, 128))
        self.assertEqual(len(pl), 4 + P.SCROLL_MAX)
        (cmd, pl), = P.ReplyParser().feed(P.fx(True, 40, 160, 1000))
        self.assertEqual(struct.unpack('<BHHHB', pl), (1, 40, 160, 1000, 0))
        lv = [0] * 256
        lv[8 * 3 + 1] = 15                            # x = 3, y = 1
        (cmd, pl), = P.ReplyParser().feed(P.gray(lv, 32))
        self.assertEqual(len(pl), 128)
        self.assertEqual(bytearray(pl)[12], 0xF0)

    def test_status_with_engine_fields(self):
        pl = bytearray([3, 4, 0, 1, 5, 0, 0, 0, 0, 0, 9, 0, 142, 0, 1])
        st = P.parse_status(pl)
        self.assertEqual((st['fw'], st['fps'], st['gray']), (3, 142, True))
        self.assertIsNone(P.parse_status(pl[:12])['fps'])


class EngineAppTest(unittest.TestCase):
    def test_first_tick_sends_settings_transition_and_content(self):
        app, clk = make_app(at('2026-12-06 12:34:56'))
        app.tick()
        cmds = [c for c, _ in packets(app)]
        self.assertIn(P.CMD_FX, cmds)
        self.assertLess(cmds.index(P.CMD_TRANS), cmds.index(P.CMD_FRAME))
        self.assertIsNone(app.trans)                  # Linux no longer animates
        self.assertEqual(app.loop_fps(), 10)

    def test_digit_change_rolls_only_those_columns(self):
        t = at('2026-12-06 12:34:56')
        app, clk = make_app(t)
        app.tick()
        packets(app)
        clk.t = t + 0.5
        app.tick()                                    # colon off: plain frame, no transition
        self.assertEqual([c for c, _ in packets(app)], [P.CMD_FRAME])
        clk.t = t + 1.0                               # :56 -> :57
        app.tick()
        pk = packets(app)
        self.assertEqual([c for c, _ in pk], [P.CMD_TRANS, P.CMD_FRAME])
        pl = bytearray(pk[0][1])
        self.assertEqual((pl[0], pl[1] | pl[2] << 8, pl[3]), (P.EFFECTS['slide_up'], 350, 0xFF))
        xs = app.hms_layout()[0]
        mask = sum(pl[4 + m] << (8 * m) for m in range(4))
        expect = sum(1 << c for c in range(xs[5][0], xs[5][0] + 3))
        self.assertEqual(mask, expect)                # only the last seconds digit

    def test_message_scrolls_on_the_mcu(self):
        t = at('2026-12-06 12:34:10')
        app, clk = make_app(t)
        app.tick()
        packets(app)
        app.message('HELLO WORLD')
        clk.t = t + 0.25
        app.tick()
        pk = packets(app)
        self.assertEqual([c for c, _ in pk], [P.CMD_TRANS, P.CMD_SCROLL])
        clk.t = t + 0.3
        app.tick()
        self.assertEqual(packets(app), [])            # the MCU moves it in between
        clk.t = t + 0.75
        app.tick()
        (cmd, pl), = packets(app)
        self.assertEqual(cmd, P.CMD_SCROLL)

    def test_scroll_window_matches_the_text_position(self):
        app, clk = make_app(100.0)
        sc = ('HI THERE', 100.0, Canvas.text_width('HI THERE'))
        for el in (0.0, 0.5, 0.77, 1.3):
            (cmd, pl), = P.ReplyParser().feed(app.scroll_packet(100.0 + el, sc))
            speed16, off = struct.unpack('<hH', pl[:4])
            win = bytearray(pl[4:])
            xf = 32 - el * 28
            self.assertEqual(speed16, 28 * 16)
            # the MCU shows window column x + off/256 at screen column x
            self.assertAlmostEqual(off / 256.0, 1 - (xf - xf // 1), places=2)
            if el in (0.0, 0.5):                      # whole pixels: compare with a plain render
                want = Canvas(32)
                want.draw_text(int(xf), 'HI THERE')
                self.assertEqual(off, 256)
                self.assertEqual(win[1:33], want.buf)

    def test_old_firmware_keeps_linux_animation(self):
        app, clk = make_app(at('2026-12-06 12:34:56'), fw=2)
        app.tick()
        cmds = [c for c, _ in packets(app)]
        self.assertNotIn(P.CMD_TRANS, cmds)
        self.assertNotIn(P.CMD_FX, cmds)
        self.assertIsNotNone(app.trans)
        self.assertEqual(app.loop_fps(), 30)

    def test_engine_off_turns_mcu_effects_off(self):
        app, clk = make_app(at('2026-12-06 12:34:56'))
        app.cfg['engine']['mode'] = 'off'
        app.tick()
        pk = packets(app)
        fx = [pl for c, pl in pk if c == P.CMD_FX]
        self.assertEqual(struct.unpack('<BHHHB', fx[0]), (0, 0, 0, 1000, 0))
        self.assertNotIn(P.CMD_TRANS, [c for c, _ in pk])

    def test_stale_status_falls_back(self):
        app, clk = make_app(0.0)
        app.mcu['time'] = time.time() - 120
        self.assertFalse(app.engine_on())


if __name__ == '__main__':
    unittest.main()
