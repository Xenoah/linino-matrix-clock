#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Linino Matrix Clock daemon.

  python matrix_clock.py                      # on the Linino: /dev/ttyATH0 (config: /etc/matrix-clock.json)
  python matrix_clock.py --port COM19         # from a PC through the board's USB port
  python matrix_clock.py --port sim           # terminal simulator, no hardware
  python matrix_clock.py --port sim --fake-time "2026-12-06 11:59:50"
  python matrix_clock.py --port /dev/ttyATH0 --test 0    # show the module-order test pattern
  python matrix_clock.py --ntp-check          # measure the clock against NICT once and record it
  python matrix_clock.py --ntp-report         # statistics of the recorded NTP checks
  python matrix_clock.py --cmd "timer 300"    # control the running daemon (timer / pomodoro / pause /
                                              #   resume / cancel / dismiss / snooze N / beep / msg TEXT)
"""
from __future__ import absolute_import, print_function
import argparse
import os
import signal
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from matrixclock import netmon, ntpcheck, protocol, weather, web  # noqa: E402
from matrixclock.app import ClockApp, load_config  # noqa: E402
from matrixclock.transport import open_transport  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description='Linino Matrix Clock')
    ap.add_argument('--config', default='/etc/matrix-clock.json')
    ap.add_argument('--port', help="serial device, 'sim' or 'null'")
    ap.add_argument('--baud', type=int)
    ap.add_argument('--fps', type=int)
    ap.add_argument('--duration', type=float, help='run for N seconds then exit')
    ap.add_argument('--fake-time', help='start the clock at "YYYY-MM-DD HH:MM:SS" (simulation)')
    ap.add_argument('--speed', type=float, default=1.0, help='fake-time speed multiplier')
    ap.add_argument('--test', type=int, help='send a test pattern (0=module order, 1=all on, 2=checker) and exit')
    ap.add_argument('--ntp-check', action='store_true', help='measure the clock against NICT once, record and print it')
    ap.add_argument('--ntp-report', action='store_true', help='print statistics of the recorded NTP checks')
    ap.add_argument('--web-port', type=int, help='serve the web UI on this port (also in sim mode)')
    ap.add_argument('--cmd', help='send a command to the running daemon, e.g. "timer 300" or "pomodoro 25 5"')
    args = ap.parse_args()

    cfg = load_config(args.config)
    if args.cmd:
        with open(cfg['command_file'], 'a') as f:
            f.write(args.cmd.strip() + '\n')
        return
    ncfg = ntpcheck.config_from(cfg)
    if args.ntp_check:
        print(ntpcheck.format_line(ntpcheck.record(ncfg, ntpcheck.check(ncfg))))
        return
    if args.ntp_report:
        ntpcheck.report(ncfg)
        return
    for key in ('port', 'baud', 'fps'):
        if getattr(args, key):
            cfg[key] = getattr(args, key)
    if cfg['port'] == 'sim':
        cfg['show_ip_on_boot'] = False

    t = open_transport(cfg['port'], cfg['baud'], cfg['width'])
    if args.test is not None:
        t.write(protocol.test(args.test))
        t.close()
        return

    clock = time.time
    if args.fake_time:
        t0 = time.mktime(time.strptime(args.fake_time, '%Y-%m-%d %H:%M:%S'))
        real0 = time.time()
        clock = lambda: t0 + (time.time() - real0) * args.speed  # noqa: E731

    app = ClockApp(t, cfg, clock)
    live = cfg['port'] not in ('sim', 'null') and not args.fake_time
    if live and ncfg['enabled']:
        ntpcheck.NtpMonitor(ncfg).start()
    wcfg = weather.config_from(cfg)
    if live:                                    # always running; it honours weather.enabled
        app.weather = weather.Weather(wcfg)
        app.weather.start()
    mcfg = netmon.config_from(cfg)
    if live and mcfg['enabled'] and os.name != 'nt':
        app.netmon = netmon.NetMonitor(mcfg, on_change=app.net_changed)
        app.netmon.start()
    hcfg = web.config_from(cfg)
    if args.web_port:
        hcfg['port'] = args.web_port
    if hcfg['enabled'] and (live or args.web_port):
        path = args.config if args.config and args.config != 'none' else None
        web.start(web.Api(app, path, ncfg), hcfg)

    def stop(*_):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop)
    try:
        app.run(args.duration)
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        # hand over to the MCU's fallback clock with a fresh time sync
        try:
            lt = time.localtime(clock())
            t.write(protocol.time_sync(lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec))
        except Exception:
            pass
        t.close()


if __name__ == '__main__':
    main()
