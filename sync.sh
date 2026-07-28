#!/bin/sh
# Push the tree to the machine the hardware is on and build there.
#   ./sync.sh                 sync + build (default env)
#   ./sync.sh upload          sync + build + flash
#   ./sync.sh upload finder   flash the keyed-carrier finder build
#   ./sync.sh sync            sync only
#
# Paths stay unexpanded locally on purpose -- ~ must be resolved by the *remote*
# shell, so DEST is relative to the remote home and PIO is quoted.
set -e

HOST=vs1.local
DEST=esp8266-hf-rtty
PIO='~/.pio-venv/bin/pio'

# --exclude data is load-bearing: --delete would otherwise wipe the receive
# database and CSV, which only ever exist on the remote.
rsync -a --delete \
    --exclude reference --exclude .pio --exclude .git --exclude serial.log \
    --exclude data \
    platformio.ini src tools NOTES.md "$HOST:$DEST/"

[ "$1" = "sync" ] && exit 0

ssh "$HOST" "cd $DEST && $PIO run ${2:+-e $2} ${1:+-t $1}"
