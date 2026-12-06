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
CMD_STATUS = 0x84


def crc8(data, crc=0):
    for b in bytearray(data):
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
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
    }
