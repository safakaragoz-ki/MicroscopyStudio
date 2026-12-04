#!/usr/bin/env python3
"""run_tests.py - automated checks for Microscopy Studio (reader, QC, gateway, worker, app safety rules).

Builds synthetic plates in a temporary folder (nothing on the real share is touched), runs every part
against them and prints PASS / FAIL per check. Exit code 0 = all passed.

  ~/miniconda3/envs/analysis/bin/python ~/studio/tests/run_tests.py          # on NX1, after install_v2.sh
  python tests/run_tests.py --keep                                          # keep the temp folder to look at

Synthetic data:
  Lab/exp1/v04plate.zarr   NGFF 0.4, Zarr v2, 3x4 wells, 2 fields, 2 channels, 3 zoom levels, 0.65 um pixels
                           planted: C3 f0 blurred, D5 saturated + bright, B2 f1 Actin blank, D4 listed but missing,
                           C5 has 1 of 2 fields
  Lab/exp1/v05plate.zarr   NGFF 0.5, Zarr v3, 2x3 wells, fields named "A","B", 5-plane Z-stack
                           planted: B2/A plane 4 blank, B3/A sharpest plane at the stack edge
  Other/x/secret.zarr      a plate the test user may NOT see
"""
import json
import re, os, shutil, socket, ssl, subprocess, sys, tempfile, time, traceback, urllib.error, urllib.request
import numpy as np

KIT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(KIT, "common"))
import omezarr_io as oz  # noqa: E402

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"   ({detail})" if detail and not cond else ""), flush=True)


def section(title):
    print(f"\n== {title}", flush=True)


# ---------------------------------------------------------------- synthetic data
def cells(rng, n=60, size=256, value=1000):
    from scipy import ndimage as ndi
    img = np.zeros((size, size), np.float32)
    yy, xx = np.ogrid[:size, :size]
    for _ in range(n):
        y, x = rng.integers(10, size - 10, 2)
        img[(yy - y) ** 2 + (xx - x) ** 2 < rng.integers(15, 40)] = value
    return img, ndi


def write_v2_group(path, attrs):
    os.makedirs(path, exist_ok=True)
    with open(os.path.join(path, ".zgroup"), "w") as f:
        f.write('{"zarr_format":2}')
    with open(os.path.join(path, ".zattrs"), "w") as f:
        json.dump(attrs, f)


def make_v04_plate(root):
    import zarr
    rng = np.random.default_rng(1)
    rows, cols = ["B", "C", "D"], ["2", "3", "4", "5"]
    wells = [f"{r}/{c}" for r in rows for c in cols]
    write_v2_group(root, {"plate": {"name": "v04plate", "version": "0.4", "field_count": 2,
                                    "rows": [{"name": r} for r in rows], "columns": [{"name": c} for c in cols],
                                    "wells": [{"path": w, "rowIndex": rows.index(w[0]), "columnIndex": cols.index(w[2:])} for w in wells]}})
    for w in wells:
        if w == "D/4":
            continue                                    # listed in the plate, no data: "missing well"
        fields = ["0"] if w == "C/5" else ["0", "1"]
        write_v2_group(os.path.join(root, w), {"well": {"images": [{"path": f} for f in fields], "version": "0.4"}})
        for f in fields:
            nuc, ndi = cells(rng)
            img = np.zeros((1, 2, 1, 256, 256), np.float32)
            img[0, 0, 0] = nuc
            img[0, 1, 0] = ndi.gaussian_filter(nuc, 4) * 2
            if w == "C/3" and f == "0":
                img[0, 0, 0] = ndi.gaussian_filter(nuc, 6)          # blurred
            img += rng.normal(100, 15, img.shape)
            if w == "D/5":
                img *= 70                                           # bright and clipped (cells > 65535)
            img = np.clip(img, 0, 65535).astype(np.uint16)
            if w == "B/2" and f == "1":
                img[0, 1] = 0                                       # blank channel
            p = os.path.join(root, w, f)
            ds = []
            for lv in range(3):
                a = img[..., ::2 ** lv, ::2 ** lv]
                z = zarr.create_array(store=os.path.join(p, str(lv)), shape=a.shape, dtype=a.dtype,
                                      chunks=(1, 1, 1, 128, 128), zarr_format=2)
                z[:] = a
                ds.append({"path": str(lv), "coordinateTransformations": [{"type": "scale", "scale": [1, 1, 1, 0.65 * 2 ** lv, 0.65 * 2 ** lv]}]})
            write_v2_group(p, {"multiscales": [{"version": "0.4", "datasets": ds,
                                                "axes": [{"name": "t", "type": "time"}, {"name": "c", "type": "channel"},
                                                         {"name": "z", "type": "space", "unit": "micrometer"},
                                                         {"name": "y", "type": "space", "unit": "micrometer"},
                                                         {"name": "x", "type": "space", "unit": "micrometer"}]}],
                               "omero": {"channels": [{"label": "DAPI", "color": "0000FF", "window": {"start": 0, "end": 1200}},
                                                      {"label": "Actin", "color": "00FF00"}]}})


def make_v05_plate(root):
    import zarr
    from scipy import ndimage as ndi
    rng = np.random.default_rng(2)
    rows, cols = ["B", "C"], ["2", "3", "4"]
    wells = [f"{r}/{c}" for r in rows for c in cols]
    g = zarr.open_group(root, mode="w", zarr_format=3)
    g.attrs["ome"] = {"version": "0.5", "plate": {"name": "v05plate", "version": "0.5", "field_count": 2,
                                                  "rows": [{"name": r} for r in rows], "columns": [{"name": c} for c in cols],
                                                  "wells": [{"path": w, "rowIndex": rows.index(w[0]), "columnIndex": cols.index(w[2:])} for w in wells]}}
    for w in wells:
        wg = zarr.open_group(os.path.join(root, w), mode="w", zarr_format=3)
        wg.attrs["ome"] = {"version": "0.5", "well": {"images": [{"path": "A"}, {"path": "B"}]}}
        for f in ("A", "B"):
            nuc, _ = cells(rng, size=192)
            stack = np.zeros((2, 5, 192, 192), np.float32)          # c z y x
            best = 0 if (w == "B/3" and f == "A") else 2            # sharpest plane at the edge for B3/A
            for zi in range(5):
                blur = 0.5 + 2.5 * abs(zi - best)
                stack[0, zi] = ndi.gaussian_filter(nuc, blur)
                stack[1, zi] = ndi.gaussian_filter(nuc, blur + 2) * 1.5
            stack += rng.normal(100, 10, stack.shape)
            stack = np.clip(stack, 0, 65535).astype(np.uint16)
            if w == "B/2" and f == "A":
                stack[:, 4] = 0                                     # a blank plane in the stack
            ig = zarr.open_group(os.path.join(root, w, f), mode="w", zarr_format=3)
            ds = []
            for lv in range(2):
                a = stack[..., ::2 ** lv, ::2 ** lv]
                arr = ig.create_array(str(lv), shape=a.shape, dtype=a.dtype, chunks=(1, 1, 96, 96))
                arr[:] = a
                ds.append({"path": str(lv), "coordinateTransformations": [{"type": "scale", "scale": [1, 2.0, 0.3 * 2 ** lv, 0.3 * 2 ** lv]}]})
            ig.attrs["ome"] = {"version": "0.5",
                               "multiscales": [{"name": f, "datasets": ds,
                                                "axes": [{"name": "c", "type": "channel"},
                                                         {"name": "z", "type": "space", "unit": "micrometer"},
                                                         {"name": "y", "type": "space", "unit": "micrometer"},
                                                         {"name": "x", "type": "space", "unit": "micrometer"}]}],
                               "omero": {"channels": [{"label": "Hoechst"}, {"label": "Tubulin"}]}}


def build_data(tmp):
    share = os.path.join(tmp, "share")
    make_v04_plate(os.path.join(share, "Lab", "exp1", "v04plate.zarr"))
    make_v05_plate(os.path.join(share, "Lab", "exp1", "v05plate.zarr"))
    shutil.copytree(os.path.join(share, "Lab", "exp1", "v04plate.zarr"), os.path.join(share, "Other", "x", "secret.zarr"))
    cat = os.path.join(tmp, "data", "catalog")
    os.makedirs(cat)
    items = [dict(rel=r, name=os.path.basename(r), kind="plate", group=r.split("/")[0], experiment=r.split("/")[1])
             for r in ("Lab/exp1/v04plate.zarr", "Lab/exp1/v05plate.zarr", "Other/x/secret.zarr")]
    with open(os.path.join(cat, "catalog.json"), "w") as f:
        json.dump({"built": "test", "root": share, "items": items}, f)
    return share


# ---------------------------------------------------------------- tests
def test_reader(share):
    section("Reader (omezarr_io)")
    p4 = oz.open_plate(os.path.join(share, "Lab/exp1/v04plate.zarr"))
    check("NGFF 0.4 plate layout", p4.rows == ["B", "C", "D"] and len(p4.wells) == 12 and p4.field_count == 2)
    im = p4.image("B/2", "0")
    check("0.4 axes from metadata", im.axes == ["t", "c", "z", "y", "x"], im.axes)
    check("0.4 pixel size from scale", abs(im.pixel_size(0)["x"] - 0.65) < 1e-9 and abs(im.pixel_size(1)["x"] - 1.3) < 1e-9)
    check("0.4 channel names and window", [c["label"] for c in im.channels] == ["DAPI", "Actin"] and im.channels[0]["window"] == (0, 1200))
    check("0.4 read one plane", im.read(0, c=1).shape == (256, 256) and im.read(2, c=0).shape == (64, 64))
    check("0.4 read a window only", im.read(0, c=0, y=(0, 100), x=(50, 70)).shape == (100, 20))
    p5 = oz.open_plate(os.path.join(share, "Lab/exp1/v05plate.zarr"))
    check("NGFF 0.5 / Zarr v3 plate layout", p5.columns == ["2", "3", "4"] and len(p5.wells) == 6)
    check("non-numeric field names", p5.fields("B/2") == ["A", "B"])
    im5 = p5.image("C/4", "B")
    check("0.5 axes (no t axis)", im5.axes == ["c", "z", "y", "x"] and im5.ngff_version == "0.5", f"{im5.axes} {im5.ngff_version}")
    check("0.5 Z size and z spacing", im5.size("z") == 5 and im5.pixel_size(0)["z"] == 2.0)
    mid, mx = im5.read(0, c=0, z=None), im5.read(0, c=0, z="max")
    check("middle plane and max projection", mid.shape == (192, 192) and mx.shape == (192, 192) and (mx >= mid).all())
    check("level_for picks a reduced level", im.level_for(100) == 1 and im.level_for(1000) == 0)


def test_local_tiff(tmp):
    section("Local files (the app reads them lazily)")
    import tifffile
    p = os.path.join(tmp, "stack.tif")
    data = (np.arange(4 * 2 * 64 * 64) % 4000).astype(np.uint16).reshape(4, 2, 64, 64)  # Z C Y X
    tifffile.imwrite(p, data, imagej=True, metadata={"axes": "ZCYX"})
    arr, axes, meta, close = oz.open_local(p)
    try:
        check("ImageJ TIFF axes from the file", axes == "ZCYX", axes)
        check("TIFF is opened lazily (not a numpy array)", not isinstance(arr, np.ndarray), type(arr).__name__)
        cyx = oz.to_cyx(arr, axes, z="max")
        check("max projection over Z", cyx.shape == (2, 64, 64) and np.array_equal(cyx[0], data[:, 0].max(0)))
        check("single plane", np.array_equal(oz.to_cyx(arr, axes, z=1)[1], data[1, 1]))
    finally:
        close()
    p2 = os.path.join(tmp, "ome.ome.tif")
    tifffile.imwrite(p2, data[:, :1], ome=True, metadata={"axes": "ZCYX", "PhysicalSizeX": 0.325, "PhysicalSizeY": 0.325, "Channel": {"Name": ["GFP"]}})
    arr, axes, meta, close = oz.open_local(p2)
    close()
    check("OME-TIFF pixel size and channel", meta.get("pixel_size", {}).get("x") == 0.325 and meta.get("channels") == ["GFP"], meta)


def run_qc(share, tmp, rel, config=None):
    env = dict(os.environ, QC_SHARE=share, QC_OUT=os.path.join(tmp, "data", "qc"),
               QC_CONFIG=config or os.path.join(tmp, "no-config.json"))
    out = os.path.join(tmp, "qcout", os.path.basename(rel) + ("-cfg" if config else ""))
    r = subprocess.run([sys.executable, os.path.join(KIT, "qc", "qc_plate.py"), os.path.join(share, rel), "--out", out, "--no-copy"],
                       env=env, capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        raise RuntimeError(r.stderr[-2000:])
    with open(os.path.join(out, "qc.json"), encoding="utf-8") as f:
        return json.load(f), out


def has(s, check_name, well=None, field=None, level=None):
    return any(f["check"] == check_name and (well is None or f["well"] == well) and (field is None or f["field"] == field)
               and (level is None or f["level"] == level) for f in s["flags"])


def test_qc(share, tmp):
    section("QC 2.1 on the NGFF 0.4 plate")
    s, out = run_qc(share, tmp, "Lab/exp1/v04plate.zarr")
    check("qc.json is strict JSON with the usual keys",
          all(k in s for k in ("verdict", "n_flags", "n_fields_flagged", "flagged_wells", "flags", "wells", "thresholds", "config")))
    check("missing well D4 -> problem", has(s, "missing well", "D4", level="problem"))
    check("missing field in C5", has(s, "missing fields", "C5"))
    check("blank Actin image in B2 f1", has(s, "blank image", "B2", "1", "problem"))
    check("blurred C3 f0 -> out of focus", has(s, "out of focus", "C3", "0"))
    check("D5 saturated", has(s, "saturated", "D5"))
    check("verdict is problem", s["verdict"] == "problem")
    check("no false focus flags on clean wells", not any(f["check"] == "out of focus" and f["well"] not in ("C3",) for f in s["flags"]),
          [f["well"] for f in s["flags"] if f["check"] == "out of focus"])
    check("pixel size recorded, no 'no pixel size' info", s["pixel_size"]["x"] == 0.65 and not has(s, "no pixel size"))
    check("report files written", all(os.path.exists(os.path.join(out, n)) for n in ("qc.html", "qc_fields.csv")) and s["pictures"])

    section("QC 2.1 on the NGFF 0.5 Z-stack plate")
    s5, _ = run_qc(share, tmp, "Lab/exp1/v05plate.zarr")
    check("incomplete Z-stack in B2 field A", has(s5, "incomplete Z-stack", "B2", "A", "problem"))
    check("focus at stack edge in B3 field A", has(s5, "focus at stack edge", "B3", "A"))
    check("no stack-edge flag on good stacks", not any(f["check"] == "focus at stack edge" and f["well"] != "B3" for f in s5["flags"]))
    check("z profile recorded", any(z["well"] == "C4" and z["best_z"] == 2 for z in s5["z_profiles"]))

    section("QC thresholds from qc_config.json")
    cfg = os.path.join(tmp, "qc_config.json")
    with open(cfg, "w") as f:
        json.dump({"defaults": {"focus_low": 0.01},
                   "rules": [{"name": "stacks off", "match": "Lab/*/v05*", "set": {"check_z_stack": False}},
                             {"name": "DAPI clipping ok", "match": "*", "channel": "DAPI", "set": {"saturated": 0.9}}]}, f)
    sc, _ = run_qc(share, tmp, "Lab/exp1/v04plate.zarr", cfg)
    check("config default applied (no focus flag at 1 %)", not has(sc, "out of focus") and sc["thresholds"]["focus_low"] == 0.01)
    check("per-channel rule applied", not any(f["check"] == "saturated" and f["channel"] == "DAPI" for f in sc["flags"]))
    check("config sha256 recorded", sc["config"]["sha256"] and len(sc["config"]["sha256"]) == 64)
    s5c, _ = run_qc(share, tmp, "Lab/exp1/v05plate.zarr", cfg)
    check("path rule switches Z checks off", not has(s5c, "focus at stack edge") and "stacks off" in s5c["config"]["rules_used"])
    with open(cfg, "w") as f:
        json.dump({"defaults": {"focus_lo": 0.3}}, f)
    try:
        run_qc(share, tmp, "Lab/exp1/v04plate.zarr", cfg)
        check("typo in the config is refused", False)
    except RuntimeError as ex:
        check("typo in the config is refused", "unknown threshold" in str(ex))


class GW:
    def __init__(self, share, tmp, host="127.0.0.1"):
        self.port = free_port()
        self.addr = "127.0.0.1"
        self.env = dict(os.environ, STUDIO_SHARE=share, STUDIO_CATALOG=os.path.join(tmp, "data", "catalog"),
                        STUDIO_STATE=os.path.join(tmp, "data", "studio"))
        gw = os.path.join(KIT, "server", "studio_gateway.py")
        subprocess.run([sys.executable, gw, "adduser", "anna", "--folders", "Lab/", "--password", "test-pass-1", "--force"],
                       env=self.env, check=True, capture_output=True)
        self.log = open(os.path.join(tmp, "gateway.log"), "w")
        self.proc = subprocess.Popen([sys.executable, gw, "serve", "--host", host, "--port", str(self.port), "--no-tls"],
                                     env=self.env, stdout=self.log, stderr=subprocess.STDOUT)
        for _ in range(100):
            try:
                self.call("GET", "/api/health")
                break
            except Exception:
                time.sleep(0.1)
        self.token = None

    def call(self, method, path, body=None, headers=None):
        h = dict(headers or {})
        if self.token:
            h["Authorization"] = "Bearer " + self.token
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        req = urllib.request.Request(f"http://{self.addr}:{self.port}{path}", data=data, headers=h, method=method)
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=60) as r:   # never via a proxy
                raw = r.read()
                return r.status, raw, dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers)

    def json(self, method, path, body=None):
        st, raw, _ = self.call(method, path, body)
        try:
            return st, json.loads(raw or b"{}")
        except ValueError:
            return st, {}

    def stop(self):
        self.proc.terminate()
        self.proc.wait(10)
        self.log.close()


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def test_gateway(share, tmp):
    section("Gateway")
    gw = GW(share, tmp)
    try:
        st, d = gw.json("GET", "/api/health")
        check("health answers with version 2.x", st == 200 and str(d.get("version", "")).startswith("2."), d)
        st, _ = gw.json("GET", "/api/plates")
        check("no token -> 401", st == 401)
        st, _ = gw.json("POST", "/api/login", {"user": "anna", "password": "wrong"})
        check("wrong password -> 401", st == 401)
        st, d = gw.json("POST", "/api/login", {"user": "anna", "password": "test-pass-1"})
        check("login works", st == 200 and d.get("token"))
        gw.token = d.get("token")
        st, d = gw.json("GET", "/api/plates")
        rels = [e["rel"] for e in d.get("items", [])]
        check("only own folders listed", st == 200 and "Lab/exp1/v04plate.zarr" in rels and not any(r.startswith("Other/") for r in rels), rels)
        st, _ = gw.json("GET", "/api/plate?rel=Other/x/secret.zarr")
        check("other folder -> 403", st == 403)
        st, _ = gw.json("GET", "/api/plate?rel=Lab/../Other/x/secret.zarr")
        check("path traversal -> 403", st == 403)
        st, _ = gw.json("GET", "/api/plate?rel=_requests/x.zarr")
        check("_ folders not reachable -> 403", st == 403)
        st, d = gw.json("GET", "/api/plate?rel=Lab/exp1/v05plate.zarr")
        check("plate info for an NGFF 0.5 plate", st == 200, d)
        q = "/api/tile?rel=Lab/exp1/v04plate.zarr&well=B/2&field=0&level=0&ty=0&tx=0&channels=0,1"
        st, raw, hd = gw.call("GET", q)
        check("tile 200 (an image)", st == 200 and hd.get("Content-Type", "").startswith("image/") and len(raw) > 100, f"{st} {hd.get('Content-Type')}")
        st2, _, _ = gw.call("GET", q, headers={"If-None-Match": hd.get("ETag", "")})
        check("same tile again -> 304 Not Modified", st2 == 304, st2)
        st, _, _ = gw.call("GET", q.replace("ty=0", "ty=99"))
        check("tile outside the image -> 400", st == 400, st)
        st, _, _ = gw.call("GET", "/api/tile?rel=Lab/exp1/v05plate.zarr&well=B/2&field=A&level=0&ty=0&tx=0&channels=0&z=1")
        check("tile from a non-numeric field and a Z plane", st == 200, st)
        st, _ = gw.json("POST", "/api/requests", {"rel": "Lab/exp1/v04plate.zarr", "method": "rm -rf"})
        check("unknown method -> 400", st == 400)
        st, _ = gw.json("POST", "/api/requests", {"rel": "Lab/exp1/v04plate.zarr", "method": "classic", "wells": "B2;ls"})
        check("bad wells -> 400", st == 400)
        st, _ = gw.json("POST", "/api/requests", {"rel": "Other/x/secret.zarr", "method": "qc"})
        check("request on another folder -> 403", st == 403)
        body = {"rel": "Lab/exp1/v04plate.zarr", "method": "qc", "idempotency_key": "k-123"}
        st1, d1 = gw.json("POST", "/api/requests", body)
        st2, d2 = gw.json("POST", "/api/requests", body)
        check("double submit makes ONE request", st1 == 200 and st2 == 200 and d1.get("id") == d2.get("id") and d2.get("duplicate"), (d1, d2))
        st3, d3 = gw.json("POST", "/api/requests", {"rel": "Lab/exp1/v05plate.zarr", "method": "qc"})
        reqs = [n for n in os.listdir(os.path.join(share, "_requests")) if n.endswith(".json")]
        check("request files written, ids unique", st3 == 200 and len(reqs) == 2 and d3["id"] != d1["id"], reqs)
        return gw, [d1["id"], d3["id"]]
    except Exception:
        gw.stop()
        raise


def test_worker(share, tmp, gw, ids):
    section("Worker (one pass, QC jobs)")
    env = dict(os.environ, HUB_SHARE=share, HUB_RESULTS=os.path.join(tmp, "data", "results"), HUB_QC=os.path.join(tmp, "data", "qc"),
               HUB_LOGS=os.path.join(tmp, "data", "logs"), HUB_PY=sys.executable, HUB_QCPY=os.path.join(KIT, "qc", "qc_plate.py"),
               QC_SHARE=share, QC_CONFIG=os.path.join(tmp, "no-config.json"), CUDA_VISIBLE_DEVICES="")
    r = subprocess.run([sys.executable, os.path.join(KIT, "worker", "nx1_request_worker.py")], env=env,
                       capture_output=True, text=True, timeout=900)
    check("worker pass exits cleanly", r.returncode == 0, r.stderr[-600:])
    reqs = {}
    for i in ids:
        with open(os.path.join(share, "_requests", i + ".json"), encoding="utf-8") as f:
            reqs[i] = json.load(f)
    check("both requests done", all(q.get("status") == "done" for q in reqs.values()),
          {k: (v.get("status"), v.get("error")) for k, v in reqs.items()})
    res = os.path.join(share, "_results", "Lab", "exp1", "v04plate", "qc")
    check("results copied to _results/<plate>/qc", all(os.path.exists(os.path.join(res, n)) for n in ("qc.json", "qc.html", "provenance.json")))
    try:
        with open(os.path.join(res, "provenance.json"), encoding="utf-8") as f:
            prov = json.load(f)
        check("provenance has command, code checksums, packages, plate checksum",
              prov.get("command") and prov.get("code") and prov.get("packages") is not None and prov.get("plate_metadata_sha256"))
    except OSError:
        check("provenance readable", False)
    v5 = reqs[ids[1]]
    check("QC verdict written into the request", v5.get("analysis_qc") in ("ok", "check", "problem"), v5.get("analysis_qc"))
    check("worker status file for the app", os.path.exists(os.path.join(share, "_hub", "worker_status.json")))
    check("nothing written inside a .zarr", not any(
        n.startswith(("qc", "provenance")) for d, _, fs in os.walk(os.path.join(share, "Lab")) for n in fs))
    st, d = gw.json("GET", "/api/qc?rel=Lab/exp1/v04plate.zarr")
    check("gateway serves the QC summary", st == 200 and d.get("verdict") == "problem", (st, d.get("verdict")))
    st, d = gw.json("GET", "/api/requests")
    check("gateway lists the user's requests", st == 200 and len(d.get("items", [])) == 2)


def test_app_rules(tmp):
    section("App safety rules")
    code = ("import sys; sys.path.insert(0, %r); import run_app as a; "
            "print(a.url_allowed('https://130.237.251.219:8400'), a.url_allowed('http://130.237.251.219:8400'), "
            "a.url_allowed('http://127.0.0.1:8400'), a.url_allowed('ftp://x'))") % os.path.join(KIT, "app")
    env = dict(os.environ, HOME=os.path.join(tmp, "home"), USERPROFILE=os.path.join(tmp, "home"))
    os.makedirs(env["HOME"], exist_ok=True)
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
    check("https allowed, plain http to NX1 refused, http to 127.0.0.1 allowed",
          r.stdout.strip().endswith("True False True False"), (r.stdout + r.stderr)[-400:])
    lock = os.path.join(KIT, "app", "requirements.lock")
    with open(lock) as f:
        txt = f.read()
    pins = [l for l in txt.splitlines() if "==" in l and not l.startswith("#")]
    check("every dependency pinned with a hash", pins and all("==" in p for p in pins) and txt.count("--hash=sha256:") >= len(pins))


def own_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def test_2fa(share, tmp):
    section("Sign-in from outside the lab (lab networks, shared account, 2-factor)")
    ip = own_ip()
    if not ip or ip.startswith("127."):
        check("a non-loopback address to test from", False, "no network address in this machine; skipped")
        return
    sys.path.insert(0, os.path.join(KIT, "server"))
    import studio_gateway as sg
    gwpy = os.path.join(KIT, "server", "studio_gateway.py")
    os.makedirs(os.path.join(tmp, "gw2", "data", "catalog"), exist_ok=True)
    shutil.copy(os.path.join(tmp, "data", "catalog", "catalog.json"), os.path.join(tmp, "gw2", "data", "catalog"))
    gw = GW(share, os.path.join(tmp, "gw2"), host="0.0.0.0")
    try:
        run = lambda *a: subprocess.run([sys.executable, gwpy, *a], env=gw.env, capture_output=True, text=True, check=True).stdout
        run("adduser", "cbcs", "--folders", "*", "--password", "cbcs")
        run("shared", "cbcs", "on")
        import ipaddress
        net = next(n for n in ("203.0.113.0/24", "198.51.100.0/24", "192.0.2.0/24")
                   if ipaddress.ip_address(ip) not in ipaddress.ip_network(n))
        run("lab", net)                                  # a test network this machine is not in
        gw.addr = ip                                     # connect from a non-loopback address = outside
        st, d = gw.json("POST", "/api/login", {"user": "cbcs", "password": "cbcs"})
        check("shared account refused from outside", st == 403, (st, d))
        st, d = gw.json("POST", "/api/login", {"user": "anna", "password": "test-pass-1"})
        check("personal account without 2-factor refused from outside", st == 403, (st, d))
        out = run("totp", "anna")
        key = next(l.split(":", 1)[1].replace(" ", "").strip() for l in out.splitlines() if l.strip().startswith("key:"))
        st, d = gw.json("POST", "/api/login", {"user": "anna", "password": "test-pass-1"})
        check("2-factor: asks for the code", st == 401 and d.get("need_code"), (st, d))
        code = sg.totp_code(key, int(time.time() // 30))
        st, d = gw.json("POST", "/api/login", {"user": "anna", "password": "test-pass-1", "code": "000000" if code != "000000" else "111111"})
        check("2-factor: wrong code refused", st == 401, (st, d))
        st, d = gw.json("POST", "/api/login", {"user": "anna", "password": "test-pass-1", "code": code})
        check("2-factor: right code signs in", st == 200 and d.get("token"), (st, d))
        st, d = gw.json("POST", "/api/login", {"user": "anna", "password": "test-pass-1", "code": code})
        check("2-factor: a code works only once", st == 401, (st, d))
        gw.addr = "127.0.0.1"                            # inside again
        st, d = gw.json("POST", "/api/login", {"user": "cbcs", "password": "cbcs"})
        check("shared account still works inside the lab", st == 200, (st, d))
        st, d = gw.json("POST", "/api/login", {"user": "anna", "password": "test-pass-1"})
        check("inside the lab no code is needed", st == 200, (st, d))
    finally:
        gw.stop()


def test_web(share, tmp):
    section("Web version (for SciLifeLab Serve)")
    import http.cookiejar
    os.makedirs(os.path.join(tmp, "gw3", "data", "catalog"), exist_ok=True)
    shutil.copy(os.path.join(tmp, "data", "catalog", "catalog.json"), os.path.join(tmp, "gw3", "data", "catalog"))
    gw = GW(share, os.path.join(tmp, "gw3"))
    port = free_port()
    env = dict(os.environ, STUDIO_GATEWAY_URL=f"http://127.0.0.1:{gw.port}", STUDIO_COOKIE_SECURE="0",
               STUDIO_GATEWAY_CERT=os.path.join(tmp, "none.crt"), PORT=str(port))
    log = open(os.path.join(tmp, "web.log"), "w")
    web = subprocess.Popen([sys.executable, os.path.join(KIT, "web", "serve_web.py")], env=env, stdout=log, stderr=subprocess.STDOUT)
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar))

    def call(method, path, body=None, key=None, headers=None):
        h = dict(headers or {})
        h.setdefault("X-Forwarded-For", "203.0.113.9")     # as Serve's ingress would add
        if key:
            h["X-Studio-Key"] = key
        data = json.dumps(body).encode() if body is not None else None
        if data:
            h["Content-Type"] = "application/json"
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=h, method=method)
        try:
            with op.open(req, timeout=60) as r:
                return r.status, r.read(), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers)
    try:
        for _ in range(100):
            try:
                if call("GET", "/healthz")[0] == 200:
                    break
            except Exception:
                time.sleep(0.1)
        st, raw, hd = call("GET", "/")
        page = raw.decode("utf-8", "replace")
        m = re.search(r'const KEY="([^"]+)"', page)
        key = m.group(1) if m else ""
        check("page served with a session cookie and its own key", st == 200 and key and key != "__STUDIO_KEY__"
              and "HttpOnly" in hd.get("Set-Cookie", "") and "SameSite=Strict" in hd.get("Set-Cookie", ""), (st, hd.get("Set-Cookie")))
        sid1 = next((c.value for c in jar if c.name == "studio_sid"), None)
        st, raw, _ = call("GET", "/local/status")
        d = json.loads(raw or b"{}")
        check("status says web mode, not signed in", st == 200 and d.get("web") and not d.get("signed_in"), d)
        st, _, _ = call("GET", "/api/plates")
        check("lab data needs sign-in -> 401", st == 401, st)
        st, _, _ = call("POST", "/local/login", {"user": "anna", "password": "test-pass-1"})
        check("sign-in without the page key -> 403", st == 403, st)
        st, _, _ = call("POST", "/local/login", {"user": "anna", "password": "wrong"}, key)
        check("wrong password -> 401", st == 401, st)
        st, raw, _ = call("POST", "/local/login", {"user": "anna", "password": "test-pass-1"}, key)
        sid2 = next((c.value for c in jar if c.name == "studio_sid"), None)
        check("sign-in works and gives a NEW session id", st == 200 and sid2 and sid2 != sid1, (st, raw[:200]))
        st, raw, _ = call("GET", "/api/plates")
        rels = [e["rel"] for e in json.loads(raw or b"{}").get("items", [])]
        check("plates listed through NX1, own folders only", st == 200 and "Lab/exp1/v04plate.zarr" in rels
              and not any(r.startswith("Other/") for r in rels), rels)
        q = "/api/tile?rel=Lab/exp1/v04plate.zarr&well=B/2&field=0&level=0&ty=0&tx=0&channels=0,1"
        st, raw, hd = call("GET", q)
        check("tile image through the web app", st == 200 and hd.get("Content-Type", "").startswith("image/") and len(raw) > 100, st)
        st2, _, _ = call("GET", q, headers={"If-None-Match": hd.get("ETag", "")})
        check("same tile again -> 304", st2 == 304, st2)
        st, _, _ = call("GET", "/api/plate?rel=Other/x/secret.zarr")
        check("other folder still -> 403", st == 403, st)
        st, _, _ = call("POST", "/local/analyze?x=1", {}, key)
        check("files-on-this-computer feature off in web mode -> 404", st == 404, st)
        op2 = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/plates", headers={"Cookie": f"studio_sid={sid1}"})
        try:
            st = op2.open(req, timeout=20).status
        except urllib.error.HTTPError as e:
            st = e.code
        check("the old (pre-sign-in) session id gives no access", st == 401, st)
        st, _, _ = call("POST", "/local/logout", {}, key)
        st2, _, _ = call("GET", "/api/plates")
        check("sign-out ends access", st == 200 and st2 == 401, (st, st2))
        # NX1 told that the web app is a trusted front end: every web sign-in counts as outside the lab
        gwpy = os.path.join(KIT, "server", "studio_gateway.py")
        run = lambda *a: subprocess.run([sys.executable, gwpy, *a], env=gw.env, capture_output=True, text=True, check=True).stdout
        run("proxy", "127.0.0.1")
        run("adduser", "cbcs", "--folders", "*", "--password", "cbcs")
        run("shared", "cbcs", "on")
        st, _, _ = call("POST", "/local/login", {"user": "cbcs", "password": "cbcs"}, key)
        check("web: shared account refused (even with no lab networks set)", st == 403, st)
        st, _, _ = call("POST", "/local/login", {"user": "anna", "password": "test-pass-1"}, key)
        check("web: personal account without 2-factor refused", st == 403, st)
        out = run("totp", "anna")
        tkey = next(l.split(":", 1)[1].replace(" ", "").strip() for l in out.splitlines() if l.strip().startswith("key:"))
        st, raw, _ = call("POST", "/local/login", {"user": "anna", "password": "test-pass-1"}, key)
        check("web: asks for the 6-digit code", st == 401 and json.loads(raw or b"{}").get("need_code"), (st, raw[:200]))
        sys.path.insert(0, os.path.join(KIT, "server"))
        import studio_gateway as sg
        st, _, _ = call("POST", "/local/login", {"user": "anna", "password": "test-pass-1",
                                                 "code": sg.totp_code(tkey, int(time.time() // 30))}, key)
        st2, _, _ = call("GET", "/api/plates")
        check("web: password + code signs in", st == 200 and st2 == 200, (st, st2))
        with open(os.path.join(gw.env["STUDIO_STATE"], "audit.log"), encoding="utf-8") as f:
            tail = f.read()[-3000:]
        check("audit log shows the visitor's address, not the web app's", "203.0.113.9" in tail, tail[-400:])
    finally:
        web.terminate()
        web.wait(10)
        log.close()
        gw.stop()


def main():
    keep = "--keep" in sys.argv
    tmp = tempfile.mkdtemp(prefix="studio-tests-")
    print(f"Microscopy Studio tests - temp folder {tmp}")
    gw = None
    try:
        share = build_data(tmp)
        for fn, args in ((test_reader, (share,)), (test_local_tiff, (tmp,)), (test_qc, (share, tmp)), (test_app_rules, (tmp,))):
            try:
                fn(*args)
            except Exception:
                check(f"{fn.__name__} ran without crashing", False, traceback.format_exc()[-800:])
        try:
            gw, ids = test_gateway(share, tmp)
            test_worker(share, tmp, gw, ids)
        except Exception:
            check("gateway/worker tests ran without crashing", False, traceback.format_exc()[-800:])
        try:
            test_2fa(share, tmp)
        except Exception:
            check("2-factor tests ran without crashing", False, traceback.format_exc()[-800:])
        try:
            test_web(share, tmp)
        except Exception:
            check("web tests ran without crashing", False, traceback.format_exc()[-800:])
    finally:
        if gw:
            gw.stop()
        if not keep:
            shutil.rmtree(tmp, ignore_errors=True)
    n_fail = sum(1 for r in RESULTS if not r[1])
    print(f"\n{len(RESULTS) - n_fail} passed, {n_fail} failed" + (f"  (kept {tmp})" if keep else ""))
    sys.exit(1 if n_fail else 0)


if __name__ == "__main__":
    main()
