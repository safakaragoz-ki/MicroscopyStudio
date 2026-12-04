#!/bin/bash
# Microscopy Studio gateway on NX1: start (default) or stop. Runs in the screen session "studio"
# and restarts itself if it ever stops. Log: /data/omezarr/logs/studio_gateway.txt
PY="${STUDIO_PY:-$HOME/miniconda3/envs/analysis/bin/python}"
GW="$(cd "$(dirname "$0")" && pwd)/server/studio_gateway.py"
LOG=/data/omezarr/logs/studio_gateway.txt
if [ "$1" = stop ]; then screen -S studio -X quit && echo "stopped"; exit 0; fi
if screen -ls | grep -q "[.]studio[[:space:]]"; then echo "already running (stop: $0 stop)"; tail -1 "$LOG"; exit 0; fi
mkdir -p /data/omezarr/logs
screen -dmS studio bash -c "while true; do \"$PY\" \"$GW\" serve >> \"$LOG\" 2>&1; echo \"[\$(date '+%F %T')] stopped, restarting in 10 s\" >> \"$LOG\"; sleep 10; done"
sleep 3
tail -2 "$LOG"
