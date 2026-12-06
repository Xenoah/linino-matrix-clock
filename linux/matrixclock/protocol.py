"""Serial protocol shared with the MCU firmware (see firmware/src/main.cpp)."""
from __future__ import absolute_import
import struct

CMD_FRAME = 0x01
CMD_BRIGHT = 0x02
CMD_TIME = 0x03
CMD_PING = 0x04
CMD_TEST = 0x05
CMD_POWER = 0x06
CMD_BUZZ = 0x07
CMD_GRAY = 0x08     # firmware v3+: 4-bit grayscale frame
CMD_FX = 0x09       # firmware v3+: grayscale on/off, fade-in / fade-out, plane slot length
CMD_TRANS = 0x0A    # firmware v3+: animate the next content on the MCU
CMD_SCROLL = 0x0B   # firmware v3+: smooth sub-pixel scrolling on the MCU
CMD_AUDIO = 0x0C    # firmware v4+: mu-law samples for the speaker on D6 (empty = stop)
CMD_TONE = 0x0D     # firmware v4+: sine tone on the speaker
CMD_STATUS = 0x84

ENGINE_FW = 3       # first firmware with the MCU rendering engine
AUDIO_FW = 4        # first firmware with the speaker output
# MCU transition effects (firmware/src/main.cpp FX_*)
EFFECTS = {'fade': 1, 'slide_up': 2, 'slide_down': 3, 'push_left': 4, 'dissolve': 5,
           'scan': 6, 'gravity': 7, 'crt': 8, 'curtain': 9}
SCROLL_MAX = 64     # columns in one scroll window


def _crc_table():
    t = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = ((c << 1) ^ 0x07) & 0xFF if c & 0x80 else (c << 1) & 0xFF
        t.append(c)
    return t


_CRC = _crc_table()


def crc8(data, crc=0):
    """CRC-8 (poly 0x07), table driven: the speaker stream needs ~11 KB/s on a 400 MHz MIPS."""
    t = _CRC
    for b in bytearray(data):
        crc = t[crc ^ b]
    return crc


def packet(cmd, payload=b''):
    payload = bytearray(payload)
    head = bytearray([cmd, len(payload)])
    return bytes(bytearray([0xA5, 0x5A]) + head + payload + bytearray([crc8(head + payload)]))


def frame(buf):
    return packet(CMD_FRAME, buf)


def brightness(level):
    return packet(CMD_BRIGHT, bytearray([max(0, min(15, int(level)))]))


def time_sync(seconds_of_day):
    return packet(CMD_TIME, struct.pack('<I', int(seconds_of_day) % 86400))


def ping():
    return packet(CMD_PING)


def test(pattern=0):
    return packet(CMD_TEST, bytearray([pattern]))


def power(on):
    return packet(CMD_POWER, bytearray([1 if on else 0]))


def buzz(hz, ms):
    """Tone on the MCU's buzzer pin; hz = 0 silences it."""
    return packet(CMD_BUZZ, struct.pack('<HH', max(0, min(65535, int(hz))), max(0, min(65535, int(ms)))))


def gray(levels, width):
    """levels: width*8 values 0..15, index x*8 + y (y = 0 top)."""
    out = bytearray()
    for x in range(width):
        for j in range(4):
            a = max(0, min(15, int(levels[x * 8 + 2 * j])))
            b = max(0, min(15, int(levels[x * 8 + 2 * j + 1])))
            out.append(a | b << 4)
    return packet(CMD_GRAY, out)


def fx(gray_on=True, fade_in=40, fade_out=160, slot_us=1000, subpixel_scroll=False):
    """Engine settings: grayscale planes on/off, per-pixel fade times (ms for 0 -> full), plane slot,
    sub-pixel (blended) scrolling. Fades never apply to scrolling text."""
    clip = lambda v, lo, hi: max(lo, min(hi, int(v)))  # noqa: E731
    return packet(CMD_FX, struct.pack('<BHHHB', 1 if gray_on else 0, clip(fade_in, 0, 5000),
                                      clip(fade_out, 0, 5000), clip(slot_us, 600, 4000),
                                      1 if subpixel_scroll else 0))


def trans(effect, ms, rows=0xFF, cols=None, width=32):
    """Animate from what the panel shows now to the content sent next.
    effect: name from EFFECTS (or its id); rows: 8-bit row mask; cols: iterable of column numbers."""
    eid = EFFECTS.get(effect, effect) if not isinstance(effect, int) else effect
    payload = bytearray(struct.pack('<BHB', int(eid), max(0, min(65535, int(ms))), rows & 0xFF))
    if cols is not None:
        mask = bytearray((width + 7) // 8)
        for c in cols:
            if 0 <= c < width:
                mask[c >> 3] |= 1 << (c & 7)
        payload += mask
    return packet(CMD_TRANS, payload)


def scroll(columns, offset256, speed):
    """Scroll window: screen column x shows window column x + offset256/256 + speed * t (px/s)."""
    cols = bytearray(columns)[:SCROLL_MAX]
    return packet(CMD_SCROLL, struct.pack('<hH', max(-32768, min(32767, int(round(speed * 16)))),
                                          max(0, min(65535, int(offset256)))) + cols)


def audio(samples):
    """mu-law samples (at most 255) for the MCU's speaker buffer; empty = stop and flush."""
    return packet(CMD_AUDIO, bytearray(samples)[:255])


def tone(hz, ms, volume=200, fade=False):
    """Sine tone on the speaker: volume 0..255, fade = decay to silence over `ms`."""
    return packet(CMD_TONE, struct.pack('<HHBB', max(0, min(65535, int(hz))), max(0, min(65535, int(ms))),
                                        max(0, min(255, int(volume))), 1 if fade else 0))


class ReplyParser(object):
    """Incremental parser for packets coming back from the MCU."""

    def __init__(self):
        self.buf = bytearray()

    def feed(self, data):
        self.buf += bytearray(data)
        out = []
        while True:
            i = self.buf.find(b'\xa5\x5a')
            if i < 0:
                del self.buf[:-1]
                return out
            del self.buf[:i]
            if len(self.buf) < 4:
                return out
            n = self.buf[3]
            if len(self.buf) < 5 + n:
                return out
            body = self.buf[2:4 + n]
            if crc8(body) == self.buf[4 + n]:
                out.append((self.buf[2], bytes(self.buf[4:4 + n])))
            del self.buf[:5 + n]


def parse_status(payload):
    p = bytearray(payload)
    if len(p) < 12:
        return None
    return {
        'fw': p[0], 'modules': p[1], 'ldr': p[2] | p[3] << 8,
        'frames': struct.unpack('<I', bytes(p[4:8]))[0],
        'crc_errors': p[8] | p[9] << 8, 'uptime_lo16': p[10] | p[11] << 8,
        'fps': p[12] | p[13] << 8 if len(p) >= 14 else None,
        'gray': bool(p[14]) if len(p) >= 15 else None,
        'render_us': p[15] | p[16] << 8 if len(p) >= 17 else None,   # slowest MCU frame in the last second
        'underruns': p[17] | p[18] << 8 if len(p) >= 21 else None,   # speaker buffer ran dry
        'audio_drops': p[19] | p[20] << 8 if len(p) >= 21 else None,  # sound packet did not fit
        'ram_free': p[21] | p[22] << 8 if len(p) >= 23 else None,     # stack never reached this much RAM
        'd6_duty': p[23] if len(p) >= 24 else None,                   # % of the last second the speaker pin read high
    }
