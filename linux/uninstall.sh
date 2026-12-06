#!/bin/sh
# Remove Linino Matrix Clock from the board and re-enable the stock lininoIO services.
# Usage: sh linux/uninstall.sh [ssh-host]
# Afterwards restore the lininoIO MCU firmware (e.g. restore_original.py from
# https://github.com/Xenoah/linino-one) and reboot the board.
set -e
H=${1:-linino}
ssh "$H" '[ -x /etc/init.d/matrix-clock ] && { /etc/init.d/matrix-clock stop; /etc/init.d/matrix-clock disable; }; \
  rm -rf /etc/init.d/matrix-clock /usr/lib/matrix-clock; \
  for s in mcuio linino-cc; do [ -x /etc/init.d/$s ] && { /etc/init.d/$s enable; echo "$s re-enabled"; }; done; \
  echo "kept /etc/matrix-clock.json"; true'
echo "Now flash the lininoIO firmware back to the MCU and reboot the board."
