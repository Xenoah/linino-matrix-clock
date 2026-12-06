#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Make the clock's speech clips with a VOICEVOX engine (run on a PC, once).

  python tools/make_voice.py                       # ずんだもん (speaker 3) -> linux/voice/
  python tools/make_voice.py --speaker 2           # 四国めたん
  python tools/make_voice.py --list                # speaker ids
  sh linux/install.sh                              # copies linux/voice/ to the board

Start VOICEVOX (the app or the engine) first; it listens on 127.0.0.1:50021.
Every clip is synthesised at 11025 Hz mono, normalised with one common gain
and stored as raw G.711 mu-law (~11 KB per second). The clip list lives in
linux/matrixclock/voice.py. Please keep the VOICEVOX / character terms:
credit e.g. "VOICEVOX:ずんだもん" when you publish recordings.
"""
from __future__ import print_function
import argparse
import io
import json
import os
import struct
import sys
import time
import wave
from urllib.parse import urlencode
from urllib.request import Request, urlopen

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'linux'))
from matrixclock import audio, voice  # noqa: E402

RATE = 11025


def call(engine, path, params, body=None):
    url = '%s%s?%s' % (engine, path, urlencode(params))
    data = None if body is None else json.dumps(body).encode('utf-8')
    req = Request(url, data=data if data is not None else b'', method='POST',
                  headers={'Content-Type': 'application/json'})
    with urlopen(req, timeout=60) as r:
        return r.read()


def synth(engine, speaker, text, speed):
    q = json.loads(call(engine, '/audio_query', {'text': text, 'speaker': speaker}).decode('utf-8'))
    q.update({'outputSamplingRate': RATE, 'outputStereo': False, 'speedScale': speed,
              'prePhonemeLength': 0.03, 'postPhonemeLength': 0.05})
    wav = call(engine, '/synthesis', {'speaker': speaker}, q)
    with wave.open(io.BytesIO(wav)) as w:
        assert w.getsampwidth() == 2 and w.getnchannels() == 1 and w.getframerate() == RATE, w.getparams()
        return w.readframes(w.getnframes())


def peak(pcm):
    n = len(pcm) // 2
    return max(abs(v) for v in struct.unpack('<%dh' % n, pcm)) if n else 0


def speakers(engine):
    with urlopen(engine + '/speakers', timeout=10) as r:
        return json.loads(r.read().decode('utf-8'))


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--engine', default='http://127.0.0.1:50021')
    ap.add_argument('--speaker', type=int, default=3, help='style id (3 = ずんだもん ノーマル)')
    ap.add_argument('--speed', type=float, default=1.05)
    ap.add_argument('--out', default=os.path.join(HERE, '..', 'linux', 'voice'))
    ap.add_argument('--list', action='store_true')
    args = ap.parse_args()

    sp = speakers(args.engine)
    if args.list:
        for s in sp:
            print(s['name'], ', '.join('%s=%d' % (st['name'], st['id']) for st in s['styles']))
        return
    name, style = next(((s['name'], st['name']) for s in sp for st in s['styles'] if st['id'] == args.speaker),
                       ('?', '?'))
    print('speaker: %s (%s), %d clips' % (name, style, len(voice.CLIPS)))
    pcm = {}
    for i, (clip, text) in enumerate(sorted(voice.CLIPS.items())):
        pcm[clip] = synth(args.engine, args.speaker, text, args.speed)
        sys.stdout.write('\r%3d/%d %-16s' % (i + 1, len(voice.CLIPS), clip))
        sys.stdout.flush()
    print()
    gain = 0.89 * 32767 / max(1, max(peak(p) for p in pcm.values()))   # one gain for all: even loudness
    os.makedirs(args.out, exist_ok=True)
    for f in os.listdir(args.out):
        if f.endswith('.ul'):
            os.remove(os.path.join(args.out, f))
    index = {'rate': RATE, 'speaker': '%s（%s）' % (name, style), 'credit': 'VOICEVOX:%s' % name,
             'made': time.strftime('%Y-%m-%d'), 'clips': {}}
    total = 0
    for clip, p in pcm.items():
        ul = audio.encode(p, gain)
        with open(os.path.join(args.out, clip + '.ul'), 'wb') as f:
            f.write(ul)
        index['clips'][clip] = {'text': voice.CLIPS[clip], 'ms': int(len(ul) * 1000 / RATE)}
        total += len(ul)
    with open(os.path.join(args.out, 'index.json'), 'w', encoding='utf-8') as f:
        json.dump(index, f, ensure_ascii=False, indent=1, sort_keys=True)
    print('wrote %d clips, %.0f KB, %.0f s of speech -> %s' % (len(pcm), total / 1024.0, total / RATE,
                                                               os.path.abspath(args.out)))


if __name__ == '__main__':
    main()
