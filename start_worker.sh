#!/bin/bash
# NX1 analysis worker as a service: start (default) or stop. Screen session "worker", restarts itself.
# Log: /data/omezarr/logs/requests.txt
PY="${HUB_PY:-$HOME/miniconda3/envs/analysis/bin/python}"
W="$HOME/bin/nx1_request_worker.py"
LOG=/data/omezarr/logs/requests.txt
if [ "$1" = stop ]; then screen -S worker -X quit && echo "stopped (running jobs end with it)"; exit 0; fi
if screen -ls | grep -q "[.]worker[[:space:]]"; then echo "already running (stop: $0 stop)"; tail -2 "$LOG"; exit 0; fi
mkdir -p /data/omezarr/logs
screen -dmS worker bash -c "while true; do \"$PY\" \"$W\" --daemon >> \"$LOG\" 2>&1; echo \"[\$(date '+%F %T')] worker stopped, restarting in 20 s\" >> \"$LOG\"; sleep 20; done"
sleep 8
tail -2 "$LOG"
