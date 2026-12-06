# -*- coding: utf-8 -*-
"""Screen transitions for a W x 8 one-bit LED matrix.

These run on Linux for firmware < v3. With the MCU rendering engine the same
names are animated on the MCU instead (grayscale, sub-pixel, ~140 fps; see
protocol.EFFECTS and firmware FX_*).

Every effect is a pure function effect(old, new, p, w) -> list of W column
bytes (bit0 = top row), where old is a frozen snapshot of the outgoing screen,
new is the live incoming screen and p goes 0 -> 1 over the transition.
"""
from __future__ import absolute_import, division
import random


def clamp(v, lo=0.0, hi=1.0):
    return lo if v < lo else hi if v > hi else v


def ease_in_out(p):
    return 2 * p * p if p < 0.5 else 1 - (-2 * p + 2) ** 2 / 2


def ease_out(p):
    return 1 - (1 - p) * (1 - p)


# ---------------------------------------------------------------- effects
_BAYER4 = [0, 8, 2, 10, 12, 4, 14, 6, 3, 11, 1, 9, 15, 7, 13, 5]


def fade(old, new, p, w):
    """Cross-fade, approximated in one bit with an ordered dither."""
    out = []
    for x in range(w):
        col = 0
        for y in range(8):
            src = new if (_BAYER4[(y & 3) * 4 + (x & 3)] + 0.5) / 16.0 < p else old
            col |= src[x] & (1 << y)
        out.append(col)
    return out


def slide_up(old, new, p, w):
    """The old screen is pushed up and out by the new one rising from below."""
    k = int(round(ease_in_out(p) * 8))
    return [((o >> k) | (n << (8 - k))) & 0xFF for o, n in zip(old, new)]


def slide_down(old, new, p, w):
    k = int(round(ease_in_out(p) * 8))
    return [((o << k) | (n >> (8 - k))) & 0xFF for o, n in zip(old, new)]


def push_left(old, new, p, w):
    """Both screens move left together, like a carousel."""
    k = int(round(ease_in_out(p) * w))
    both = list(old) + list(new)
    return both[k:k + w]


def dissolve(old, new, p, w):
    """Pixels flip one by one in a fixed random order."""
    order = _order(w)
    n = int(p * len(order))
    out = list(old)
    for i in order[:n]:
        x, y = divmod(i, 8)
        bit = 1 << y
        out[x] = (out[x] | bit) if new[x] & bit else (out[x] & ~bit & 0xFF)
    return out


def scan(old, new, p, w):
    """A bright scan line sweeps left to right, leaving the new screen behind it."""
    bar = int(ease_in_out(p) * (w + 2)) - 1
    out = []
    for x in range(w):
        out.append(new[x] if x < bar else 0xFF if x == bar else old[x])
    return out


def gravity(old, new, p, w):
    """Columns of the old screen fall off the bottom one after another,
    then the new screen's columns drop in from the top and land."""
    out = []
    stagger = _stagger(w)
    for x in range(w):
        t = clamp((p - stagger[x] * 0.35) / 0.65)
        if t < 0.5:
            s = t * 2
            fall = int(s * s * 9)                      # accelerate downwards
            out.append((old[x] << fall) & 0xFF if fall < 8 else 0)
        else:
            s = (t - 0.5) * 2
            off = int(round(8 * (1 - s * s)))          # fall in, land at s = 1
            out.append(new[x] >> off if off < 8 else 0)
    return out


def crt(old, new, p, w):
    """Old CRT TV: the picture collapses to a line, the line to a dot,
    then the new picture opens back up the same way."""
    if p < 0.5:
        src, q = old, p * 2            # 0 -> 1 = switching off
    else:
        src, q = new, (1 - p) * 2      # 1 -> 0 = switching on
    if q < 0.6:                        # squash vertically towards rows 3-4
        s = max(0.13, 1 - q / 0.6)
        if s <= 0.2:                   # it has become a bright line
            return [0x18] * w
        table = _squash_table(int(round(s * 32)))
        return [table[c] for c in src]
    half = (1 - (q - 0.6) / 0.4) * w / 2.0     # the line shrinks to the centre
    c = (w - 1) / 2.0
    return [0x18 if abs(x - c) <= max(half, 0.5) else 0 for x in range(w)]


def curtain(old, new, p, w):
    """Two lit edges close from the sides, then open again on the new screen."""
    c = (w - 1) / 2.0
    out = []
    if p < 0.5:
        reach = ease_in_out(p * 2) * (c + 2) - 1   # how far the curtains have come in (-1 = off screen)
        for x in range(w):
            d = min(x, w - 1 - x)
            out.append(0xFF if abs(d - reach) < 0.75 else 0 if d < reach else old[x])
    else:
        radius = ease_in_out((p - 0.5) * 2) * (c + 1)
        for x in range(w):
            d = abs(x - c)
            out.append(0xFF if abs(d - radius) < 0.75 else new[x] if d < radius else 0)
    return out


EFFECTS = {
    'fade': fade,
    'gravity': gravity,
    'crt': crt,
    'scan': scan,
    'dissolve': dissolve,
    'slide_up': slide_up,
    'slide_down': slide_down,
    'push_left': push_left,
    'curtain': curtain,
}
NAMES = sorted(EFFECTS)

_orders = {}
_staggers = {}
_squash = {}


def _squash_table(k):
    """Column byte -> the same column squashed to k/32 of its height around rows 3-4 (cached)."""
    if k not in _squash:
        s = k / 32.0
        rows = [int(round(3.5 + (y - 3.5) / s)) for y in range(8)]
        table = []
        for v in range(256):
            col = 0
            for y, r in enumerate(rows):
                if 0 <= r < 8 and v >> r & 1:
                    col |= 1 << y
            table.append(col)
        _squash[k] = table
    return _squash[k]


def _order(w):
    if w not in _orders:
        o = list(range(w * 8))
        random.Random(7).shuffle(o)
        _orders[w] = o
    return _orders[w]


def _stagger(w):
    """0..1 start delay per column: a fixed shuffle so columns fall in a lively order."""
    if w not in _staggers:
        idx = list(range(w))
        random.Random(3).shuffle(idx)
        _staggers[w] = [i / float(max(1, w - 1)) for i in idx]
    return _staggers[w]


def warm_up():
    """Build the crt lookup tables up front (~0.3 s on the AR9331) so no frame stalls later."""
    for k in range(6, 33):
        _squash_table(k)


def pick(style, last=None, rnd=random):
    """'random' -> any effect except the previous one; 'none' -> None; else that effect."""
    if style == 'none':
        return None
    if style in EFFECTS:
        return style
    choices = [n for n in NAMES if n != last] or NAMES
    return rnd.choice(choices)


def apply(name, old, new, p):
    w = len(new)
    old = list(old) + [0] * (w - len(old))
    return EFFECTS[name](old[:w], list(new), clamp(p), w)
