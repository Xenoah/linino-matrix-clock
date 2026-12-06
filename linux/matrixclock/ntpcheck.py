# -*- coding: utf-8 -*-
"""Periodic clock-accuracy check against NICT (JST) with backup NTP servers.

Every check sends a few SNTP requests, keeps the sample with the smallest
round-trip delay, and records how far the local clock is from the server:

  offset   server time - local time (+ = local clock is behind)
  delay    network round trip; the true offset lies within +-delay/2
  jitter   spread of the offsets of the samples in this check
  drift    how fast the local clock gained (+) or lost (-) since the previous
           check, in ppm (ntpd keeps steering it, so this shows its residual)
  grade    excellent <= 10 ms < good <= 50 ms < fair <= 200 ms < poor

It only measures - the system clock is left to OpenWrt's ntpd.

  python ntpcheck.py               # check once and print the result
  python ntpcheck.py --report      # statistics of the recorded checks
"""
from __future__ import absolute_import, division, print_function
import json
import os
import socket
import struct
import threading
import time

NTP_DELTA = 2208988800  # 1900-01-01 -> 1970-01-01

DEFAULTS = {
    'enabled': True,
    'interval': 600,                       # seconds between checks
    'first_delay': 30,                     # wait for the network after boot
    'primary': ['ntp.nict.jp'],            # NICT, Japan Standard Time
    'backup': ['ntp.jst.mfeed.ad.jp', 'time.cloudflare.com', 'time.google.com'],
    'addresses_per_host': 2,               # try this many IPs of one host name
    'samples': 4,
    'timeout': 2.0,
    'log': '/tmp/matrix-clock/ntp.log',    # one human-readable line per check
    'state': '/tmp/matrix-clock/ntp.json', # history + statistics
    'history': 1008,                       # keep 7 days of 10-minute checks
}

GRADES = ((10.0, 'excellent'), (50.0, 'good'), (200.0, 'fair'))


def grade(offset_ms):
    a = abs(offset_ms)
    for limit, name in GRADES:
        if a <= limit:
            return name
    return 'poor'


def to_ntp(t):
    sec = int(t)
    return ((sec + NTP_DELTA) << 32) | int((t - sec) * 4294967296.0)


def from_ntp(v):
    return (v >> 32) - NTP_DELTA + (v & 0xFFFFFFFF) / 4294967296.0


class NtpError(Exception):
    pass


def sntp_sample(addr, timeout=2.0, clock=time.time):
    """One SNTP exchange with addr (ip, port). Returns a dict with offset/delay in seconds."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        t1 = clock()
        tx = to_ntp(t1)
        req = struct.pack('!B39xQ', (0 << 6) | (4 << 3) | 3, tx)   # LI=0, VN=4, mode=client
        s.sendto(req, addr)
        while True:
            data, src = s.recvfrom(512)
            t4 = clock()
            if src[0] == addr[0] and len(data) >= 48:
                break
    except socket.timeout:
        raise NtpError('timeout')
    except socket.error as e:
        raise NtpError(str(e))
    finally:
        s.close()
    b0, stratum = struct.unpack('!BB', data[:2])
    li, mode = b0 >> 6, b0 & 7
    orig, recv, xmit = struct.unpack('!QQQ', data[24:48])
    if mode != 4:
        raise NtpError('bad mode %d' % mode)
    if stratum == 0:
        raise NtpError('kiss-o-death %r' % data[12:16])
    if li == 3 or stratum > 15:
        raise NtpError('server not synchronised')
    if orig != tx:
        raise NtpError('reply does not match request')
    if xmit == 0:
        raise NtpError('empty transmit time')
    t2, t3 = from_ntp(recv), from_ntp(xmit)
    return {
        'offset': ((t2 - t1) + (t3 - t4)) / 2.0,
        'delay': (t4 - t1) - (t3 - t2),
        'stratum': stratum,
        'local': t4,
    }


def resolve(host, limit):
    seen = []
    for info in socket.getaddrinfo(host, 123, socket.AF_INET, socket.SOCK_DGRAM):
        ip = info[4][0]
        if ip not in seen:
            seen.append(ip)
    return seen[:limit]


def check(cfg, clock=time.time, sample=sntp_sample):
    """Measure against the primary servers, falling back to the backups. Returns a result dict."""
    errors = []
    for role, hosts in (('primary', cfg['primary']), ('backup', cfg['backup'])):
        for host in hosts:
            try:
                ips = resolve(host, cfg['addresses_per_host'])
            except socket.error as e:
                errors.append('%s: dns %s' % (host, e))
                continue
            for ip in ips:
                got = []
                for i in range(cfg['samples']):
                    try:
                        got.append(sample((ip, 123), cfg['timeout'], clock))
                    except NtpError as e:
                        err = str(e)
                        if 'kiss' in err or 'synchronised' in err:
                            break
                    if i + 1 < cfg['samples']:
                        time.sleep(0.25)
                if not got:
                    errors.append('%s (%s): %s' % (host, ip, err))
                    continue
                best = min(got, key=lambda g: g['delay'])
                offs = [g['offset'] for g in got]
                mean = sum(offs) / len(offs)
                jitter = (sum((o - mean) ** 2 for o in offs) / len(offs)) ** 0.5
                off_ms = best['offset'] * 1000.0
                return {
                    'time': best['local'],
                    'ok': True,
                    'role': role,
                    'server': host,
                    'ip': ip,
                    'stratum': best['stratum'],
                    'offset_ms': round(off_ms, 3),
                    'delay_ms': round(best['delay'] * 1000.0, 3),
                    'jitter_ms': round(jitter * 1000.0, 3),
                    'samples': len(got),
                    'grade': grade(off_ms),
                    'errors': errors,
                }
    return {'time': clock(), 'ok': False, 'errors': errors}


# ---------------------------------------------------------------- recording
def load_state(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (IOError, OSError, ValueError):
        return {'history': []}


def record(cfg, res):
    """Add drift vs. the previous good check, append to the log and the state file. Returns res."""
    state = load_state(cfg['state'])
    hist = state.get('history', [])
    prev = None
    for h in reversed(hist):
        if h.get('ok'):
            prev = h
            break
    if res['ok'] and prev and res['time'] - prev['time'] > 60:
        res['drift_ppm'] = round((prev['offset_ms'] - res['offset_ms']) / 1000.0
                                 / (res['time'] - prev['time']) * 1e6, 2)
    hist.append(res)
    del hist[:-cfg['history']]
    state['history'] = hist
    for path in (cfg['log'], cfg['state']):
        d = os.path.dirname(path)
        if d and not os.path.isdir(d):
            os.makedirs(d)
    tmp = cfg['state'] + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(state, f)
    if os.name == 'nt' and os.path.exists(cfg['state']):
        os.remove(cfg['state'])   # Windows rename does not replace
    os.rename(tmp, cfg['state'])
    with open(cfg['log'], 'a') as f:
        f.write(format_line(res) + '\n')
    trim_log(cfg['log'], cfg['history'])
    return res


def trim_log(path, keep):
    try:
        with open(path) as f:
            lines = f.readlines()
        if len(lines) > keep + 100:
            with open(path, 'w') as f:
                f.writelines(lines[-keep:])
    except (IOError, OSError):
        pass


def format_line(res):
    stamp = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(res['time']))
    if not res['ok']:
        return '%s  FAILED  %s' % (stamp, '; '.join(res['errors']) or 'no servers')
    line = '%s  %-9s offset %+8.2f ms (+-%.1f)  delay %6.2f ms  jitter %5.2f ms  st%d  %s%s %s' % (
        stamp, res['grade'], res['offset_ms'], res['delay_ms'] / 2.0, res['delay_ms'],
        res['jitter_ms'], res['stratum'], res['server'],
        '' if res['role'] == 'primary' else ' [backup]', res['ip'])
    if 'drift_ppm' in res:
        line += '  drift %+.2f ppm' % res['drift_ppm']
    return line


def summarize(hist, since=None):
    rows = [h for h in hist if since is None or h['time'] >= since]
    good = [h for h in rows if h.get('ok')]
    out = {'checks': len(rows), 'failed': len(rows) - len(good)}
    if good:
        offs = [h['offset_ms'] for h in good]
        out.update({
            'mean_ms': sum(offs) / len(offs),
            'mean_abs_ms': sum(abs(o) for o in offs) / len(offs),
            'max_abs_ms': max(abs(o) for o in offs),
            'rms_ms': (sum(o * o for o in offs) / len(offs)) ** 0.5,
            'backup_used': sum(1 for h in good if h['role'] != 'primary'),
            'grades': dict((g, sum(1 for h in good if h['grade'] == g))
                           for g in ('excellent', 'good', 'fair', 'poor')),
        })
    return out


def report(cfg, out=None):
    import sys
    out = out or sys.stdout
    hist = load_state(cfg['state']).get('history', [])
    if not hist:
        out.write('no checks recorded yet (%s)\n' % cfg['state'])
        return
    now = time.time()
    for label, since in (('last 1 h', now - 3600), ('last 24 h', now - 86400), ('all', None)):
        s = summarize(hist, since)
        if not s['checks']:
            continue
        out.write('%-9s %4d checks, %d failed' % (label, s['checks'], s['failed']))
        if 'mean_ms' in s:
            out.write(', mean %+.2f ms, mean|x| %.2f ms, max|x| %.2f ms, rms %.2f ms, backup %d'
                      % (s['mean_ms'], s['mean_abs_ms'], s['max_abs_ms'], s['rms_ms'], s['backup_used']))
            out.write('\n          grades: %s' % ', '.join('%s %d' % (g, s['grades'][g])
                                                       for g in ('excellent', 'good', 'fair', 'poor')))
        out.write('\n')
    out.write('latest:\n')
    for h in hist[-6:]:
        out.write('  ' + format_line(h) + '\n')


# ---------------------------------------------------------------- background
class NtpMonitor(threading.Thread):
    """Runs check() + record() every cfg['interval'] seconds in the clock daemon."""

    def __init__(self, cfg):
        threading.Thread.__init__(self)
        self.daemon = True
        self.cfg = cfg
        self.last = None

    def run(self):
        time.sleep(self.cfg['first_delay'])
        while True:
            started = time.time()
            try:
                self.last = record(self.cfg, check(self.cfg))
            except Exception as e:   # never let the monitor kill the clock
                try:
                    with open(self.cfg['log'], 'a') as f:
                        f.write('%s  ERROR  %r\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), e))
                except Exception:
                    pass
            time.sleep(max(1.0, self.cfg['interval'] - (time.time() - started)))


def config_from(app_cfg):
    cfg = dict(DEFAULTS)
    cfg.update((app_cfg or {}).get('ntp_check', {}))
    return cfg
