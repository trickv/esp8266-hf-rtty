#!/bin/sh
# Supervise rx_logger.py: restart it whenever it exits, for any reason.
#
# The logger deliberately exits non-zero if the rtl_sdr stream dies (USB
# hiccup, dongle re-enumerating, someone else grabbing the device) rather than
# trying to recover in-process -- a fresh start re-opens the device cleanly.
# This loop is what makes that safe to do.
#
# Start detached:
#   setsid nohup ./tools/run_logger.sh >/dev/null 2>&1 &
# Watch:
#   tail -f data/logger.out
# Stop:
#   pkill -f run_logger.sh; pkill -f rx_logger.py
set -u

HERE=$(cd "$(dirname "$0")/.." && pwd)
mkdir -p "$HERE/data"
LOG="$HERE/data/logger.out"

echo "$(date -Is) supervisor starting (pid $$)" >>"$LOG"
n=0
while true; do
    start=$(date +%s)
    python3 "$HERE/tools/rx_logger.py" "$@" >>"$LOG" 2>&1
    rc=$?
    ran=$(($(date +%s) - start))
    n=$((n + 1))
    echo "$(date -Is) rx_logger exited rc=$rc after ${ran}s (restart #$n)" \
        >>"$LOG"
    # Back off if it is crash-looping so the log does not fill with restarts,
    # but recover promptly from a one-off.
    if [ "$ran" -lt 10 ]; then
        sleep 20
    else
        sleep 3
    fi
done
