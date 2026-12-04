#!/usr/bin/env python3
"""Set Microscopy Studio up in this folder (once). Everything goes into runtime/ here:
nothing is installed system-wide and no administrator rights are needed.

  python install.py            set up / repair
  python install.py --cellpose also add Cellpose for 'On this computer' (about 1-2 GB)
  python install.py --check    only report
Delete the runtime folder to undo everything.
"""
import json, os, platform, subprocess, sys, venv

HERE = os.path.dirname(os.path.abspath(__file__))
RT = os.path.join(HERE, "runtime")
VENV = os.path.join(RT, "venv")
WIN = os.name == "nt"
VPY = os.path.join(VENV, "Scripts" if WIN else "bin", "python.exe" if WIN else "python")


def say(m):
    print("  " + m, flush=True)


def pip(*args):
    cmd = [VPY, "-m", "pip", "--disable-pip-version-check", "install"]
    wheels = os.path.join(HERE, "wheels")
    if os.path.isdir(wheels) and os.listdir(wheels):
        cmd += ["--find-links", wheels]
    return subprocess.call(cmd + list(args))


def main():
    print(f"\nSetting up Microscopy Studio in {HERE}\n")
    if sys.version_info < (3, 9):
        sys.exit("Python 3.9 or newer is needed.")
    if "--check" in sys.argv:
        say(f"Python {platform.python_version()} at {sys.executable}")
        say("environment: " + ("ok" if os.path.exists(VPY) else "not set up yet"))
        return
    os.makedirs(RT, exist_ok=True)
    if not os.path.exists(VPY):
        say("making the app's own Python environment (runtime/venv)…")
        venv.EnvBuilder(with_pip=True, clear=True).create(VENV)
    say("adding the locked packages (numpy, scipy, scikit-image, tifffile, pillow, zarr; every file checked by sha256)…")
    lock = os.path.join(HERE, "requirements.lock")
    rc = pip("--require-hashes", "--only-binary=:all:", "-r", lock) if os.path.exists(lock) else pip("-r", os.path.join(HERE, "requirements.txt"))
    if rc != 0:
        sys.exit("\nCould not install the packages (see above). Is there internet on this computer? "
                 "Run the start file again to retry.")
    if "--cellpose" in sys.argv:
        say("adding Cellpose (large download)…")
        pip("cellpose")
    out = subprocess.check_output([VPY, "-c", "import numpy,scipy,skimage,tifffile,PIL,zarr;print('ok')"]).decode().strip()
    frozen = subprocess.check_output([VPY, "-m", "pip", "freeze", "--disable-pip-version-check"]).decode()
    with open(os.path.join(RT, "INSTALLED.txt"), "w") as f:
        f.write(frozen)
    with open(os.path.join(RT, "environment.json"), "w") as f:
        json.dump({"python": VPY, "base": sys.executable, "check": out, "system": platform.platform()}, f, indent=1)
    say("done.\n")


if __name__ == "__main__":
    main()
