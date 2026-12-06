#!/bin/sh
# Install the Linux side of Linino Matrix Clock on the board over SSH.
# Usage (Git Bash / Linux / macOS):  sh linux/install.sh [ssh-host]     (default host: linino)
#
# NOTE: the clock replaces lininoIO. This script stops and disables the stock
#       /etc/init.d/mcuio service (and linino-cc if present) because they need
#       the lininoIO MCU firmware. Flash firmware/ to the MCU first.
set -e
H=${1:-linino}
cd "$(dirname "$0")"

echo ">> copying files to $H"
VOICE=; [ -f voice/index.json ] && VOICE=voice      # speech clips from tools/make_voice.py (optional)
tar cf - --exclude=__pycache__ --exclude='*.pyc' matrixclock matrix_clock.py www $VOICE | \
  ssh "$H" 'rm -rf /usr/lib/matrix-clock && mkdir -p /usr/lib/matrix-clock && tar xf - -C /usr/lib/matrix-clock'
ssh "$H" 'cat > /etc/init.d/matrix-clock && chmod +x /etc/init.d/matrix-clock' < matrix-clock.init
ssh "$H" '[ -f /etc/matrix-clock.json ] || cat > /etc/matrix-clock.json' < matrix-clock.json

echo ">> disabling lininoIO services (mcuio, linino-cc)"
ssh "$H" 'for s in linino-cc mcuio; do [ -x /etc/init.d/$s ] && { /etc/init.d/$s stop 2>/dev/null; /etc/init.d/$s disable; echo "   $s disabled"; }; done; true'

echo ">> starting matrix-clock"
ssh "$H" 'python -c "import compileall,sys; sys.exit(not compileall.compile_dir(\"/usr/lib/matrix-clock\", quiet=1))" \
  && /etc/init.d/matrix-clock enable && (/etc/init.d/matrix-clock stop 2>/dev/null; sleep 1; /etc/init.d/matrix-clock start) \
  && echo "   running (config: /etc/matrix-clock.json)"'
