# -*- coding: utf-8 -*-
"""Speaker output for firmware v4+: G.711 mu-law codec and a paced streaming player.

The MCU plays 8-bit mu-law samples at 16 MHz / 1451 = 11027 Hz from a 512-byte
buffer and starts as soon as the first packet is in. The player sends a lead
(PREFILL) at once, then exactly as fast as the MCU plays, counting from when
the first packet has arrived (LAG), so the buffer never overflows (a packet
that does not fit is dropped whole) and a hiccup on Linux of up to ~30 ms is
inaudible.

On the board the stream runs in its own process (ProcPlayer, `python -m
matrixclock.audio <tty>`, niced): a render tick of the daemon holds the GIL
for up to ~25 ms, almost the whole lead, and a separate process is scheduled
by the kernel instead.
"""
from __future__ import absolute_import, division
import array
import os
import select
import struct
import subprocess
import sys
import threading
import time

from . import protocol

try:
    import audioop          # C, on the board (Python 2.7); gone from Python 3.13+
except ImportError:         # pragma: no cover - depends on the interpreter
    audioop = None

RATE = 16000000.0 / 1451    # MCU sample clock
CHUNK = 48                  # samples per packet (the MCU needs room for a whole one)
BUFFER = 511                # usable MCU stream buffer (512-byte ring)
PREFILL = 400               # lead kept in the MCU buffer (~36 ms; a sleep on the board can take 23 ms)
LAG = 0.003                 # first packet on the wire before the MCU starts (230400 baud)
SILENCE = b'\xff'           # mu-law zero

_BIAS, _CLIP = 0x84, 32635
_EXP = [0] * 256
for _i in range(1, 256):
    _EXP[_i] = len(bin(_i)) - 3       # floor(log2(i))


def lin2ulaw_sample(s):
    sign = 0x80 if s < 0 else 0
    if s < 0:
        s = -s
    s = min(s, _CLIP) + _BIAS
    exp = _EXP[(s >> 7) & 0xFF]
    mant = (s >> (exp + 3)) & 0x0F
    return ~(sign | (exp << 4) | mant) & 0xFF


def ulaw2lin_sample(u):
    u = ~u & 0xFF
    sign, exp, mant = u & 0x80, (u >> 4) & 7, u & 0x0F
    t = (((mant << 3) + _BIAS) << exp) - _BIAS
    return -t if sign else t


_DEC = [ulaw2lin_sample(u) for u in range(256)]


def encode(pcm16, gain=1.0):
    """Little-endian signed 16-bit mono PCM -> mu-law bytes."""
    if audioop is not None:
        if sys.byteorder == 'big':           # audioop works in native order (the AR9331 is big-endian)
            arr = array.array('h', bytes(pcm16))
            arr.byteswap()
            pcm16 = arr.tostring() if hasattr(arr, 'tostring') else arr.tobytes()
        if gain != 1.0:
            pcm16 = audioop.mul(pcm16, 2, gain)
        return audioop.lin2ulaw(pcm16, 2)
    data = bytearray(pcm16)
    out = bytearray(len(data) // 2)
    for i in range(len(out)):
        s = data[2 * i] | data[2 * i + 1] << 8
        if s >= 32768:
            s -= 65536
        s = int(s * gain)
        out[i] = lin2ulaw_sample(max(-32768, min(32767, s)))
    return bytes(out)


def scale(ulaw, volume):
    """Volume 0..100 applied to mu-law data."""
    if volume >= 100:
        return bytes(ulaw)
    g = max(0, volume) / 100.0
    if audioop is not None:
        return audioop.lin2ulaw(audioop.mul(audioop.ulaw2lin(bytes(ulaw), 2), 2, g), 2)
    return bytes(bytearray(lin2ulaw_sample(int(_DEC[u] * g)) for u in bytearray(ulaw)))


def stream(data, send, clock=time.time, sleep=time.sleep, abort=lambda: False):
    """Send mu-law `data` paced to the MCU's sample clock. Returns when the last packet is sent."""
    data = bytes(data)
    n = len(data)
    start = clock() + LAG
    sent = 0
    while sent < n and not abort():
        played = max(0.0, (clock() - start) * RATE)
        if played > sent:                       # we stalled and the MCU ran dry: start over from empty
            start = clock() - sent / RATE
            played = sent
        due = min(n, PREFILL + int(played))
        while sent < due:
            chunk = data[sent:sent + CHUNK]
            send(protocol.audio(chunk))
            sent += len(chunk)
        if sent < n:
            sleep(0.004)
    return sent


class Player(object):
    """Plays mu-law clips one after another on a background thread."""

    def __init__(self, send, clock=time.time, sleep=time.sleep):
        self.send = send
        self.clock = clock
        self.sleep = sleep
        self.queue = []
        self.cv = threading.Condition()
        self.cancel = False
        self.playing = False
        self.thread = None

    def play(self, data, volume=100):
        with self.cv:
            self.queue.append(scale(data, volume))
            self.cv.notify()
        if self.thread is None:
            self.thread = threading.Thread(target=self.run, name='audio')
            self.thread.daemon = True
            self.thread.start()

    def stop(self):
        with self.cv:
            self.queue = []
            self.cancel = True
        self.send(protocol.audio(b''))

    def busy(self):
        return self.playing or bool(self.queue)

    def run(self):
        while True:
            with self.cv:
                while not self.queue:
                    self.cv.wait()
                data = self.queue.pop(0)
                self.cancel = False
                self.playing = True
            try:
                stream(data, self.send, self.clock, self.sleep, lambda: self.cancel)
                # let the MCU finish what is in its buffer
                end = self.clock() + PREFILL / RATE
                while self.clock() < end and not self.cancel:
                    self.sleep(0.01)
            finally:
                self.playing = False


# ---------------------------------------------------------------- speaker process
OP_PLAY, OP_STOP = 1, 2


class Inbox(object):
    """Messages from the daemon on a pipe: >BI header (op, length) + data."""

    def __init__(self, fd):
        self.fd = fd
        self.buf = b''
        self.queue = []
        self.stopped = False
        self.closed = False

    def poll(self, timeout):
        """Wait up to `timeout` s (None = forever) for messages; doubles as stream()'s sleep."""
        ready = select.select([self.fd], [], [], timeout)[0]
        while ready:
            chunk = os.read(self.fd, 65536)
            if not chunk:                      # the daemon went away
                self.closed = self.stopped = True
                return
            self.buf += chunk
            self.parse()
            ready = select.select([self.fd], [], [], 0)[0]

    def parse(self):
        while len(self.buf) >= 5:
            op, n = struct.unpack('>BI', self.buf[:5])
            if len(self.buf) < 5 + n:
                return
            data, self.buf = self.buf[5:5 + n], self.buf[5 + n:]
            if op == OP_PLAY:
                self.queue.append(data)
            else:
                self.queue = []
                self.stopped = True


def serve(fd, write, clock=time.time):
    """Speaker process main loop: play what arrives on `fd`, write packets with `write`."""
    box = Inbox(fd)
    while not box.closed:
        if not box.queue:
            box.poll(None)
            if box.stopped and not box.closed:
                write(protocol.audio(b''))
                box.stopped = False
            continue
        data = box.queue.pop(0)
        box.stopped = False
        stream(data, write, clock, box.poll, lambda: box.stopped)
        if box.stopped:
            if not box.closed:
                write(protocol.audio(b''))
        else:                                  # let the MCU buffer drain before the next clip
            end = clock() + PREFILL / RATE + LAG
            while clock() < end and not box.stopped:
                box.poll(max(0.0, end - clock()))


def realtime(prio=10):
    """SCHED_FIFO for the speaker process (it sleeps every few ms, so it cannot hog the CPU)."""
    try:
        import ctypes
        import ctypes.util
        libc = ctypes.CDLL(ctypes.util.find_library('c') or None, use_errno=True)
        if libc.sched_setscheduler(0, 1, ctypes.byref(ctypes.c_int(prio))) == 0:
            return True
    except Exception:
        pass
    try:
        os.nice(-10)
    except OSError:
        pass
    return False


def child_main(path):
    realtime()                                 # wake up on time even while the daemon renders
    fd = os.open(path, os.O_WRONLY | os.O_NOCTTY)   # the daemon has set the port up

    def write(data):
        data = bytes(data)
        while data:
            try:
                data = data[os.write(fd, data):]
            except OSError as e:
                if e.errno not in (4, 11):
                    raise
    serve(sys.stdin.fileno(), write)


class ProcPlayer(object):
    """Player that streams from a separate process writing to the same serial port."""

    def __init__(self, path, start=False):
        self.path = path
        self.proc = None
        self.until = 0.0
        self.lock = threading.Lock()
        if start:
            self.spawn()

    def spawn(self):
        if self.proc is None or self.proc.poll() is not None:
            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            self.proc = subprocess.Popen([sys.executable, '-m', 'matrixclock.audio', self.path],
                                         cwd=root, stdin=subprocess.PIPE, close_fds=True)
        return self.proc

    def message(self, op, data=b''):
        with self.lock:
            try:
                p = self.spawn()
                p.stdin.write(struct.pack('>BI', op, len(data)) + bytes(data))
                p.stdin.flush()
            except (IOError, OSError):
                self.proc = None

    def play(self, data, volume=100):
        data = scale(data, volume)
        now = time.time()
        self.until = max(now, self.until) + len(data) / RATE + PREFILL / RATE + LAG
        self.message(OP_PLAY, data)

    def stop(self):
        self.until = 0.0
        self.message(OP_STOP)

    def busy(self):
        return time.time() < self.until


if __name__ == '__main__':
    child_main(sys.argv[1])
