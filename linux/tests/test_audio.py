# -*- coding: utf-8 -*-
"""Speaker output: mu-law codec, paced streaming, recorded speech, spoken time signal."""
from __future__ import absolute_import, division, print_function
import json
import os
import shutil
import struct
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from matrixclock import audio, chime, voice, protocol as P  # noqa: E402
from matrixclock.app import ClockApp, load_config  # noqa: E402
from matrixclock.transport import NullTransport  # noqa: E402


def at(s):
    return time.mktime(time.strptime(s, '%Y-%m-%d %H:%M:%S'))


class CodecTest(unittest.TestCase):
    def test_g711_values(self):
        self.assertEqual(audio.lin2ulaw_sample(0), 0xFF)
        self.assertEqual(audio.lin2ulaw_sample(1000), 206)
        self.assertEqual(audio.lin2ulaw_sample(-5000), 43)
        self.assertEqual(audio.ulaw2lin_sample(0xFF), 0)
        self.assertEqual(audio.ulaw2lin_sample(0x80), 32124)
        self.assertEqual(audio.ulaw2lin_sample(0x00), -32124)

    def test_roundtrip_error_is_small(self):
        for s in range(-32000, 32001, 97):
            d = audio.ulaw2lin_sample(audio.lin2ulaw_sample(s))
            self.assertLessEqual(abs(d - s), max(8, abs(s) // 16), s)

    def test_encode_little_endian_pcm_with_gain(self):
        vals = [0, 1000, -5000, 20000, -32768, 32767]
        pcm = struct.pack('<%dh' % len(vals), *vals)
        self.assertEqual(bytearray(audio.encode(pcm)), bytearray(audio.lin2ulaw_sample(v) for v in vals))
        half = bytearray(audio.encode(pcm, 0.5))
        self.assertEqual(half[1], audio.lin2ulaw_sample(500))

    def test_scale(self):
        data = audio.encode(struct.pack('<4h', 0, 8000, -8000, 30000))
        self.assertEqual(audio.scale(data, 100), data)
        self.assertEqual(bytearray(audio.scale(data, 0)), bytearray(b'\xff' * 4))
        quiet = bytearray(audio.scale(data, 50))
        self.assertTrue(abs(audio.ulaw2lin_sample(quiet[1]) - 4000) < 300)


class FakeTime(object):
    def __init__(self):
        self.t = 100.0
        self.stall_at = None

    def clock(self):
        return self.t

    def sleep(self, s):
        self.t += s
        if self.stall_at is not None and self.t > self.stall_at:
            self.t += 0.5                     # Linux hiccup
            self.stall_at = None


class StreamTest(unittest.TestCase):
    def check(self, ft):
        n = 30000
        log = []

        def send(pkt):
            cmd, pl = P.ReplyParser().feed(pkt)[0]
            self.assertEqual(cmd, P.CMD_AUDIO)
            log.append((ft.t, len(pl)))
        start = ft.t
        sent = audio.stream(b'\x80' * n, send, ft.clock, ft.sleep)
        self.assertEqual(sent, n)
        self.assertEqual(sum(k for _, k in log), n)
        # model the MCU: it plays RATE samples/s from a 512-byte ring, starting with the first
        # packet, which arrives LAG late; every packet must fit whole
        level, played_t = 0, start + audio.LAG
        for t, k in log:
            t += audio.LAG
            level = max(0, level - (t - played_t) * audio.RATE)
            played_t = t
            self.assertLessEqual(level + k, audio.BUFFER, 'overflow at %.3f' % (t - start))
            level += k
        self.assertTrue(len(log) >= n // audio.CHUNK)

    def test_paced_without_overflow(self):
        ft = FakeTime()
        self.check(ft)
        self.assertAlmostEqual(ft.t - 100.0, (30000 - audio.PREFILL) / audio.RATE, delta=0.02)

    def test_recovers_after_a_stall(self):
        ft = FakeTime()
        ft.stall_at = 101.0
        self.check(ft)

    def test_abort(self):
        ft = FakeTime()
        n = []
        audio.stream(b'\xff' * 20000, lambda p: n.append(p), ft.clock, ft.sleep, lambda: ft.t > 100.2)
        self.assertLess(len(n) * audio.CHUNK, 20000 * 0.3)


@unittest.skipIf(os.name == 'nt', 'select() on pipes')
class SpeakerProcessTest(unittest.TestCase):
    def serve(self, messages, close_after=0.0):
        import threading
        r, w = os.pipe()
        got = []
        th = threading.Thread(target=audio.serve, args=(r, lambda p: got.extend(P.ReplyParser().feed(p))))
        th.daemon = True
        th.start()
        for delay, op, data in messages:
            time.sleep(delay)
            os.write(w, struct.pack('>BI', op, len(data)) + data)
        time.sleep(close_after)
        os.close(w)
        th.join(5)
        os.close(r)
        self.assertFalse(th.is_alive())
        return got

    def test_plays_everything_in_order(self):
        data = bytes(bytearray(i % 251 for i in range(3000)))
        got = self.serve([(0, audio.OP_PLAY, data)], close_after=0.5)
        self.assertEqual(b''.join(bytes(pl) for _, pl in got), data)

    def test_stop_flushes(self):
        got = self.serve([(0, audio.OP_PLAY, b'\x80' * 50000), (0.1, audio.OP_STOP, b'')], close_after=0.1)
        self.assertEqual(len(got[-1][1]), 0)                  # empty AUDIO = stop on the MCU
        self.assertLess(sum(len(pl) for _, pl in got), 50000 // 4)


class PhraseTest(unittest.TestCase):
    def test_phrases(self):
        self.assertEqual(voice.time_phrase(15, 0), ['tadaima', 'h15', 'choudo', 'desu'])
        self.assertEqual(voice.time_phrase(9, 7), ['tadaima', 'h9', 'm7', 'desu'])
        self.assertEqual(voice.chime_phrase(12), ['noon', 'oshirase'])
        self.assertEqual(voice.chime_phrase(0), ['h0', 'oshirase'])
        self.assertEqual(voice.CLIPS['h15'], u'午後3時')
        self.assertEqual(voice.temp_clip(55), 't40')
        self.assertEqual(voice.temp_clip(-3.4), 't-3')
        w = {'code': 61, 'temp': 7.6, 'max': 12.2, 'min': 3, 'rain': 34}
        self.assertEqual(voice.weather_phrase(w), ['tenki', 'wx_rain', 'kion', 't8', 'saikou', 't12',
                                                   'saitei', 't3', 'kousui', 'p30', 'desu'])
        self.assertEqual(voice.weather_phrase({}), [])

    def test_every_phrase_clip_exists(self):
        names = set()
        for h in range(24):
            names.update(voice.chime_phrase(h))
            for m in range(60):
                names.update(voice.time_phrase(h, m))
        for codes, clip in voice.WEATHER:
            for c in codes:
                names.update(voice.weather_phrase({'code': c, 'temp': 0, 'max': 40, 'min': -15, 'rain': 100}))
        self.assertFalse(names - set(voice.CLIPS))


def make_voice_dir(names=None, ms=500):
    d = tempfile.mkdtemp()
    rate = 11025
    names = names or list(voice.CLIPS)
    idx = {'rate': rate, 'speaker': 'test', 'credit': 'VOICEVOX:test', 'clips': {}}
    for n in names:
        with open(os.path.join(d, n + '.ul'), 'wb') as f:
            f.write(b'\x80' * (rate * ms // 1000))
        idx['clips'][n] = {'text': voice.CLIPS[n], 'ms': ms}
    with open(os.path.join(d, 'index.json'), 'w') as f:
        json.dump(idx, f)
    return d


class LibraryTest(unittest.TestCase):
    def setUp(self):
        self.dir = make_voice_dir(['h3', 'oshirase'], ms=200)

    def tearDown(self):
        shutil.rmtree(self.dir)

    def test_build_and_seconds(self):
        lib = voice.Library(self.dir)
        self.assertTrue(lib.available())
        self.assertEqual(lib.info()['clips'], 2)
        data = lib.build(['h3', 'missing', 'oshirase'])
        clip = 11025 * 200 // 1000
        self.assertEqual(len(data), 2 * clip + int(11025 * voice.GAP))
        self.assertAlmostEqual(lib.seconds(['h3', 'missing', 'oshirase']), 0.4 + voice.GAP)

    def test_missing_dir(self):
        lib = voice.Library(os.path.join(self.dir, 'nope'))
        self.assertFalse(lib.available())
        self.assertEqual(lib.build(['h3']), b'')


class Clock(object):
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class FakePlayer(object):
    def __init__(self, clk):
        self.clk = clk
        self.played = []

    def play(self, data, volume=100):
        self.played.append((self.clk.t, len(data), volume))

    def stop(self):
        pass

    def busy(self):
        return False


class SpeakerAppTest(unittest.TestCase):
    def setUp(self):
        self.dir = make_voice_dir(ms=600)

    def tearDown(self):
        shutil.rmtree(self.dir)

    def make(self, t, fw=4, speaker=True):
        cfg = load_config(None)
        cfg['show_ip_on_boot'] = False
        cfg['message_file'] = cfg['command_file'] = None
        cfg['transition'] = {'style': 'none', 'ms': 600}
        cfg['speaker'].update({'enabled': speaker, 'voice_dir': self.dir, 'volume': 50})
        clk = Clock(t)
        app = ClockApp(NullTransport(), cfg, clk)
        app.player = FakePlayer(clk)
        app.mcu = {'fw': fw, 'time': time.time()}
        return app, clk

    def run_app(self, app, clk, start, end, step=0.1):
        tones = []
        i = 0
        while start + i * step < end:
            clk.t = start + i * step + 0.002
            i += 1
            del app.t.sent[:]
            app.tick()
            for cmd, pl in P.ReplyParser().feed(b''.join(app.t.sent)):
                if cmd in (P.CMD_TONE, P.CMD_BUZZ):
                    hz, ms = struct.unpack('<HH', bytes(pl[:4]))
                    tones.append((round(clk.t - start, 1), cmd, hz, ms, bytearray(pl)[4:]))
        return tones

    def test_spoken_announcement_then_sine_pips(self):
        start = at('2026-12-06 14:59:45')
        app, clk = self.make(start)
        tones = self.run_app(app, clk, start, start + 16)
        self.assertEqual(len(app.player.played), 1)
        t, n, vol = app.player.played[0]
        dur = 2 * 0.6 + voice.GAP                       # 'h15' + 'oshirase'
        self.assertEqual(vol, 50)
        self.assertLessEqual(t + dur, start + 12 - 0.4)  # ends before the first pip at :57
        self.assertGreaterEqual(t, start + 5)            # not before :50
        self.assertEqual([x[:4] for x in tones], [(12.0, P.CMD_TONE, 440, 100), (13.0, P.CMD_TONE, 440, 100),
                                                  (14.0, P.CMD_TONE, 440, 100),
                                                  (15.0, P.CMD_TONE) + chime.HOUR_SPEAKER])
        self.assertEqual(tones[-1][4], bytearray([127, 1]))     # volume 50 % -> 127, fade

    def test_quiet_hours_no_voice(self):
        start = at('2026-12-06 22:59:45')
        app, clk = self.make(start)
        tones = self.run_app(app, clk, start, start + 16)
        self.assertEqual(app.player.played, [])
        self.assertEqual(tones, [])

    def test_old_firmware_uses_the_buzzer(self):
        start = at('2026-12-06 14:59:45')
        app, clk = self.make(start, fw=3)
        app.cfg['buzzer']['enabled'] = True
        tones = self.run_app(app, clk, start, start + 16)
        self.assertEqual(app.player.played, [])
        self.assertEqual([x[1] for x in tones], [P.CMD_BUZZ] * 4)

    def test_say_commands(self):
        app, clk = self.make(at('2026-12-06 09:07:30'))
        r = app.text_command('say time')
        self.assertEqual(r['say'], ['tadaima', 'h9', 'm7', 'desu'])
        self.assertEqual(len(app.player.played), 1)
        self.assertRaises(ValueError, app.command, 'say', {'what': 'weather'})   # no weather yet
        app.cfg['speaker']['enabled'] = False
        self.assertRaises(ValueError, app.command, 'say', {'what': 'time'})

    def test_chime_test_announces_first(self):
        t = at('2026-12-06 10:40:00')
        app, clk = self.make(t)
        app.command('chime')
        self.assertEqual(len(app.player.played), 1)
        kinds = [k for _, k in app.chime_events]
        self.assertEqual(kinds, ['pip', 'pip', 'pip', 'hour'])
        self.assertGreater(app.chime_events[0][0], t + 1.3)


class ProtocolTest(unittest.TestCase):
    def test_packets(self):
        (cmd, pl), = P.ReplyParser().feed(P.tone(880, 2000, 300, fade=True))
        self.assertEqual((cmd, bytes(pl)), (P.CMD_TONE, struct.pack('<HHBB', 880, 2000, 255, 1)))
        (cmd, pl), = P.ReplyParser().feed(P.audio(b'\x01' * 300))
        self.assertEqual((cmd, len(pl)), (P.CMD_AUDIO, 255))
        (cmd, pl), = P.ReplyParser().feed(P.audio(b''))
        self.assertEqual((cmd, len(pl)), (P.CMD_AUDIO, 0))


if __name__ == '__main__':
    unittest.main()
