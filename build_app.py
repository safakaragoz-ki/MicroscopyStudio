#!/usr/bin/env python3
"""build_app.py - make the downloadable Microscopy Studio zip.

  python build_app.py --gateway-url https://nx1.example.org:8400 --cert /data/omezarr/studio/tls.crt

Writes MicroscopyStudio.zip (and MicroscopyStudio-<version>.zip) next to --out. The zip holds no
password or personal key: anyone may have it, and only people with an account can sign in.
The lab server's certificate is put inside, so the app talks only to that server.
"""
import argparse, datetime, hashlib, json, os, shutil, stat, zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, "app")
PBS = ("https://github.com/astral-sh/python-build-standalone/releases/download/20260814/"
       "cpython-3.12.14%2B20260814-@@TRIPLE@@-install_only.tar.gz")
# sha256 of each portable Python, from the release's SHA256SUMS: the start files refuse a download that differs
PBS_SHA256 = {
    "x86_64-pc-windows-msvc": "7330282b47cd43a66b702d39078d2e5a88e580cee351d82f95045f21f5ee042a",
    "aarch64-apple-darwin": "4572133a5542f306b9bdb155da5800f9e38950cd0a98d469b832ce256fe299ea",
    "x86_64-apple-darwin": "1a94c83264731e9603fbea78e57e7ca8f20e7d91eb866627ac2304621b0f6f1f",
    "x86_64-unknown-linux-gnu": "3297691ae34f75fed81ac424e040145fccb0bafe8e581cd5cadbddfa1c0766c0",
    "aarch64-unknown-linux-gnu": "4952b18bafda1880d4ab1f86e1c348dbdb31f0e6d049e76dc5f052f2f796f1c5",
}

BAT = r"""@echo off
title Microscopy Studio
cd /d "%~dp0"
if exist "runtime\venv\Scripts\python.exe" if exist "runtime\environment.json" goto run
echo.
echo First start: setting Microscopy Studio up on this computer. This happens once and takes a few minutes.
if exist "runtime\python\python.exe" goto install
if not exist runtime mkdir runtime
echo Downloading a portable Python into this folder, about 40 MB, no administrator rights needed...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ProgressPreference='SilentlyContinue'; [Net.ServicePointManager]::SecurityProtocol='Tls12'; Invoke-WebRequest -UseBasicParsing -Uri '@@URL@@' -OutFile 'runtime\python.tar.gz'"
if not exist "runtime\python.tar.gz" goto fail
powershell -NoProfile -ExecutionPolicy Bypass -Command "if ((Get-FileHash 'runtime\python.tar.gz' -Algorithm SHA256).Hash -ne '@@SHA@@') { Remove-Item 'runtime\python.tar.gz'; exit 1 }"
if errorlevel 1 (echo The downloaded Python did not match its checksum and was deleted. & goto fail)
tar -xzf "runtime\python.tar.gz" -C runtime
del "runtime\python.tar.gz"
if not exist "runtime\python\python.exe" goto fail
:install
"runtime\python\python.exe" install.py
if errorlevel 1 goto fail
:run
"runtime\venv\Scripts\python.exe" run_app.py
if errorlevel 1 pause
goto end
:fail
echo.
echo Setup did not finish. Read the messages above, check the internet connection, and start again.
pause
:end
"""

SH = r"""#!/bin/bash
# Microscopy Studio - start. The first start sets the app up in this folder (once).
cd "$(dirname "$0")" || exit 1
fail() { echo; echo "Setup did not finish: $1"; [ -t 0 ] && read -r -p "Press Enter to close " _; exit 1; }
if [ ! -x runtime/venv/bin/python ] || [ ! -f runtime/environment.json ]; then
  echo "First start: setting Microscopy Studio up on this computer. This happens once and takes a few minutes."
  if [ ! -x runtime/python/bin/python3 ]; then
    case "$(uname -s)" in Darwin) os=apple-darwin ;; *) os=unknown-linux-gnu ;; esac
    case "$(uname -m)" in arm64|aarch64) ar=aarch64 ;; *) ar=x86_64 ;; esac
    mkdir -p runtime
    echo "Downloading a portable Python into this folder (about 40 MB, no administrator rights needed)..."
    url="$(echo '@@URL@@' | sed "s/@@TRIPLE@@/$ar-$os/")"
    curl -fL --retry 3 -o runtime/python.tar.gz "$url" || fail "could not download Python (internet?)"
    case "$ar-$os" in
@@SHACASES@@
      *) fail "no checksum known for $ar-$os" ;;
    esac
    got="$( (command -v sha256sum >/dev/null && sha256sum runtime/python.tar.gz || shasum -a 256 runtime/python.tar.gz) | cut -d' ' -f1)"
    [ "$got" = "$want" ] || { rm -f runtime/python.tar.gz; fail "the downloaded Python did not match its checksum (deleted)"; }
    tar -xzf runtime/python.tar.gz -C runtime && rm -f runtime/python.tar.gz
  fi
  [ -x runtime/python/bin/python3 ] || fail "no Python in runtime/python"
  runtime/python/bin/python3 install.py || fail "see the messages above"
fi
exec runtime/venv/bin/python run_app.py "$@"
"""

CELLPOSE_BAT = r"""@echo off
cd /d "%~dp0"
if not exist "runtime\venv\Scripts\python.exe" (echo Start the app once first. & pause & goto :eof)
"runtime\venv\Scripts\python.exe" install.py --cellpose
pause
"""
CELLPOSE_SH = """#!/bin/bash
cd "$(dirname "$0")" || exit 1
[ -x runtime/venv/bin/python ] || { echo "Start the app once first."; exit 1; }
runtime/venv/bin/python install.py --cellpose
[ -t 0 ] && read -r -p "Press Enter to close " _
"""


README = """MICROSCOPY STUDIO
=================

Look at your plates, start analyses on the lab GPU server, and quantify images on your own computer.

START
  Windows:  double-click  "Start Microscopy Studio (Windows).bat"
  Mac:      double-click  "Start Microscopy Studio (Mac).command"   (first time: right-click > Open)
  Linux:    ./start_microscopy_studio.sh

  The first start sets the app up inside this folder (portable Python and a few packages,
  about 200 MB, a few minutes, no administrator rights). Later starts take a few seconds.
  Python and every package are fixed versions, checked by sha256 before use (MANIFEST.json).
  Your browser opens the app. Leave the black window open while you use it.

SIGN IN
  With the username and password you got from the imaging facility. Your account sees only the
  folders it was given. Accounts are personal.

  The app works on the lab network or the university VPN.

OPTIONAL
  "Add Cellpose" adds deep-learning segmentation for images on this computer (1-2 GB).
  Your own results are kept in the MicroscopyStudio folder in your home folder.

REMOVE
  Delete this folder. Nothing was installed anywhere else.

{support}
"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--gateway-url", required=True, help="e.g. https://nx1.example.org:8400")
    ap.add_argument("--cert", help="the gateway's tls.crt (from studio_gateway.py make-cert)")
    ap.add_argument("--name", default="Microscopy Studio")
    ap.add_argument("--support", default="", help="a line telling users whom to contact")
    ap.add_argument("--share-path", default=r"\\storage3.ad.scilifelab.se\cbcs-ki-op\OME-Zarr",
                    help="the OME-Zarr share as seen from the microscope PCs ('' to switch share mode off)")
    ap.add_argument("--default-user", default="", help="username filled in on the sign-in page, e.g. cbcs")
    ap.add_argument("--out", default=".")
    a = ap.parse_args()
    if not a.gateway_url.startswith("https://") and "127.0.0.1" not in a.gateway_url:
        ap.error("the gateway must be https://")
    if a.gateway_url.startswith("https://") and not a.cert:
        ap.error("--cert is needed for an https:// gateway")
    version = "1.0.0"
    for line in open(os.path.join(APP, "run_app.py"), encoding="utf-8"):
        if line.startswith("VERSION"):
            version = line.split('"')[1]
    top = "MicroscopyStudio"
    zpath = os.path.join(a.out, f"MicroscopyStudio-{version}.zip")
    cfg = {"app_name": a.name, "gateway_url": a.gateway_url, "port": 8410, "support": a.support,
           "share_path": a.share_path, "mode": "auto",
           "default_user": a.default_user}

    manifest = {}

    def add_text(z, name, text, exe=False, crlf=False):
        info = zipfile.ZipInfo(f"{top}/{name}", date_time=(2026, 12, 3, 12, 0, 0))
        info.compress_type = zipfile.ZIP_DEFLATED
        info.external_attr = ((0o755 if exe else 0o644) | stat.S_IFREG) << 16
        if crlf:
            text = text.replace("\r\n", "\n").replace("\n", "\r\n")
        z.writestr(info, text)
        manifest[name] = hashlib.sha256(text.encode("utf-8")).hexdigest()

    with zipfile.ZipFile(zpath, "w") as z:
        add_text(z, "run_app.py", open(os.path.join(APP, "run_app.py"), encoding="utf-8").read())
        add_text(z, "omezarr_io.py", open(os.path.join(HERE, "common", "omezarr_io.py"), encoding="utf-8").read())
        add_text(z, "studio_gateway.py", open(os.path.join(HERE, "server", "studio_gateway.py"), encoding="utf-8").read())
        add_text(z, "install.py", open(os.path.join(APP, "install.py"), encoding="utf-8").read())
        add_text(z, "ui/index.html", open(os.path.join(APP, "ui", "index.html"), encoding="utf-8").read())
        add_text(z, "requirements.lock", open(os.path.join(APP, "requirements.lock"), encoding="utf-8").read())
        add_text(z, "config.json", json.dumps(cfg, indent=1))
        if a.cert:
            add_text(z, "gateway.crt", open(a.cert, encoding="ascii").read())
        bat = BAT.replace("@@URL@@", PBS.replace("@@TRIPLE@@", "x86_64-pc-windows-msvc").replace("%", "%%")).replace(
            "@@SHA@@", PBS_SHA256["x86_64-pc-windows-msvc"].upper())
        cases = "\n".join(f"      {t.split('-', 1)[0]}-{t.split('-', 1)[1]}) want={h} ;;" for t, h in PBS_SHA256.items()
                          if "windows" not in t)
        sh = SH.replace("@@URL@@", PBS).replace("@@SHACASES@@", cases)
        add_text(z, "Start Microscopy Studio (Windows).bat", bat, crlf=True)
        add_text(z, "Start Microscopy Studio (Mac).command", sh, exe=True)
        add_text(z, "start_microscopy_studio.sh", sh, exe=True)
        add_text(z, "Add Cellpose (Windows).bat", CELLPOSE_BAT, crlf=True)
        add_text(z, "Add Cellpose (Mac or Linux).command", CELLPOSE_SH, exe=True)
        add_text(z, "README.txt", README.format(support=a.support), crlf=True)
        add_text(z, "MANIFEST.json", json.dumps({"app": a.name, "version": version, "built": datetime.datetime.now().isoformat(timespec="seconds"),
                                                 "gateway_url": a.gateway_url, "python": "3.12.14 (python-build-standalone 20260814, sha256-checked)",
                                                 "packages": "requirements.lock (pinned, sha256-checked)", "files_sha256": manifest}, indent=1))
    latest = os.path.join(a.out, "MicroscopyStudio.zip")
    shutil.copyfile(zpath, latest)
    print(f"made {zpath}\n     {latest}\nlab server: {a.gateway_url}  certificate: {'yes' if a.cert else 'none (http)'}")


if __name__ == "__main__":
    main()
