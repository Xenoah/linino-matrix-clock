"""1-bit framebuffer for an N x 8 matrix. buf[x] holds column x, bit0 = top row."""
from __future__ import absolute_import
from .font import glyph


class Canvas(object):
    def __init__(self, width=32, height=8):
        self.w, self.h = width, height
        self.buf = bytearray(width)

    def clear(self):
        for i in range(self.w):
            self.buf[i] = 0

    def copy(self):
        c = Canvas(self.w, self.h)
        c.buf[:] = self.buf
        return c

    def set(self, x, y, on=True):
        if 0 <= x < self.w and 0 <= y < self.h:
            if on:
                self.buf[x] |= 1 << y
            else:
                self.buf[x] &= ~(1 << y) & 0xFF

    def hline(self, x0, x1, y):
        for x in range(max(0, x0), min(self.w, x1)):
            self.set(x, y)

    def blit_column(self, x, bits, dy=0, clip=(0, 8)):
        """OR a column into x, shifted vertically by dy (+ = down), clipped to rows [clip)."""
        if not 0 <= x < self.w:
            return
        v = (bits << dy) if dy >= 0 else (bits >> -dy)
        mask = 0
        for r in range(clip[0], clip[1]):
            mask |= 1 << r
        self.buf[x] |= v & mask & 0xFF

    def draw_glyph(self, x, cols, dy=0, clip=(0, 8)):
        for i, c in enumerate(cols):
            self.blit_column(x + i, c, dy, clip)
        return len(cols)

    @staticmethod
    def text_width(text, spacing=1, proportional=True):
        if not text:
            return 0
        return sum(len(glyph(ch, proportional)) for ch in text) + spacing * (len(text) - 1)

    def draw_text(self, x, text, dy=0, spacing=1, proportional=True, clip=(0, 8)):
        for ch in text:
            x += self.draw_glyph(x, glyph(ch, proportional), dy, clip) + spacing
        return x

    def to_bytes(self):
        return bytes(self.buf)

    def ascii(self, on='#', off='.'):
        return '\n'.join(''.join(on if self.buf[x] >> y & 1 else off for x in range(self.w))
                         for y in range(self.h))
