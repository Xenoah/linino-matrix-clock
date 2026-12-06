# -*- coding: utf-8 -*-
"""Network monitor: router / internet ping, DNS and Wi-Fi signal once a minute.

Keeps 24 h of samples in memory for the web UI, logs up/down events to
/tmp/matrix-clock/net.log and tells the clock when the internet is down.
"""
from __future__ import absolute_import, division
import os
import re
import socket
import subprocess
import sys
import threading
import time

DEFAULTS = {
    'enabled': True,
    'interval': 60,
    'targets': ['1.1.1.1', '8.8.8.8'],   # internet: first one that answers counts
    'dns_host': 'ntp.nict.jp',
    'count': 3,
    'down_after': 2,                      # consecutive failed checks before "down"
    'iface': 'wlan0',
    'history': 1440,                      # 24 h of 1-minute samples
    'log': '/tmp/matrix-clock/net.log',
}

_RX = re.compile(r'(\d+) packets transmitted, (\d+) (?:packets )?received')
_RTT = re.compile(r'min/avg/max(?:/mdev)? = [\d.]+/([\d.]+)/')


def parse_ping(out):
    """busybox / iputils ping summary -> (loss 0..1, avg ms or None)."""
    m = _RX.search(out)
    if not m:
        return 1.0, None
    sent, got = int(m.group(1)), int(m.group(2))
    r = _RTT.search(out)
    return (1.0 - got / float(sent)) if sent else 1.0, (float(r.group(1)) if r and got else None)


def parse_wireless(text, iface='wlan0'):
    """/proc/net/wireless -> (link quality, signal dBm) or (None, None)."""
    for line in text.splitlines():
        if line.strip().startswith(iface + ':'):
            f = line.split(':', 1)[1].split()
            try:
                return float(f[1].rstrip('.')), float(f[2].rstrip('.'))
            except (IndexError, ValueError):
                break
    return None, None


def parse_route(text, byteorder=sys.byteorder):
    """/proc/net/route -> default gateway IP or None. The kernel prints the address
    as a host-order integer: reversed on little-endian, as-is on the big-endian AR9331."""
    for line in text.splitlines()[1:]:
        f = line.split()
        if len(f) > 2 and f[1] == '00000000':
            g = int(f[2], 16)
            octets = [g >> 24 & 255, g >> 16 & 255, g >> 8 & 255, g & 255]
            if byteorder == 'little':
                octets.reverse()
            return '%d.%d.%d.%d' % tuple(octets)
    return None


def read(path):
    try:
        with open(path) as f:
            return f.read()
    except (IOError, OSError):
        return ''


def ping(host, count=3):
    try:
        p = subprocess.Popen(['ping', '-c', str(count), '-W', '2', host],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        out = p.communicate()[0]
        return parse_ping(out.decode('ascii', 'replace') if isinstance(out, bytes) else out)
    except OSError:
        return 1.0, None


def dns_ok(host):
    try:
        socket.gethostbyname(host)
        return True
    except socket.error:
        return False


class NetMonitor(threading.Thread):
    def __init__(self, cfg, on_change=None, probe=None):
        threading.Thread.__init__(self)
        self.daemon = True
        self.cfg = cfg
        self.on_change = on_change        # called with (online, sample, downtime_s)
        self.probe = probe or self.measure
        self.history = []                 # list of sample dicts
        self.fails = 0
        self.online = None
        self.down_since = None
        self.lock = threading.Lock()

    def measure(self):
        c = self.cfg
        s = {'time': time.time()}
        gw = parse_route(read('/proc/net/route'))
        s['gateway'] = gw
        s['gw_loss'], s['gw_ms'] = ping(gw, c['count']) if gw else (1.0, None)
        s['inet_loss'], s['inet_ms'], s['target'] = 1.0, None, None
        for t in c['targets']:
            loss, ms = ping(t, c['count'])
            if loss < 1.0:
                s['inet_loss'], s['inet_ms'], s['target'] = loss, ms, t
                break
        s['dns'] = dns_ok(c['dns_host'])
        s['quality'], s['signal'] = parse_wireless(read('/proc/net/wireless'), c['iface'])
        return s

    def step(self):
        s = self.probe()
        ok = s['inet_loss'] < 1.0
        with self.lock:
            self.history.append(s)
            del self.history[:-self.cfg['history']]
            self.fails = 0 if ok else self.fails + 1
            changed = None
            if ok and self.online is not True:
                down = (s['time'] - self.down_since) if self.down_since else None
                self.online, self.down_since, changed = True, None, (True, down)
            elif not ok and self.fails >= self.cfg['down_after'] and self.online is not False:
                self.online, self.down_since, changed = False, s['time'], (False, None)
        if changed:
            self.log_event(changed[0], s, changed[1])
            if self.on_change:
                self.on_change(changed[0], s, changed[1])
        return s

    def log_event(self, online, s, down):
        path = self.cfg['log']
        try:
            d = os.path.dirname(path)
            if d and not os.path.isdir(d):
                os.makedirs(d)
            with open(path, 'a') as f:
                stamp = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(s['time']))
                if online:
                    f.write('%s  UP    inet %s ms via %s%s\n' % (
                        stamp, s['inet_ms'], s['target'], '  (down %d s)' % down if down else ''))
                else:
                    f.write('%s  DOWN  gateway %s loss %d%%, dns %s\n' % (
                        stamp, s['gateway'], int(s['gw_loss'] * 100), 'ok' if s['dns'] else 'fail'))
        except (IOError, OSError):
            pass

    def snapshot(self):
        with self.lock:
            return {'online': self.online, 'down_since': self.down_since,
                    'latest': dict(self.history[-1]) if self.history else None,
                    'history': [dict(h) for h in self.history]}

    def run(self):
        time.sleep(5)
        while True:
            started = time.time()
            try:
                self.step()
            except Exception:
                pass
            time.sleep(max(1.0, self.cfg['interval'] - (time.time() - started)))


def config_from(app_cfg):
    cfg = dict(DEFAULTS)
    cfg.update((app_cfg or {}).get('netmon', {}))
    return cfg
