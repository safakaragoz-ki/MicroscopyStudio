#!/usr/bin/env python3
"""nx1_request_worker.py v2 - the NX1 job runner for every route (Hub, Microscopy Studio via the share or the gateway).

What is new against v1 (the request files and the result layout stay the same, so the Hub keeps working):
  * runs as a service (--daemon): picks up a request within ~15 s instead of up to 5 minutes;
    the old cron call (no --daemon) still works and does one pass
  * uses BOTH GPUs: one job per GPU at the same time (CUDA_VISIBLE_DEVICES), CPU jobs (classic, qc) beside them
  * method registry: cellpose, classic, qc - each with a fixed command, fixed parameter checks, fixed outputs
  * live progress in the request file (wells done / wells asked), shown in the app
  * provenance.json beside every result: request, exact command, code checksums, package versions, GPU,
    plate metadata checksum, start/end, host - so every number can be traced and rerun
  * analysis QC (analysis_qc.json): fields with no objects, very dense fields, object-size outliers, objects at the
    field border - verdict ok / check written into the request
  * worker_status.json on the share (_hub/): GPUs (name, memory, use), running jobs, version - the app's status bar

It never touches Archive and never writes inside a .zarr.

Run as a service (screen session 'worker', restarts itself):  ~/studio/start_worker.sh
One pass (old cron style):   python nx1_request_worker.py
"""
import argparse, csv, datetime, fcntl, gzip, hashlib, json, os, platform, re, shutil, signal, socket, subprocess
import sys, threading, time

VERSION = "2.1.3"
SHARE = os.environ.get("HUB_SHARE", "/mnt/omezarr")
REQ_DIR = os.path.join(SHARE, "_requests")
RES_SHARE = os.path.join(SHARE, "_results")
HUB_DIR = os.path.join(SHARE, "_hub")
RES_LOCAL = os.environ.get("HUB_RESULTS", "/data/omezarr/results")
QC_LOCAL = os.environ.get("HUB_QC", "/data/omezarr/qc")
LOGS = os.environ.get("HUB_LOGS", "/data/omezarr/logs")
LOG_DIR = os.path.join(LOGS, "requests")
PY = os.environ.get("HUB_PY", os.path.expanduser("~/miniconda3/envs/analysis/bin/python"))
BIN = os.environ.get("HUB_BIN", os.path.expanduser("~/bin"))
QUANT = os.environ.get("HUB_QUANT", os.path.join(BIN, "quantify_plate.py"))
QCPY = os.environ.get("HUB_QCPY", os.path.join(BIN, "qc_plate.py"))
POLL = 15
STALE_HOURS = 12
CPU_SLOTS = int(os.environ.get("HUB_CPU_SLOTS", "2"))
COPY_SKIP = {"parts", "progress.json"}

# ---------------------------------------------------------------- method registry
# gpu: needs a GPU slot · cmd: builds the command · outputs: what must exist afterwards
METHODS = {
    "cellpose": dict(gpu=True, label="Cellpose (deep learning)", outputs=["wells.csv", "cells.csv.gz", "report.html"]),
    "classic": dict(gpu=False, label="Classic threshold + watershed", outputs=["wells.csv", "cells.csv.gz", "report.html"]),
    "qc": dict(gpu=False, label="Image QC", outputs=["qc.json", "qc.html"]),
}


def build_cmd(req, plate, out):
    m = req.get("method", "cellpose")
    p = req.get("params") or {}
    if m == "qc":
        return [PY, QCPY, plate, "--out", out, "--no-copy"]
    cmd = [PY, QUANT, plate, "--out", out, "--method", m,
           "--wells", str(req.get("wells", "all")).replace(" ", ""), "--fields", str(req.get("fields", "all")).replace(" ", "")]
    if p.get("diameter"):
        cmd += ["--diameter", str(float(p["diameter"]))]
    if p.get("nuclear_channel"):
        cmd += ["--nuclear-channel", str(p["nuclear_channel"])]
    if p.get("min_size"):
        cmd += ["--min-size", str(int(p["min_size"]))]
    return cmd


# ---------------------------------------------------------------- small helpers
def now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(msg):
    print(f"[{now()}] {msg}", flush=True)


_file_lock = threading.Lock()


def save(path, req):
    with _file_lock:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(req, f, indent=1)
        os.replace(tmp, path)


def load(path):
    with open(path, encoding="utf-8-sig") as f:
        return json.load(f)


def sha256_file(p, limit=None):
    h = hashlib.sha256()
    try:
        with open(p, "rb") as f:
            h.update(f.read(limit) if limit else f.read())
        return h.hexdigest()
    except OSError:
        return None


def check(req):
    """Return (plate_abs, rel, problem)."""
    rel = str(req.get("plate_rel", "")).replace("\\", "/").strip("/")
    if not rel or ".." in rel.split("/") or rel.startswith("_") or not rel.lower().endswith(".zarr"):
        return None, rel, "plate path not allowed"
    plate = os.path.realpath(os.path.join(SHARE, rel))
    if not plate.startswith(os.path.realpath(SHARE) + "/") or not os.path.isdir(plate):
        return None, rel, "plate not found on the OME-Zarr share"
    if req.get("method", "cellpose") not in METHODS:
        return None, rel, f"method must be one of {sorted(METHODS)}"
    if not re.fullmatch(r"all|([A-Za-z]{1,2}\d{1,2})(,[A-Za-z]{1,2}\d{1,2})*", str(req.get("wells", "all")).replace(" ", "")):
        return None, rel, "wells must be 'all' or like B3,B4"
    if not re.fullmatch(r"all|\d+(,\d+)*", str(req.get("fields", "all")).replace(" ", "")):
        return None, rel, "fields must be 'all' or like 0,1"
    p = req.get("params") or {}
    if not isinstance(p, dict) or set(p) - {"diameter", "nuclear_channel", "min_size"}:
        return None, rel, "unknown parameters"
    try:
        if p.get("diameter") is not None:
            float(p["diameter"])
        if p.get("min_size") is not None:
            int(p["min_size"])
    except (TypeError, ValueError):
        return None, rel, "diameter / min_size must be numbers"
    if p.get("nuclear_channel") and not re.fullmatch(r"[A-Za-z0-9 _.+-]{1,40}", str(p["nuclear_channel"])):
        return None, rel, "bad channel name"
    return plate, rel, None


# ---------------------------------------------------------------- GPUs
def run_nowait(cmd, timeout):
    """Output of cmd, or None if it fails or does not finish in time. A command stuck in the GPU driver
    (the NVRM problem) cannot be killed, so we never wait for it after the timeout: nothing here can hang."""
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        return None
    try:
        out, _ = proc.communicate(timeout=timeout)
        return out.decode() if proc.returncode == 0 else None
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        _hung.append(proc)
        return None


_hung = []                                             # stuck nvidia-smi / torch processes (D state)
_gpu = {"list": [], "ok_at": time.time(), "error": None}


def _gpu_monitor():
    """Background thread: asks nvidia-smi every 20 s. The main loop only reads the cached answer."""
    while True:
        _hung[:] = [p for p in _hung if p.poll() is None]
        if _hung:                                      # an earlier call is still stuck: do not pile up more
            _gpu["error"] = f"GPU driver not answering ({len(_hung)} nvidia-smi call(s) stuck); reboot NX1"
        else:
            out = run_nowait(["nvidia-smi", "--query-gpu=index,name,memory.used,memory.total,utilization.gpu",
                              "--format=csv,noheader,nounits"], 15)
            if out is None:
                _gpu["error"] = "nvidia-smi did not answer"
            else:
                gpus = []
                for line in out.strip().splitlines():
                    try:
                        i, name, mu, mt, ut = [x.strip() for x in line.split(",")]
                        gpus.append(dict(index=int(i), name=name, mem_used_mb=int(mu), mem_total_mb=int(mt),
                                         util=int(ut) if ut.isdigit() else 0))
                    except ValueError:
                        continue
                _gpu.update(list=gpus, ok_at=time.time(), error=None)
        time.sleep(20)


def gpu_healthy():
    return _gpu["error"] is None and time.time() - _gpu["ok_at"] < 90


def gpu_info():
    return list(_gpu["list"]) if gpu_healthy() else []


def cuda_ok():
    """Does PyTorch in the analysis env see the GPUs? (the NVRM interrupt storm can make them disappear)"""
    if _hung:
        return 0
    out = run_nowait([PY, "-c", "import torch;print(torch.cuda.device_count() if torch.cuda.is_available() else 0)"], 120)
    try:
        return int((out or "0").strip().splitlines()[-1])
    except ValueError:
        return 0


# ---------------------------------------------------------------- analysis QC
def analysis_qc(out, plate_rel):
    """Plain checks of a segmentation result; never changes it. Returns the summary dict."""
    import numpy as np
    cells = os.path.join(out, "cells.csv.gz")
    wells = os.path.join(out, "wells.csv")
    if not os.path.exists(cells):
        return None
    per_field, areas, border = {}, [], 0
    fh = fw = None
    try:
        sys.path.insert(0, BIN)
        import omezarr_io as oz
        pl = oz.open_plate(os.path.join(SHARE, plate_rel))
        img, _, _ = pl.first_image()
        fh, fw = img.yx(0)
    except Exception:
        pass
    with gzip.open(cells, "rt") as f:
        for r in csv.DictReader(f):
            k = (r["well"], r["field"])
            per_field[k] = per_field.get(k, 0) + 1
            a = float(r["area"])
            areas.append(a)
            if fh and fw:
                rad = (a / 3.14159) ** 0.5
                y, x = float(r["y"]), float(r["x"])
                if y < rad or x < rad or y > fh - rad or x > fw - rad:
                    border += 1
    asked = set()
    if os.path.exists(wells):
        with open(wells) as f:
            for r in csv.DictReader(f):
                for fi in range(int(float(r.get("n_fields") or 0))):
                    asked.add((r["well"], str(fi)))
    counts = np.array(list(per_field.values()) or [0], float)
    med = float(np.median(counts))
    areas = np.array(areas or [0], float)
    a_med = float(np.median(areas))
    flags = []
    empty = sorted(f"{w} f{fi}" for (w, fi) in asked if (w, fi) not in per_field)
    if empty:
        flags.append(dict(check="fields without objects", n=len(empty), where=empty[:50]))
    dense = sorted(f"{w} f{fi}" for (w, fi), n in per_field.items() if med > 0 and n > 3 * med)
    if dense:
        flags.append(dict(check="unusually dense fields (>3x median)", n=len(dense), where=dense[:50]))
    sparse = sorted(f"{w} f{fi}" for (w, fi), n in per_field.items() if med > 0 and n < 0.2 * med)
    if sparse:
        flags.append(dict(check="unusually sparse fields (<0.2x median)", n=len(sparse), where=sparse[:50]))
    tiny = int(np.sum(areas < 0.25 * a_med)) if a_med else 0
    huge = int(np.sum(areas > 4 * a_med)) if a_med else 0
    if len(areas) and (tiny + huge) / len(areas) > 0.05:
        flags.append(dict(check="many objects far from the typical size (debris or merged cells?)", n=tiny + huge,
                          where=[f"{tiny} below 1/4, {huge} above 4x the median area"]))
    if len(areas) and border / len(areas) > 0.15:
        flags.append(dict(check="many objects cut by the field border", n=border,
                          where=[f"{border / len(areas):.0%} of objects"]))
    s = dict(version=VERSION, checked=now(), n_objects=int(len(areas)) if per_field else 0, n_fields=len(per_field),
             objects_per_field_median=med, area_median_px=a_med,
             area_p5_p95=[float(np.percentile(areas, 5)), float(np.percentile(areas, 95))],
             border_fraction=round(border / max(len(areas), 1), 3) if fh else None,
             flags=flags, verdict="check" if flags else "ok")
    with open(os.path.join(out, "analysis_qc.json"), "w") as f:
        json.dump(s, f, indent=1)
    return s


def package_versions():
    code = ("import json,importlib\nv={}\nfor m in ('numpy','scipy','skimage','zarr','cellpose','torch','pandas'):\n"
            " try:\n  v[m]=importlib.import_module(m).__version__\n except Exception:\n  v[m]=None\nprint(json.dumps(v))")
    try:
        return json.loads(subprocess.check_output([PY, "-c", code], timeout=120, stderr=subprocess.DEVNULL))
    except Exception:
        return {}


_pkg_cache = {}


# ---------------------------------------------------------------- one job
def progress_of(out, req, plate):
    try:
        with open(os.path.join(out, "progress.json")) as f:
            done = len([k for k in json.load(f) if not k.startswith("_")])
        w = str(req.get("wells", "all"))
        total = len(w.split(",")) if w != "all" else len(json.load(open(os.path.join(plate, ".zattrs")))["plate"]["wells"])
        return dict(done=done, total=total, pct=round(100 * done / max(total, 1)))
    except Exception:
        return None


def run_one(path, req, gpu=None):
    plate, rel, problem = check(req)
    if problem:
        req.update(status="failed", error=problem, finished=now()); save(path, req)
        log(f"REFUSED {os.path.basename(path)}: {problem}"); return
    stem = rel[:-5]
    method = req.get("method", "cellpose")
    if method == "qc":
        out_local, out_share = os.path.join(QC_LOCAL, stem), os.path.join(RES_SHARE, stem, "qc")
    else:
        # every analysis gets its own folder, so two runs on the same plate never overwrite each other:
        # _results/<plate>/runs/<request id>/ (report.html, wells.csv, cells.csv.gz, analysis_qc.json, provenance.json)
        run = os.path.join("runs", req["id"])
        out_local, out_share = os.path.join(RES_LOCAL, stem, run), os.path.join(RES_SHARE, stem, run)
    os.makedirs(LOG_DIR, exist_ok=True)
    logfile = os.path.join(LOG_DIR, req["id"] + ".log")
    cmd = build_cmd(req, plate, out_local)
    env = dict(os.environ)
    env["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"      # GPU numbers as nvidia-smi shows them (CUDA's own order can differ)
    if gpu is not None:
        env["CUDA_VISIBLE_DEVICES"] = str(gpu)
    else:
        env["CUDA_VISIBLE_DEVICES"] = ""        # never touch the GPU driver from a CPU job
        if METHODS[method]["gpu"]:
            cmd.append("--no-gpu")
    req.update(status="running", started=now(), worker=f"NX1 v{VERSION}", gpu=gpu, progress=None)
    save(path, req)
    log(f"RUN {req['id']}: {rel} method={method} wells={req.get('wells')} gpu={gpu} by {req.get('requested_by')}")
    t0 = time.time()
    started = now()
    with open(logfile, "w") as lf:
        proc = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT, env=env)
        while proc.poll() is None:
            time.sleep(5)
            if method != "qc":
                pr = progress_of(out_local, req, plate)
                if pr and pr != req.get("progress"):
                    req["progress"] = pr
                    save(path, req)
        rc = proc.returncode
    if rc != 0:
        tail = open(logfile).read().strip().splitlines()[-3:]
        req.update(status="failed", error=" | ".join(tail)[-400:], finished=now()); save(path, req)
        log(f"FAILED {req['id']} (exit {rc})"); return
    missing = [o for o in METHODS[method]["outputs"] if not os.path.exists(os.path.join(out_local, o))]
    if missing:
        req.update(status="failed", error=f"finished but missing {missing}", finished=now()); save(path, req)
        log(f"FAILED {req['id']}: missing {missing}"); return
    aqc = analysis_qc(out_local, rel) if method != "qc" else None
    # provenance: everything needed to trust and repeat this result
    if "v" not in _pkg_cache:
        _pkg_cache["v"] = package_versions()
    g = [x for x in gpu_info() if gpu is not None and x["index"] == gpu]
    prov = dict(result=os.path.relpath(out_share, RES_SHARE), request={k: req.get(k) for k in ("id", "plate_rel", "method", "wells", "fields", "params",
                                                             "requested_by", "pc", "created")},
                command=cmd, worker=VERSION, host=socket.gethostname(), started=started, finished=now(),
                seconds=round(time.time() - t0, 1), gpu=g[0] if g else None,
                python=platform.python_version(), packages=_pkg_cache["v"],
                code={os.path.basename(p): sha256_file(p) for p in (cmd[1], os.path.abspath(__file__))},
                plate_metadata_sha256=sha256_file(os.path.join(plate, ".zattrs")) or sha256_file(os.path.join(plate, "zarr.json")),
                analysis_qc=(aqc or {}).get("verdict"))
    if method == "qc":   # the thresholds decide the verdict: record which config was used
        qcf = os.environ.get("QC_CONFIG", "/data/omezarr/qc_config.json")
        prov["qc_config"] = dict(path=qcf, sha256=sha256_file(qcf)) if os.path.isfile(qcf) else None
    with open(os.path.join(out_local, "provenance.json"), "w") as f:
        json.dump(prov, f, indent=1)
    os.makedirs(out_share, exist_ok=True)
    for name in os.listdir(out_local):
        if name in COPY_SKIP:
            continue
        src, dst = os.path.join(out_local, name), os.path.join(out_share, name)
        if os.path.isdir(src):
            shutil.copytree(src, dst, dirs_exist_ok=True, copy_function=shutil.copyfile)
        else:
            shutil.copyfile(src, dst)
    n = 0
    if method != "qc":
        try:
            with open(os.path.join(out_local, "wells.csv")) as f:
                n = sum(int(r["n_objects"]) for r in csv.DictReader(f))
        except Exception:
            pass
        result_rel = "_results/" + stem + "/runs/" + req["id"] + "/report.html"
    else:
        try:
            q = json.load(open(os.path.join(out_local, "qc.json")))
            aqc = {"verdict": q.get("verdict"), "flags": q.get("n_flags")}
        except Exception:
            pass
        result_rel = "_results/" + stem + "/qc/qc.html"
    req.update(status="done", finished=now(), minutes=round((time.time() - t0) / 60, 1), objects=n,
               result_rel=result_rel, progress=None,
               analysis_qc=(aqc or {}).get("verdict"))
    save(path, req)
    log(f"DONE {req['id']}: {n} objects, analysis QC {req['analysis_qc']}, in {out_share}")


# ---------------------------------------------------------------- the loop
class Slots:
    def __init__(self, gpus):
        self.free_gpus = list(gpus)
        self.cpu = CPU_SLOTS
        self.running = {}   # id -> dict
        self.lock = threading.Lock()


def queued_requests():
    out = []
    if not os.path.isdir(REQ_DIR):
        return out
    for name in sorted(os.listdir(REQ_DIR)):
        if not name.endswith(".json"):
            continue
        path = os.path.join(REQ_DIR, name)
        try:
            req = load(path)
        except Exception as ex:
            continue
        req.setdefault("id", name[:-5])
        req["id"] = re.sub(r"[^A-Za-z0-9_.-]", "_", str(req["id"]))[:80]
        st = req.get("status")
        if st == "running" and req.get("worker", "").startswith("NX1"):
            try:
                started = datetime.datetime.strptime(req.get("started", ""), "%Y-%m-%d %H:%M:%S")
                if (datetime.datetime.now() - started).total_seconds() > STALE_HOURS * 3600:
                    req.update(status="failed", error="stopped (NX1 restarted or crashed); request again", finished=now())
                    save(path, req)
            except ValueError:
                pass
        if st == "queued":
            out.append((path, req))
    return out


def write_status(slots, gpus_ok):
    try:
        os.makedirs(HUB_DIR, exist_ok=True)
        st = dict(worker=VERSION, host=socket.gethostname(), updated=now(), gpus=gpu_info(), cuda_gpus=gpus_ok if gpu_healthy() else 0,
                  gpu_error=_gpu["error"],
                  running=list(slots.running.values()), free_gpu_slots=len(slots.free_gpus), free_cpu_slots=slots.cpu,
                  methods={k: v["label"] for k, v in METHODS.items()})
        tmp = os.path.join(HUB_DIR, "worker_status.json.tmp")
        with open(tmp, "w") as f:
            json.dump(st, f, indent=1)
        os.replace(tmp, os.path.join(HUB_DIR, "worker_status.json"))
    except OSError as ex:
        log(f"status not written: {ex}")


GPU_BUSY_FRACTION = 0.85   # a GPU whose memory is this full (someone else's job) is skipped


def pick_gpu(free):
    """First free slot whose GPU has memory left (other programs on NX1 may use the GPUs too)."""
    info = {g["index"]: g for g in gpu_info()}
    for g in free:
        gi = info.get(g)
        if not gi or gi["mem_total_mb"] == 0 or gi["mem_used_mb"] / gi["mem_total_mb"] < GPU_BUSY_FRACTION:
            return g
    return None


def start_job(slots, path, req):
    method = req.get("method", "cellpose")
    needs_gpu = METHODS.get(method, {}).get("gpu", False)
    with slots.lock:
        g = pick_gpu(slots.free_gpus) if needs_gpu and slots.free_gpus and gpu_healthy() else None
        if needs_gpu and g is not None:
            slots.free_gpus.remove(g)
            gpu = g
        elif needs_gpu and (slots.total_gpus == 0 or not gpu_healthy()) and slots.cpu > 0:
            gpu = None                       # no working GPU at all: run Cellpose on the CPU rather than wait forever
            slots.cpu -= 1
        elif not needs_gpu and slots.cpu > 0:
            gpu = None
            slots.cpu -= 1
        else:
            return False
        slots.running[req["id"]] = dict(id=req["id"], plate=req.get("plate_rel"), method=method, gpu=gpu,
                                        user=req.get("requested_by"), started=now())
    # claim it right away so a second worker or a second loop does not pick it up
    req.update(status="running", started=now(), worker=f"NX1 v{VERSION}", gpu=gpu)
    save(path, req)

    def work():
        try:
            run_one(path, req, gpu)
        except Exception as ex:
            req.update(status="failed", error=f"{type(ex).__name__}: {ex}"[:400], finished=now())
            save(path, req); log(f"ERROR {req['id']}: {ex}")
        finally:
            with slots.lock:
                slots.running.pop(req["id"], None)
                if gpu is not None:
                    slots.free_gpus.append(gpu)
                else:
                    slots.cpu += 1
    threading.Thread(target=work, daemon=True).start()
    return True


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--daemon", action="store_true", help="keep running and poll every 15 s")
    a = ap.parse_args()
    os.makedirs(REQ_DIR, exist_ok=True)
    os.makedirs(LOGS, exist_ok=True)
    lock = open(os.path.join(LOGS, ".request_worker.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return  # another worker (the service or a cron pass) is busy
    # we hold the lock, so any request still marked running by an NX1 worker belongs to a worker that died
    for name in os.listdir(REQ_DIR):
        if name.endswith(".json"):
            path = os.path.join(REQ_DIR, name)
            try:
                r = load(path)
            except Exception:
                continue
            if r.get("status") == "running" and str(r.get("worker", "")).startswith("NX1"):
                r.update(status="queued", note="re-queued after a worker restart", progress=None)
                save(path, r)
    threading.Thread(target=_gpu_monitor, daemon=True).start()
    n_cuda = cuda_ok()
    gpus = list(range(n_cuda))
    slots = Slots(gpus)
    slots.total_gpus = len(gpus)
    log(f"worker {VERSION} up: {len(gpus)} GPU(s) usable by PyTorch, {CPU_SLOTS} CPU slot(s), daemon={a.daemon}")
    stop = {"now": False}
    signal.signal(signal.SIGTERM, lambda *x: stop.update(now=True))
    last_gpu_check = time.time()
    while True:
        # fair order: quick QC jobs first, then the user with the fewest running jobs, then oldest first;
        # re-ranked after every start so one person's 20 requests do not block everyone else
        waiting = queued_requests()
        while waiting:
            per_user = {}
            for r in slots.running.values():
                per_user[r.get("user")] = per_user.get(r.get("user"), 0) + 1
            waiting.sort(key=lambda pr: (0 if pr[1].get("method") == "qc" else 1,
                                         per_user.get(pr[1].get("requested_by"), 0), pr[1].get("created", ""), pr[0]))
            started_one = False
            for i, (path, req) in enumerate(waiting):
                if start_job(slots, path, req):
                    waiting.pop(i)
                    started_one = True
                    break
            if not started_one:
                break
        if gpu_healthy() != stop.get("gpu_ok", True):
            stop["gpu_ok"] = gpu_healthy()
            log("GPUs answering again" if stop["gpu_ok"] else f"{_gpu['error']}: Cellpose runs on the CPU until then")
        write_status(slots, slots.total_gpus)
        if not a.daemon:
            # one pass: wait for what was started, then exit (cron style)
            while slots.running:
                time.sleep(5)
                write_status(slots, slots.total_gpus)
            break
        if stop["now"]:
            log("stopping after the running jobs")
            while slots.running:
                time.sleep(5)
            break
        # every 10 min: re-check the GPUs (they can drop out with the driver issue, or come back)
        if time.time() - last_gpu_check > 600 and not slots.running:
            n = cuda_ok()
            if n != slots.total_gpus:
                log(f"GPUs usable changed: {slots.total_gpus} -> {n}")
                slots.free_gpus, slots.total_gpus = list(range(n)), n
            last_gpu_check = time.time()
        time.sleep(POLL)


if __name__ == "__main__":
    main()
