# Microscopy Studio 2.2

A downloadable app for looking at plates, starting analyses on the NX1 GPU and quantifying images
on your own computer. People unzip it and double-click a start file. Installing needs no
administrator rights, and no account on NX1.

## New in 2.2: web version without VPN

`web/serve_web.py` + `Dockerfile`: one hosted copy (SciLifeLab Serve) that many people use in the browser.
Sign-in is still checked by NX1; from outside the lab NX1 asks for a 6-digit code (2-factor) and refuses shared accounts.
Step by step: **SERVE_DEPLOY.md**. Image builds on GitHub when a `v*` tag is pushed (`.github/workflows/docker.yml`).

## How it connects

| Where the app runs | How it connects | Sign-in |
|---|---|---|
| Harmony / Operetta PCs (and any PC that can open the OME-Zarr share) | directly through the SMB share: `_catalog`, plates, `_requests`, `_results` | none; the share's Windows permissions decide |
| Anywhere else on the lab network or VPN | the **gateway** on NX1 (port 8400, encrypted) | personal username + password, limited to the folders given |

Both routes use the same request queue as the Microscope Hub, so the NX1 worker
(`nx1_request_worker.py`, a service that picks up a request within about 15 s) runs the analyses. Nothing new runs on the share.

## What is in this folder

| File | What it is |
|---|---|
| `server/studio_gateway.py` | the NX1 gateway: accounts, folder rules, image rendering, requests, reports, audit log |
| `start_gateway.sh` | start/stop the gateway in screen session `studio` (restarts itself) |
| `build_app.py` | makes `MicroscopyStudio.zip` (the download) with NX1's certificate inside |
| `app/run_app.py` | the app (local page on 127.0.0.1:8410) |
| `app/ui/index.html` | the app's page |
| `app/install.py` | first-start setup into `runtime/` (portable Python 3.12 + numpy, scipy, scikit-image, tifffile, pillow, zarr) |

## Set-up on NX1 (once)

```bash
mkdir -p ~/studio && tar -xzf ~/studio-kit.tgz -C ~/studio && cd ~/studio
PY=~/miniconda3/envs/analysis/bin/python
$PY server/studio_gateway.py make-cert --name "$(hostname -f)"
$PY server/studio_gateway.py adduser safa --folders "*" --admin
./start_gateway.sh
(crontab -l; echo '@reboot sleep 90 && $HOME/studio/start_gateway.sh') | crontab -
$PY build_app.py --gateway-url "https://$(hostname -f):8400" --cert /data/omezarr/studio/tls.crt \
    --support "Questions: the imaging facility" --out /data/omezarr/studio
mkdir -p /mnt/omezarr/_apps && cp /data/omezarr/studio/MicroscopyStudio.zip /mnt/omezarr/_apps/
```

If NX1 has a firewall (`sudo ufw status`), port 8400 must be open to the lab network:
`sudo ufw allow from <lab subnet> to any port 8400 proto tcp`.

## Accounts

```bash
$PY server/studio_gateway.py adduser anna --folders "Wiman/"          # prints her password
$PY server/studio_gateway.py adduser bob --folders "Wiman/DRC 250525/" --view-only
$PY server/studio_gateway.py folders anna "Wiman/,Lundberg/"
$PY server/studio_gateway.py passwd anna      # new password
$PY server/studio_gateway.py disable anna     # enable / deluser
$PY server/studio_gateway.py list
```

Passwords are stored only as PBKDF2 hashes in `/data/omezarr/studio/users.json` (mode 600).
Ten wrong passwords from one address lock it out for 10 minutes. Every sign-in, plate opened,
request and report is written to `/data/omezarr/studio/audit.log`.

## What the gateway will and won't do

* It reads the share. It writes only new request files to `_requests/`, plus its own folder
  `/data/omezarr/studio`. It never writes to Archive or inside a `.zarr`.
* It accepts paths only under the share, refuses `..`, and refuses `_` and `.` folders as plates.
* A user sees, opens and analyses only plates under their folders. Reports are served only for
  those folders, and only as html, png, csv, csv.gz, json or txt.
* The analysis methods are fixed (cellpose, classic), and wells and fields are checked.

## Tested (in a sandbox, 3 Dec 2026)

Synthetic 2×2 plate: the gateway ran with TLS, the app was built and unzipped, and the app signed
in with a generated password. The plate list, thumbnail, viewer images and plate grid all worked.
A request went into `_requests`, the real worker ran `quantify_plate.py` (224 objects), and the report,
heatmap and wells.csv opened through the app. Local quantification of a TIFF worked (55 objects,
outlines and CSV). The wrong password, the other group's plate, `..` paths and an unknown method
were all refused. Share mode (no sign-in) showed every plate and wrote requests. Not tested here: the portable
Python download on first start (the sandbox blocks it), Windows and Mac themselves.
