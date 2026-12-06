# -*- coding: utf-8 -*-
"""Hourly time signal (時報): "pip pip pip - poon" like the NHK radio signal.

Three short 440 Hz pips at hh:59:57, :58 and :59, then a long 880 Hz tone
exactly on the hour. The clock follows NICT via NTP and the Linux loop wakes
on the frame grid, so each tone leaves within a few ms of the second.
With a speaker (firmware v4+) the tones are sines, the hour tone rings out
for two seconds, and a recorded voice announces the hour first
("午後3時をお知らせします", ending just before the pips).
Without a buzzer or speaker the panel shows it: the seconds blink with each pip and a
light sweeps across on the hour.
"""
from __future__ import absolute_import, division

DEFAULTS = {
    'enabled': True,
    'sound': 'pips',         # pips = pip pip pip poon | single = poon only | none
    'visual': True,          # blink the seconds on the pips, sweep a light across on the hour
    'voice': True,           # announce the hour before the pips (speaker + voice clips)
    'half_hour': False,      # also a short tone + sweep at hh:30
    'quiet_from': '22:00',   # no sound in this window (the panel still shows it)
    'quiet_to': '07:00',
}

PIP = (440, 100)             # Hz, ms
HOUR = (880, 1000)
HALF = (880, 150)
HOUR_SPEAKER = (880, 2000)   # on the speaker: a fading 'poon'
ANNOUNCE_AT = 50             # hh:59:50 schedule the spoken announcement


def hm_minutes(s):
    h, m = s.split(':')
    return int(h) * 60 + int(m)


def in_window(lt, start, end):
    """Is the local time inside [start, end) given as 'HH:MM' (may wrap past midnight)?"""
    m = lt.tm_hour * 60 + lt.tm_min
    a, z = hm_minutes(start), hm_minutes(end)
    if a == z:
        return False
    return (a <= m or m < z) if a > z else (a <= m < z)


def sequence(base):
    """The full signal starting with the first pip at `base` (seconds)."""
    return [(base, 'pip'), (base + 1, 'pip'), (base + 2, 'pip'), (base + 3, 'hour')]


def due(lt, second, cfg):
    """Events to queue when local time `lt` (second start = `second`) begins."""
    if not cfg.get('enabled'):
        return []
    if lt.tm_min == 59 and lt.tm_sec == 57:
        return sequence(second)
    if cfg.get('voice') and lt.tm_min == 59 and lt.tm_sec == ANNOUNCE_AT:
        return [(second, 'announce')]
    if cfg.get('half_hour') and lt.tm_min == 30 and lt.tm_sec == 0:
        return [(second, 'half')]
    return []
