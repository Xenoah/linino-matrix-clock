#!/bin/sh
# Make the board a LAN NTP server that follows NICT (Japan Standard Time).
# Usage: sh linux/ntp-server.sh [ssh-host] [on|off]      (default: linino on)
#
#   on   busybox ntpd syncs to ntp.nict.jp (+ mfeed and the OpenWrt pool as backups)
#        and answers NTP requests from the LAN on UDP 123 (ntpd -l)
#   off  back to the OpenWrt defaults: client only, OpenWrt pool servers
set -e
H=${1:-linino}
MODE=${2:-on}

case "$MODE" in
  on)
    ssh "$H" 'uci set system.ntp.enable_server=1
      uci -q delete system.ntp.server || true
      for s in ntp.nict.jp ntp.jst.mfeed.ad.jp 0.openwrt.pool.ntp.org; do uci add_list system.ntp.server=$s; done
      uci commit system
      /etc/init.d/sysntpd restart
      sleep 1; ps | grep "[n]tpd"'
    echo "NTP server on. Point clients at the board, e.g. Windows (admin PowerShell):"
    echo '  w32tm /config /manualpeerlist:"linino.local,0x8" /syncfromflags:manual /update'
    echo '  Restart-Service w32time; w32tm /resync /force'
    ;;
  off)
    ssh "$H" 'uci set system.ntp.enable_server=0
      uci -q delete system.ntp.server || true
      for i in 0 1 2 3; do uci add_list system.ntp.server=$i.openwrt.pool.ntp.org; done
      uci commit system
      /etc/init.d/sysntpd restart
      sleep 1; ps | grep "[n]tpd"'
    echo "NTP server off (OpenWrt defaults restored)."
    ;;
  *)
    echo "usage: $0 [ssh-host] [on|off]" >&2
    exit 1
    ;;
esac
