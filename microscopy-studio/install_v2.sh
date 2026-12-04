#!/bin/bash
# Microscopy platform v2.2 on NX1: install or update from v1.x or v2.0 (safe to run again).
#   ./install_v2.sh
# What it does: copies the worker, QC and reader to ~/bin (keeps a copy of the old worker),
# replaces the 5-minute worker cron line with the always-on worker service, adds nightly QC,
# restarts the gateway, starts the worker, rebuilds the app zip into OME-Zarr/_apps, and runs the
# automated tests on synthetic plates (a temp folder; the real share is not touched).
set -u
cd "$(dirname "$0")" || exit 1
KIT="$(pwd)"
PY="${HUB_PY:-$HOME/miniconda3/envs/analysis/bin/python}"
GW_URL="${GW_URL:-https://130.237.251.219:8400}"
ok() { echo "  OK   $*"; }
bad() { echo "  FAIL $*"; exit 1; }

echo "1/7 checking Python packages"
"$PY" -c "import numpy, scipy, skimage, zarr, matplotlib, PIL" 2>/dev/null && ok "numpy scipy scikit-image zarr matplotlib pillow" \
  || bad "missing packages: $PY -m pip install numpy scipy scikit-image zarr matplotlib pillow"

echo "2/7 copying scripts to ~/bin"
mkdir -p "$HOME/bin" /data/omezarr/logs /data/omezarr/qc
[ -f "$HOME/bin/nx1_request_worker.py" ] && [ ! -f "$HOME/bin/nx1_request_worker.v1.py" ] && cp "$HOME/bin/nx1_request_worker.py" "$HOME/bin/nx1_request_worker.v1.py" && ok "old worker kept as ~/bin/nx1_request_worker.v1.py"
cp worker/nx1_request_worker.py qc/qc_plate.py common/omezarr_io.py "$HOME/bin/" && ok "worker 2.1, qc_plate 2.1, omezarr_io 2.1"
cp qc/qc_config.example.json /data/omezarr/qc_config.example.json
[ -f /data/omezarr/qc_config.json ] && ok "QC thresholds: your /data/omezarr/qc_config.json" \
  || ok "QC thresholds: built-in defaults (to tune: cp /data/omezarr/qc_config.example.json /data/omezarr/qc_config.json)"
[ -f "$HOME/bin/quantify_plate.py" ] && ok "quantify_plate.py already there" || bad "~/bin/quantify_plate.py missing (Stage 3)"
chmod +x start_gateway.sh start_worker.sh

echo "3/7 cron: worker service instead of the 5-minute pass, nightly QC"
crontab -l > "$HOME/.crontab.before_v2" 2>/dev/null || true
grep -v -e 'nx1_request_worker.py' -e 'qc_plate.py --all' -e 'start_worker.sh' "$HOME/.crontab.before_v2" > /tmp/cron.v2 || true
cat >> /tmp/cron.v2 <<CRON
@reboot sleep 120 && \$HOME/studio/start_worker.sh >/dev/null 2>&1
*/10 * * * * \$HOME/studio/start_worker.sh >/dev/null 2>&1
45 2 * * * $PY \$HOME/bin/qc_plate.py --all >>/data/omezarr/logs/qc.txt 2>&1
CRON
crontab /tmp/cron.v2 && ok "crontab updated (old one saved in ~/.crontab.before_v2)"

echo "4/7 restarting the gateway (2.2)"
./start_gateway.sh stop >/dev/null 2>&1; sleep 1; ./start_gateway.sh | tail -1
sleep 2; curl -sk https://127.0.0.1:8400/api/health | grep -q '"2.' && ok "gateway answers" || bad "gateway not answering: tail /data/omezarr/logs/studio_gateway.txt"

echo "5/7 starting the worker service (both GPUs)"
./start_worker.sh stop >/dev/null 2>&1; sleep 2; ./start_worker.sh | tail -1
sleep 30; grep "worker 2.1"  /data/omezarr/logs/requests.txt | tail -1

echo "6/7 rebuilding the app (MicroscopyStudio 2.1) into OME-Zarr/_apps"
"$PY" build_app.py --gateway-url "$GW_URL" --cert /data/omezarr/studio/tls.crt --default-user cbcs \
   --support "Questions: Safa Karagoz, imaging facility" --out /data/omezarr/studio | head -1
mkdir -p /mnt/omezarr/_apps && cp /data/omezarr/studio/MicroscopyStudio.zip /mnt/omezarr/_apps/ && ok "zip in /mnt/omezarr/_apps"
echo "7/7 automated tests (about 1 minute)"
"$PY" tests/run_tests.py | tail -1
echo
echo "Done. Next: QC for all plates once, in the background:"
echo "  screen -dmS qcall bash -c '$PY \$HOME/bin/qc_plate.py --all >> /data/omezarr/logs/qc.txt 2>&1'"
