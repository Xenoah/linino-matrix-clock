# -*- coding: utf-8 -*-
"""Renderer / protocol tests. Run: python -m unittest discover -s linux/tests  (Python 2.7 and 3)."""
from __future__ import absolute_import, print_function
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from matrixclock import protocol  # noqa: E402
from matrixclock.app import ClockApp, load_config  # noqa: E402
from matrixclock.canvas import Canvas  # noqa: E402
from matrixclock.font import BIG3, BIG4, BIG_COLON, FONT  # noqa: E402
from matrixclock.transport import NullTransport  # noqa: E402


def at(s):
    return time.mktime(time.strptime(s, '%Y-%m-%d %H:%M:%S'))


def make_app(seconds='bar', **over):
    cfg = load_config(None)
    cfg['show_ip_on_boot'] = False
    cfg['transition'] = {'style': 'none', 'ms': 600}
    cfg['message_file'] = None
    cfg['clock']['seconds'] = seconds
    for k, v in over.items():
        cfg[k] = v
    return ClockApp(NullTransport(), cfg)


def layout(app):
    xs, colons, _, _ = app.digit_layout()
    return [x for x, _ in xs], colons[0]


class FontTest(unittest.TestCase):
    def test_complete_ascii(self):
        self.assertEqual(len(FONT), 96)                     # printable ASCII + degree sign
        for ch, g in FONT.items():
            self.assertEqual(len(g), 5, ch)
            for col in g:
                self.assertTrue(0 <= col < 0x80, ch)   # 7 rows high


class ProtocolTest(unittest.TestCase):
    def test_crc8_matches_firmware_algorithm(self):
        # CRC-8/SMBUS (poly 0x07, init 0) check value for "123456789" is 0xF4
        self.assertEqual(protocol.crc8(b'123456789'), 0xF4)

    def test_frame_packet_roundtrip(self):
        buf = bytearray(range(32))
        pkt = bytearray(protocol.frame(buf))
        self.assertEqual(pkt[:4], bytearray([0xA5, 0x5A, 0x01, 32]))
        self.assertEqual(len(pkt), 5 + 32)
        out = protocol.ReplyParser().feed(b'\x00\xff' + bytes(pkt) + b'\xa5')
        self.assertEqual(out, [(0x01, bytes(buf))])

    def test_corrupt_packet_rejected(self):
        pkt = bytearray(protocol.brightness(5))
        pkt[4] ^= 1
        self.assertEqual(protocol.ReplyParser().feed(bytes(pkt)), [])

    def test_status_parse(self):
        p = bytearray([1, 4, 0x34, 0x02, 10, 0, 0, 0, 3, 0, 5, 0])
        st = protocol.parse_status(bytes(p))
        self.assertEqual((st['fw'], st['modules'], st['ldr'], st['frames'], st['crc_errors']), (1, 4, 0x234, 10, 3))


class FullHeightClockTest(unittest.TestCase):
    def test_default_is_hms(self):
        self.assertEqual(load_config(None)['clock']['seconds'], 'digits')

    def test_big_fonts(self):
        for font, w in ((BIG4, 4), (BIG3, 3)):
            for d in '0123456789':
                self.assertEqual(len(font[d]), w)
                self.assertTrue(any(c & 0x01 for c in font[d]), d)   # uses the top row
                self.assertTrue(any(c & 0x80 for c in font[d]), d)   # and the bottom row

    def test_hms_layout(self):
        app = make_app(seconds='digits')
        cv = app.render(at('2026-12-06 12:34:56') + 0.2)
        xs, colons, bits, clip = app.digit_layout()
        self.assertEqual(clip, (0, 8))
        for (x, font), d in zip(xs, '123456'):
            self.assertEqual(tuple(cv.buf[x:x + len(font[d])]), font[d])
        for x in colons:
            self.assertEqual(cv.buf[x], BIG_COLON)
        last_x, last_font = xs[-1]
        self.assertLessEqual(last_x + 3, 32)
        self.assertEqual(cv.buf[xs[1][0] + 4], 0)                   # gap between paired digits

    def test_hms_seconds_roll(self):
        app = make_app(seconds='digits')
        t = at('2026-12-06 12:34:56')
        app.render(t)
        app.render(t + 1.0)                          # 56 -> 57 starts rolling
        mid = app.render(t + 1.15).copy()
        end = app.render(t + 1.6).copy()
        xs, _, _, _ = app.digit_layout()
        x5 = xs[5][0]
        self.assertNotEqual(tuple(mid.buf[x5:x5 + 3]), BIG3['7'])
        self.assertEqual(tuple(end.buf[x5:x5 + 3]), BIG3['7'])
        self.assertEqual(tuple(mid.buf[xs[4][0]:xs[4][0] + 3]), BIG3['5'])   # unchanged digit


class ClockRenderTest(unittest.TestCase):
    def test_static_time_layout(self):
        app = make_app()
        cv = app.render(at('2026-12-06 12:34:00') + 0.2)
        xs, colon = layout(app)
        for x, d in zip(xs, '1234'):
            self.assertEqual(tuple(cv.buf[x:x + 5]), FONT[d])
        self.assertEqual(cv.buf[colon], 0x14)          # colon visible in first half second
        self.assertEqual(sum(1 for c in cv.buf if c & 0x80), 0)  # second 0 -> empty bar

    def test_colon_blinks(self):
        app = make_app()
        _, colon = layout(app)
        self.assertEqual(app.render(at('2026-12-06 12:34:00') + 0.7).buf[colon], 0)

    def test_seconds_bar(self):
        app = make_app()
        cv = app.render(at('2026-12-06 12:34:45'))
        self.assertEqual(sum(1 for c in cv.buf if c & 0x80), 24)   # 45/60 * 32

    def test_rolling_digits(self):
        app = make_app()
        t = at('2026-12-06 11:59:59')
        app.render(t)
        app.render(t + 1.0)              # 12:00:00.0 -> roll starts
        mid = app.render(t + 1.1).copy() # render() reuses one canvas, so copy
        end = app.render(t + 1.6).copy() # animation (350 ms) finished
        xs, _ = layout(app)
        self.assertEqual(tuple(mid.buf[xs[0]:xs[0] + 5]), FONT['1'])      # unchanged digit stays put
        self.assertNotEqual(tuple(mid.buf[xs[1]:xs[1] + 5]), FONT['2'])   # 1 -> 2 is rolling
        self.assertNotEqual(tuple(mid.buf[xs[1]:xs[1] + 5]), FONT['1'])
        self.assertEqual(tuple(end.buf[xs[1]:xs[1] + 5]), FONT['2'])
        self.assertEqual(tuple(end.buf[xs[3]:xs[3] + 5]), FONT['0'])
        self.assertEqual(sum(1 for c in mid.buf[xs[3]:xs[3] + 5] if c & 0x80), 0)  # roll clipped above bar

    def test_date_scroll_once_a_minute(self):
        app = make_app()
        t = at('2026-12-06 12:34:30')
        app.schedule(t)
        app.schedule(t + 0.5)
        self.assertEqual(app.queue, [time.strftime('%a %m/%d', time.localtime(t))])
        app.render(t + 0.5)                      # scroll starts just off the right edge
        cv = app.render(t + 1.5)                 # 28 px/s -> text begins at x = 4
        xs, colon = layout(app)
        self.assertEqual(cv.buf[:4], bytearray(4))
        self.assertTrue(any(cv.buf[4:]))
        self.assertEqual(sum(1 for c in cv.buf if c & 0x80), 0)   # no seconds bar while scrolling
        back = app.render(t + 6)                 # text fully scrolled out -> clock again
        self.assertIsNone(app.scroll)
        self.assertEqual(back.buf[colon] & 0x7F, 0x14)   # bit7 = seconds bar row

    def test_brightness_schedule(self):
        app = make_app()
        self.assertEqual(app.target_brightness(at('2026-12-06 23:00:00')), 0)
        self.assertEqual(app.target_brightness(at('2026-12-06 06:59:00')), 0)
        self.assertEqual(app.target_brightness(at('2026-12-06 07:00:00')), 6)

    def test_tick_sends_frames_and_keepalive(self):
        t = [at('2026-12-06 12:34:00')]
        app = make_app()
        app.now = lambda: t[0]
        app.tick()
        sent = b''.join(app.t.sent)
        cmds = [c for c, _ in protocol.ReplyParser().feed(sent)]
        self.assertEqual(cmds, [protocol.CMD_TIME, protocol.CMD_BRIGHT, protocol.CMD_FRAME, protocol.CMD_PING])
        n = len(app.t.sent)
        app.tick()                       # same frame, < 1 s later -> nothing sent
        self.assertEqual(len(app.t.sent), n)
        t[0] += 1.2
        app.tick()
        self.assertGreater(len(app.t.sent), n)


if __name__ == '__main__':
    unittest.main()
