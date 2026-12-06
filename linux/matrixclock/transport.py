"""Where frames go: the MCU over a serial port, or a terminal simulator."""
from __future__ import absolute_import, print_function
import os
import sys

from . import protocol


class Transport(object):
    def write(self, data):
        raise NotImplementedError

    def read(self):
        return b''

    def close(self):
        pass


class SerialTTY(Transport):
    """Raw termios serial (Linux, e.g. /dev/ttyATH0 on the Linino). No pyserial needed."""

    def __init__(self, path, baud):
        import termios
        speed = getattr(termios, 'B%d' % baud)
        self.fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        attrs = termios.tcgetattr(self.fd)
        attrs[0] = 0                                                   # iflag
        attrs[1] = 0                                                   # oflag
        attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL       # cflag
        attrs[3] = 0                                                   # lflag
        attrs[4] = attrs[5] = speed
        attrs[6][termios.VMIN] = 0
        attrs[6][termios.VTIME] = 0
        termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
        termios.tcflush(self.fd, termios.TCIOFLUSH)
        # blocking writes: one write() of a packet is atomic in the tty layer, so the
        # speaker process (audio.py) can write to the same port without splitting packets;
        # reads still return at once (VMIN = VTIME = 0)
        import fcntl
        fcntl.fcntl(self.fd, fcntl.F_SETFL, fcntl.fcntl(self.fd, fcntl.F_GETFL) & ~os.O_NONBLOCK)
        self.path = path

    def write(self, data):
        data = bytes(data)
        while data:
            try:
                n = os.write(self.fd, data)
                data = data[n:]
            except OSError as e:
                if e.errno not in (4, 11):  # EINTR, EAGAIN
                    raise

    def read(self):
        try:
            return os.read(self.fd, 256)
        except OSError:
            return b''

    def close(self):
        os.close(self.fd)


class PySerial(Transport):
    """pyserial-backed port (Windows/macOS, e.g. COM19 = the board's USB CDC)."""

    def __init__(self, path, baud):
        import serial
        self.s = serial.Serial(path, baud, timeout=0, write_timeout=1)

    def write(self, data):
        self.s.write(data)

    def read(self):
        return self.s.read(256)

    def close(self):
        self.s.close()


class TerminalSim(Transport):
    """Renders received frames in the terminal (for development without hardware)."""

    def __init__(self, width=32, stream=None, ansi=True):
        self.w = width
        self.out = stream or sys.stdout
        self.ansi = ansi
        self.parser = protocol.ReplyParser()
        self.brightness = None
        self.first = True

    def write(self, data):
        for cmd, payload in self.parser.feed(data):
            if cmd == protocol.CMD_FRAME:
                self.draw(bytearray(payload))
            elif cmd == protocol.CMD_BRIGHT:
                self.brightness = bytearray(payload)[0]

    def draw(self, cols):
        lines = [''.join(u'\u2588\u2588' if cols[x] >> y & 1 else u'\u00b7 ' for x in range(len(cols)))
                 for y in range(8)]
        text = u'\n'.join(lines) + u'\n  brightness=%s\n' % self.brightness
        if self.ansi and not self.first:
            text = u'\x1b[10A' + text
        self.first = False
        try:
            self.out.write(text)
        except UnicodeEncodeError:
            self.out.write(text.replace(u'\u2588', '#').replace(u'\u00b7', '.'))
        self.out.flush()


class NullTransport(Transport):
    def __init__(self):
        self.sent = []

    def write(self, data):
        self.sent.append(data)


def open_transport(port, baud=230400, width=32):
    if port == 'sim':
        return TerminalSim(width)
    if port == 'null':
        return NullTransport()
    try:
        import termios  # noqa: F401
        return SerialTTY(port, baud)
    except ImportError:
        return PySerial(port, baud)
