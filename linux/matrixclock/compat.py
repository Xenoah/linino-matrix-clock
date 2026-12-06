# -*- coding: utf-8 -*-
"""Python 2 / 3 text helpers (the board runs Python 2.7.3)."""
from __future__ import absolute_import

try:
    TEXT = unicode  # noqa: F821  Python 2
except NameError:
    TEXT = str


def to_text(v):
    """Any value -> text (unicode on Python 2) without UnicodeEncodeError."""
    if isinstance(v, TEXT):
        return v
    if isinstance(v, bytes):
        return v.decode('utf-8', 'replace')
    return TEXT(v)


def ascii_only(v, repl='?'):
    """Text for the LED font: printable ASCII plus the degree sign."""
    out = []
    for ch in to_text(v):
        o = ord(ch)
        out.append(str(ch) if 32 <= o < 127 else (chr(176) if o == 176 else repl))
    return ''.join(out)
