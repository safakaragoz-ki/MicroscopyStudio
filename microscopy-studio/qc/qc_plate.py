#!/usr/bin/env python3
"""qc_plate.py 2.1 - automatic quality control for OME-Zarr plates (read-only on the plates).

Two layers, both deterministic and reproducible:

ACQUISITION QC (is the dataset technically complete?)
  missing wells / fields     wells listed in the plate but absent, wells with fewer fields than the plate
  inconsistent images        channel count, Z size or field size differing from the plate's first image
  blank images               a plane that is constant (all one value): failed exposure or transfer
  Z-stack completeness       blank planes inside a stack; sharpest plane at the first/last plane
  metadata                   no physical pixel size; channels without names (info only)

IMAGE QC (per field and channel, on a reduced zoom level - fast)
  focus        normalised variance of the Laplacian vs the plate's typical value
  signal       dynamic range (99th - 5th percentile) vs the plate's typical value -> empty / dim
  SNR          dynamic range / background noise (robust MAD) -> absolute minimum and relative to the plate
  background   5th percentile; fields far above the plate's typical background are flagged
  saturation   share of pixels at the detector maximum
  intensity    robust z-score of each well's median (8+ wells)
  plate-wide   edge effect (outer vs inner wells), illumination uniformity (corner/centre of the mean field)

Flag levels: problem (dataset broken) / check (look at it) / info (metadata remarks, no effect on the verdict).

Thresholds are not fixed: qc_config.json chooses them per plate path (group, experiment) and per channel,
so a Z-stack protocol and a single-plane screen can use different rules. The thresholds used and the
config's sha256 are written into qc.json, so every verdict can be traced. --all redoes a plate when the
config changed.

Writes (default /data/omezarr/qc/<plate path without .zarr>/): qc.json, qc_fields.csv, heatmap_*.png,
illumination_*.png, qc.html, and copies them to <share>/_results/<same path>/qc/.

  python qc_plate.py "/mnt/omezarr/Wiman/DRC 250525/5f8594f9.zarr"
  python qc_plate.py --all          # every plate in the catalog whose QC is missing, older than the plate, or from another config
  python qc_plate.py --print-config # the thresholds in force (defaults + qc_config.json)
Cron (nightly, after the catalog at 02:15):
  45 2 * * * $HOME/miniconda3/envs/analysis/bin/python $HOME/bin/qc_plate.py --all >>/data/omezarr/logs/qc.txt 2>&1
"""
import argparse, csv, datetime, fcntl, fnmatch, hashlib, html, json, math, os, shutil, sys, time
import numpy as np
from scipy import ndimage as ndi

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (HERE, os.path.join(HERE, "..", "common"), os.path.expanduser("~/bin")):
    if os.path.isfile(os.path.join(_p, "omezarr_io.py")) and _p not in sys.path:
        sys.path.insert(0, _p)
import omezarr_io as oz  # noqa: E402

VERSION = "2.1.4"
SHARE = os.environ.get("QC_SHARE", "/mnt/omezarr")
OUT_ROOT = os.environ.get("QC_OUT", "/data/omezarr/qc")
CATALOG = os.environ.get("QC_CATALOG", "/data/omezarr/catalog/catalog.json")
LOGS = os.environ.get("QC_LOGS", "/data/omezarr/logs")
CONFIG = os.environ.get("QC_CONFIG", "/data/omezarr/qc_config.json")
SNR_CAP = 1e4
WORKERS = int(os.environ.get("QC_WORKERS", str(min(8, os.cpu_count() or 1))))

DEFAULTS = {
    "focus_low": 0.45,          # sharpness below 45 % of the plate's typical -> out of focus
    "signal_low": 0.35,         # dynamic range below 35 % of typical -> empty / dim
    "snr_min": 3.0,             # absolute SNR below this -> low signal-to-noise
    "snr_low": 0.2,             # SNR below 20 % of the plate's typical -> low signal-to-noise
    "background_high": 2.5,     # background above 2.5x the plate's typical -> high background
    "saturated": 0.005,         # > 0.5 % clipped pixels -> saturated
    "z_outlier": 3.5,           # robust z-score of the well median intensity
    "min_wells_for_outliers": 8,
    "edge_effect": 0.20,        # outer vs inner wells differ by more than 20 %
    "illumination": 0.70,       # corner/centre below 0.70 -> uneven illumination
    "fields_flagged_problem": 0.10,  # more than 10 % of fields flagged -> verdict 'problem'
    "focus_channels": ["*dapi*", "*hoechst*", "*33342*", "*nuc*", "*draq5*"],  # focus is judged on nuclear stains only
                                # (sparse or cytoplasmic channels give unreliable sharpness); none matching -> first channel
    "check_z_stack": True,      # per-plane checks of Z-stacks (blank planes, focus at the stack edge)
    "max_side": 600,            # analyse the zoom level closest to this many pixels
}


# ---------------------------------------------------------------- config
def load_config():
    """qc_config.json: {"defaults": {...}, "rules": [{"name": "...", "match": "Wiman/*", "channel": "DAPI*", "set": {...}}]}"""
    try:
        with open(CONFIG, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return {}, None
    cfg = json.loads(raw.decode("utf-8"))
    unknown = set(cfg.get("defaults", {})) | {k for r in cfg.get("rules", []) for k in r.get("set", {})}
    unknown -= set(DEFAULTS)
    if unknown:
        raise ValueError(f"{CONFIG}: unknown threshold names {sorted(unknown)}; known: {sorted(DEFAULTS)}")
    return cfg, hashlib.sha256(raw).hexdigest()


def thresholds(cfg, rel, channel=None):
    """Defaults, then the config's defaults, then every matching rule in order (later rules win).
    Plate-wide rules have no 'channel'; with a channel given, rules with a matching 'channel' apply too."""
    t = dict(DEFAULTS)
    t.update(cfg.get("defaults", {}))
    used = []
    for r in cfg.get("rules", []):
        if not fnmatch.fnmatch(rel, r.get("match", "*")):
            continue
        if "channel" in r and (channel is None or not fnmatch.fnmatch(channel, r["channel"])):
            continue
        t.update(r.get("set", {}))
        used.append(r.get("name") or r.get("match", "*"))
    return t, used


# ---------------------------------------------------------------- helpers
def now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def clean(o):
    """JSON-safe: NaN/inf -> None, numpy -> python."""
    if isinstance(o, dict):
        return {str(k): clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple, set)):
        return [clean(v) for v in o]
    if isinstance(o, (np.floating, float)):
        return float(o) if math.isfinite(o) else None
    if isinstance(o, np.integer):
        return int(o)
    if isinstance(o, np.bool_):
        return bool(o)
    return o


def detector_max(dtype, observed):
    if np.issubdtype(dtype, np.integer):
        for bits in (8, 10, 12, 14, 16):
            if observed <= 2 ** bits - 1:
                return 2 ** bits - 1
        return np.iinfo(dtype).max
    return observed


def robust_z(x):
    x = np.asarray(x, float)
    med = np.nanmedian(x)
    mad = np.nanmedian(np.abs(x - med)) * 1.4826
    return (x - med) / mad if mad > 0 else np.zeros_like(x)


def focus_score(p):
    lap = ndi.laplace(ndi.gaussian_filter(p, 1.0))
    return float(lap.var() / max(float(p.mean()), 1e-6) ** 2)


def plane_stats(raw):
    p = raw.astype(np.float32)
    pmin, p5, p50, p99, pmax = (float(v) for v in np.percentile(p, [0, 5, 50, 99, 100]))
    blank = pmax == pmin
    bg = p[p <= p50]
    noise = float(np.median(np.abs(bg - np.median(bg))) * 1.4826) if bg.size else 0.0
    if noise == 0 and np.issubdtype(raw.dtype, np.integer):
        noise = 0.5          # quantisation floor: integer data never has less noise than half a grey level
    signal = p99 - p5
    snr = min(signal / noise, SNR_CAP) if noise > 0 else (SNR_CAP if signal > 0 else 0.0)
    dmax = detector_max(raw.dtype, pmax)
    sat = float(np.mean(raw >= dmax)) if pmax >= dmax and not blank else 0.0
    return dict(focus=0.0 if blank else focus_score(p), signal=signal, background=p5, median=p50,
                noise=noise, snr=float(snr), saturated=sat, maxval=pmax, blank=bool(blank)), p


def heatmap(path, rows, cols, values, title, cmap="viridis", flagged=None):
    import matplotlib
    matplotlib.use("Agg")
    from matplotlib import pyplot as plt
    grid = np.full((len(rows), len(cols)), np.nan)
    for (r, c), v in values.items():
        if r in rows and c in cols and v is not None:
            grid[rows.index(r), cols.index(c)] = v
    fig, ax = plt.subplots(figsize=(max(4, len(cols) * 0.42 + 1.5), max(2.6, len(rows) * 0.42 + 1)))
    im = ax.imshow(grid, cmap=cmap, aspect="equal")
    ax.set_xticks(range(len(cols)), cols, fontsize=7)
    ax.set_yticks(range(len(rows)), rows, fontsize=7)
    for (r, c) in (flagged or []):
        ax.add_patch(plt.Rectangle((cols.index(c) - .5, rows.index(r) - .5), 1, 1, fill=False, ec="red", lw=1.8))
    ax.set_title(title, fontsize=10)
    fig.colorbar(im, ax=ax, shrink=0.8)
    fig.tight_layout()
    fig.savefig(path, dpi=110)
    plt.close(fig)


def gray_png(path, img, title):
    import matplotlib
    matplotlib.use("Agg")
    from matplotlib import pyplot as plt
    fig, ax = plt.subplots(figsize=(3.4, 3.2))
    im = ax.imshow(img / max(float(np.nanmax(img)), 1e-6), cmap="magma", vmin=0, vmax=1)
    ax.set_title(title, fontsize=9)
    ax.axis("off")
    fig.colorbar(im, ax=ax, shrink=0.8)
    fig.tight_layout()
    fig.savefig(path, dpi=100)
    plt.close(fig)


# ---------------------------------------------------------------- the QC
def scan_wells(ctx, wells):
    """Per-plane statistics and acquisition checks for some wells (runs in a worker process)."""
    zpath, chans, nch, nz, ref_yx, lev = ctx["zpath"], ctx["chans"], ctx["nch"], ctx["nz"], ctx["ref_yx"], ctx["lev"]
    plate = oz.open_plate(zpath)
    flags, rows_out, zprofiles = [], [], []
    mean_field, n_mean = [None] * nch, [0] * nch
    t_read = t_calc = 0.0

    def flag(level, well, field, channel, check, detail):
        flags.append(dict(level=level, well=well, field=str(field), channel=channel, check=check, detail=detail))

    for w in wells:
        wname = oz.Plate.well_name(w)
        r, c = w.split("/")[0], w.split("/")[-1]
        if not os.path.isdir(os.path.join(zpath, w)):
            flag("problem", wname, "all", "all", "missing well", "listed in the plate but has no data")
            continue
        fields = plate.fields(w)
        if len(fields) < ctx["expected_fields"]:
            flag("check", wname, "all", "all", "missing fields", f"{len(fields)} of {ctx['expected_fields']} fields")
        for fpath in fields:
            t0 = time.time()
            try:
                img = plate.image(w, fpath)
            except Exception as ex:
                flag("problem", wname, fpath, "all", "unreadable", f"{type(ex).__name__}: {ex}"[:200])
                rows_out.append(dict(well=wname, row=r, col=c, field=fpath, channel="all", error=str(ex)[:200]))
                continue
            t_read += time.time() - t0
            if img.size("c") != nch or img.size("z") != nz or img.yx(0) != ref_yx:
                flag("problem", wname, fpath, "all", "inconsistent image",
                     f"c={img.size('c')} z={img.size('z')} yx={img.yx(0)}; plate has c={nch} z={nz} yx={ref_yx}")
            flev = min(lev, len(img.levels) - 1)
            for ci in range(min(nch, img.size("c"))):
                ch = chans[ci]
                t0 = time.time()
                try:
                    raw = img.read(flev, c=ci, z=None)
                except Exception as ex:
                    flag("problem", wname, fpath, ch, "unreadable", f"{type(ex).__name__}: {ex}"[:200])
                    rows_out.append(dict(well=wname, row=r, col=c, field=fpath, channel=ch, error=str(ex)[:200]))
                    continue
                t1 = time.time()
                t_read += t1 - t0
                st, p = plane_stats(raw)
                if st["blank"]:
                    flag("problem", wname, fpath, ch, "blank image", f"every pixel is {st['maxval']:.0f}")
                rows_out.append(dict(well=wname, row=r, col=c, field=fpath, channel=ch, **st))
                if not st["blank"]:
                    if mean_field[ci] is None:
                        mean_field[ci] = np.zeros(p.shape, np.float64)
                    if p.shape == mean_field[ci].shape:
                        mean_field[ci] += p
                        n_mean[ci] += 1
                t_calc += time.time() - t1
            # Z-stack: every plane present and not blank; is the sharpest plane inside the stack?
            if img.size("z") > 2 and ctx["check_z"]:
                nzi = img.size("z")
                scores, blanks = [], []
                for zi in range(nzi):
                    pl = img.read(flev, c=0, z=zi)
                    if pl.max() == pl.min():
                        blanks.append(zi)
                        scores.append(0.0)
                    else:
                        scores.append(focus_score(pl.astype(np.float32)))
                best = int(np.argmax(scores))
                zprofiles.append(dict(well=wname, field=fpath, best_z=best, n_z=nzi, blank_planes=blanks))
                if blanks and len(blanks) < nzi:
                    flag("problem", wname, fpath, chans[0], "incomplete Z-stack", f"blank planes {blanks} of 0-{nzi - 1}")
                if len(blanks) < nzi and best in (0, nzi - 1):
                    flag("check", wname, fpath, chans[0], "focus at stack edge",
                         f"sharpest plane is {best} of 0-{nzi - 1}: the stack may not cover the cells")
    return dict(flags=flags, rows=rows_out, zprofiles=zprofiles, mean_field=mean_field, n_mean=n_mean,
                t_read=t_read, t_calc=t_calc)


def qc_plate(zpath, out=None, max_side=None, copy=True, workers=None):
    t0 = time.time()
    zpath = os.path.realpath(zpath)
    share = os.path.realpath(SHARE)
    rel = os.path.relpath(zpath, share).replace(os.sep, "/") if zpath.startswith(share + os.sep) else os.path.basename(zpath)
    stem = rel[:-5] if rel.lower().endswith(".zarr") else rel
    out = os.path.realpath(out or os.path.join(OUT_ROOT, stem))
    if out == zpath or out.startswith(zpath + os.sep):
        raise ValueError("refusing to write inside the plate")
    cfg, cfg_sha = load_config()
    T, rules_used = thresholds(cfg, rel)
    max_side = int(max_side or T["max_side"])
    plate = oz.open_plate(zpath)
    rows, cols, wells = plate.rows, plate.columns, plate.wells
    os.makedirs(out, exist_ok=True)
    flags = []

    def flag(level, well, field, channel, check, detail):
        flags.append(dict(level=level, well=well, field=str(field), channel=channel, check=check, detail=detail))

    ref, _, _ = plate.first_image()
    if ref is None:
        raise ValueError("the plate has no readable image")
    chans = [c["label"] for c in ref.channels]
    nch, nz, ref_yx = ref.size("c"), ref.size("z"), ref.yx(0)
    lev = ref.level_for(max_side)
    ps = ref.pixel_size(0)
    if not ps.get("x"):
        flag("info", "all", "all", "all", "no pixel size", "no physical pixel size in the metadata: sizes stay in pixels")
    unnamed = [c["label"] for c in ref.channels if c["label"].startswith("ch") and c["label"][2:].isdigit()]
    if unnamed:
        flag("info", "all", "all", "all", "unnamed channels", f"channels without a name: {', '.join(unnamed)}")
    chT = {ch: thresholds(cfg, rel, ch) for ch in chans}

    # ---- acquisition QC: completeness and consistency, plus the per-plane statistics.
    # Wells are split over parallel processes: reading many small chunk files over the SMB share is
    # latency-bound, so several readers at once are much faster than one.
    expected_fields = int(plate.field_count or max((len(plate.fields(w)) for w in wells), default=0))
    ctx = dict(zpath=zpath, chans=chans, nch=nch, nz=nz, ref_yx=ref_yx, lev=lev, expected_fields=expected_fields,
               check_z=bool(chT[chans[0]][0]["check_z_stack"]) if chans else False)
    nw = max(1, min(int(workers or WORKERS), len(wells)))
    groups = [wells[i::nw] for i in range(nw)]
    if nw == 1:
        parts = [scan_wells(ctx, wells)]
    else:
        import multiprocessing as mp
        from concurrent.futures import ProcessPoolExecutor
        with ProcessPoolExecutor(nw, mp_context=mp.get_context("spawn")) as ex:
            parts = list(ex.map(scan_wells, [ctx] * nw, groups))
    rows_out, zprofiles = [], []
    mean_field, n_mean = [None] * nch, [0] * nch
    t_read = t_calc = 0.0
    n_before = len(flags)
    for part in parts:
        flags.extend(part["flags"])
        rows_out.extend(part["rows"])
        zprofiles.extend(part["zprofiles"])
        t_read += part["t_read"]
        t_calc += part["t_calc"]
        for ci in range(nch):
            mf = part["mean_field"][ci]
            if mf is not None:
                if mean_field[ci] is None:
                    mean_field[ci] = np.zeros_like(mf)
                if mf.shape == mean_field[ci].shape:
                    mean_field[ci] += mf
                    n_mean[ci] += part["n_mean"][ci]
    order = {oz.Plate.well_name(w): i for i, w in enumerate(wells)}
    rows_out.sort(key=lambda x: (order.get(x["well"], 0), str(x["field"]), x["channel"]))
    flags[n_before:] = sorted(flags[n_before:], key=lambda f: (order.get(f["well"], 0), f["field"]))

    # ---- image QC, relative to this plate
    good = [x for x in rows_out if "error" not in x and not x.get("blank")]
    fpat = [p.lower() for p in T["focus_channels"]]
    focus_chans = [ch for ch in chans if any(fnmatch.fnmatch(ch.lower(), p) for p in fpat)] or chans[:1]
    per_ch = {}
    for ch in chans:
        t, used = chT[ch]
        xs = [x for x in good if x["channel"] == ch]
        if not xs:
            continue
        fmed = float(np.median([x["focus"] for x in xs]))
        smed = float(np.median([x["signal"] for x in xs]))
        nmed = float(np.median([x["snr"] for x in xs]))
        bmed = float(np.median([x["background"] for x in xs]))
        per_ch[ch] = dict(focus_median=fmed, signal_median=smed, snr_median=nmed, background_median=bmed,
                          saturated_fields=sum(1 for x in xs if x["saturated"] > t["saturated"]), rules=used)
        for x in xs:
            x["focus_rel"] = x["focus"] / fmed if fmed > 0 else 1.0
            x["signal_rel"] = x["signal"] / smed if smed > 0 else 1.0
            x["snr_rel"] = x["snr"] / nmed if nmed > 0 else 1.0
            dim = x["signal_rel"] < t["signal_low"]
            if dim:   # an empty field has no edges and little signal: it is reported once, as empty, not also as blurred/noisy
                flag("check", x["well"], x["field"], ch, "empty or dim", f"signal {x['signal_rel']:.0%} of the plate's typical")
            elif ch in focus_chans and x["focus_rel"] < t["focus_low"]:
                flag("check", x["well"], x["field"], ch, "out of focus", f"sharpness {x['focus_rel']:.0%} of the plate's typical")
            if not dim and (x["snr"] < t["snr_min"] or x["snr_rel"] < t["snr_low"]):
                flag("check", x["well"], x["field"], ch, "low signal-to-noise", f"SNR {x['snr']:.1f} (plate typical {nmed:.1f})")
            if bmed > 0 and x["background"] > t["background_high"] * bmed:
                flag("check", x["well"], x["field"], ch, "high background", f"background {x['background'] / bmed:.1f}x the plate's typical")
            if x["saturated"] > t["saturated"]:
                flag("check", x["well"], x["field"], ch, "saturated", f"{x['saturated']:.1%} of pixels clipped at {x['maxval']:.0f}")

    # per-well table, outliers, edge effect
    wells_tab = {}
    for x in good:
        d = wells_tab.setdefault((x["row"], x["col"]), {"well": x["well"], "row": x["row"], "col": x["col"]})
        for m in ("focus_rel", "signal_rel", "snr_rel", "saturated", "median", "background"):
            d.setdefault(f"{m}|{x['channel']}", []).append(x.get(m, np.nan))
    for d in wells_tab.values():
        for k in [k for k in d if "|" in k]:
            v = [a for a in d[k] if a is not None and np.isfinite(a)]
            d[k] = float(np.mean(v)) if v else None
    edge = {}
    for ch in per_ch:
        t = chT[ch][0]
        keys = [k for k in wells_tab if wells_tab[k].get(f"median|{ch}") is not None]
        if len(keys) >= t["min_wells_for_outliers"]:
            for k, zz in zip(keys, robust_z([wells_tab[k][f"median|{ch}"] for k in keys])):
                wells_tab[k][f"z|{ch}"] = float(zz)
                if abs(zz) > t["z_outlier"]:
                    flag("check", wells_tab[k]["well"], "all", ch, "intensity outlier",
                         f"well median {'above' if zz > 0 else 'below'} the plate (robust z = {zz:+.1f})")
        if len(rows) > 2 and len(cols) > 2:
            def outer(r, c):
                return r in (rows[0], rows[-1]) or c in (cols[0], cols[-1])
            o = [wells_tab[k][f"median|{ch}"] for k in keys if outer(*k)]
            i = [wells_tab[k][f"median|{ch}"] for k in keys if not outer(*k)]
            if o and i:
                ratio = float(np.median(o) / max(np.median(i), 1e-6))
                edge[ch] = ratio
                if abs(ratio - 1) > t["edge_effect"]:
                    flag("check", "edge", "all", ch, "edge effect", f"outer wells {ratio:.0%} of inner wells' intensity")

    # illumination (mean of all fields)
    illum = {}
    for ci, ch in enumerate(chans):
        if mean_field[ci] is None or not n_mean[ci]:
            continue
        mf = ndi.gaussian_filter(mean_field[ci] / n_mean[ci], max(mean_field[ci].shape) / 40)
        h, w = mf.shape
        b = max(2, min(h, w) // 8)
        corners = np.mean([mf[:b, :b].mean(), mf[:b, -b:].mean(), mf[-b:, :b].mean(), mf[-b:, -b:].mean()])
        centre = mf[h // 2 - b:h // 2 + b, w // 2 - b:w // 2 + b].mean()
        ratio = float(corners / max(centre, 1e-6))
        illum[ch] = ratio
        gray_png(os.path.join(out, f"illumination_{ci}.png"), mf, f"mean field: {ch} (corner/centre {ratio:.2f})")
        if ratio < chT[ch][0]["illumination"]:
            flag("check", "all", "all", ch, "uneven illumination",
                 f"corners {ratio:.0%} as bright as the centre; consider flat-field correction (BaSiC)")

    # heatmaps
    def rc(wname):
        for r in rows:
            if wname.startswith(r) and wname[len(r):] in cols:
                return (r, wname[len(r):])
        return None
    by_check = {}
    for f in flags:
        if f["well"] not in ("all", "edge"):
            by_check.setdefault(f["check"], set()).add(f["well"])
    pics = []
    for ci, ch in enumerate(chans):
        if ch not in per_ch:
            continue
        for m, title, cmap, chks in (("focus_rel", "sharpness (1 = plate typical)", "viridis", ["out of focus"]),
                                     ("snr_rel", "signal-to-noise (1 = plate typical)", "viridis", ["low signal-to-noise", "empty or dim"]),
                                     ("median", "median intensity", "magma", ["intensity outlier", "saturated"]),
                                     ("background", "background (5th percentile)", "magma", ["high background"])):
            vals = {k: d.get(f"{m}|{ch}") for k, d in wells_tab.items()}
            fw = [x for x in (rc(wn) for ck in chks for wn in by_check.get(ck, [])) if x]
            name = f"heatmap_{m}_{ci}.png"
            heatmap(os.path.join(out, name), rows, cols, vals, f"{ch}: {title}", cmap, fw)
            pics.append(name)

    real = [f for f in flags if f["level"] != "info"]
    n_problem = sum(1 for f in real if f["level"] == "problem")
    n_fields = len({(x["well"], x["field"]) for x in rows_out})
    bad_fields = {(f["well"], f["field"]) for f in real if f["field"] != "all"}
    verdict = ("problem" if n_problem or len(bad_fields) > T["fields_flagged_problem"] * max(n_fields, 1)
               else "check" if real else "ok")
    summary = dict(version=VERSION, plate=rel, name=plate.name, checked=now(), seconds=round(time.time() - t0, 1),
                   verdict=verdict, workers=nw, read_seconds=round(t_read, 1), compute_seconds=round(t_calc, 1),
                   n_wells=len(wells), n_fields=n_fields, expected_fields=expected_fields,
                   n_flags=len(real), n_problems=n_problem, n_info=len(flags) - len(real),
                   n_fields_flagged=len(bad_fields), channels=chans, level=ref.levels[lev], z_planes=nz,
                   pixel_size=ps, ngff=ref.ngff_version, per_channel=per_ch, illumination=illum, edge_effect=edge,
                   z_profiles=zprofiles[:1000],
                   flagged_wells=sorted({f["well"] for f in real if f["well"] not in ("all", "edge")}),
                   flags=flags[:3000], wells=list(wells_tab.values()), pictures=pics,
                   thresholds=T, channel_thresholds={ch: v[0] for ch, v in chT.items() if v[0] != T}, focus_channels=focus_chans,
                   config=dict(path=CONFIG if cfg_sha else None, sha256=cfg_sha, rules_used=rules_used))
    summary = clean(summary)
    with open(os.path.join(out, "qc.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=1, allow_nan=False)
    keys = ["well", "row", "col", "field", "channel", "focus", "focus_rel", "signal", "signal_rel", "snr", "snr_rel",
            "background", "noise", "median", "saturated", "maxval", "blank", "error"]
    with open(os.path.join(out, "qc_fields.csv"), "w", newline="", encoding="utf-8") as f:
        wr = csv.DictWriter(f, keys, extrasaction="ignore")
        wr.writeheader()
        wr.writerows(rows_out)
    write_html(out, summary)
    if copy:
        dst = os.path.join(SHARE, "_results", stem, "qc")
        os.makedirs(dst, exist_ok=True)
        for n in os.listdir(out):
            if os.path.isfile(os.path.join(out, n)):
                shutil.copyfile(os.path.join(out, n), os.path.join(dst, n))
    return summary


def write_html(out, s):
    color = {"ok": "#12a150", "check": "#d98e04", "problem": "#d63c3c"}[s["verdict"]]
    words = {"ok": "No problems found", "check": "Some fields or wells need a look", "problem": "Problems found"}[s["verdict"]]
    by = {}
    for f in s["flags"]:
        by.setdefault((f["level"], f["check"]), []).append(f)
    order = {"problem": 0, "check": 1, "info": 2}

    def where(v):
        return ", ".join(sorted({x["well"] + ("" if x["field"] == "all" else " f" + x["field"]) for x in v}))[:400]
    rows = "".join(
        f"<tr class='{lv}'><td>{html.escape(lv)}</td><td>{html.escape(k)}</td><td>{len(v)}</td><td>{html.escape(where(v))}</td>"
        f"<td class=m>{html.escape(v[0]['detail'])}</td></tr>"
        for (lv, k), v in sorted(by.items(), key=lambda kv: (order.get(kv[0][0], 3), kv[0][1])))

    def fmt(v):
        return "-" if v is None else f"{v:.3g}"
    chans = "".join(
        f"<tr><td>{html.escape(c)}</td><td>{fmt(d['focus_median'])}</td><td>{fmt(d['snr_median'])}</td><td>{fmt(d['background_median'])}</td>"
        f"<td>{d['saturated_fields']}</td><td>{fmt(s['illumination'].get(c))}</td><td>{fmt(s['edge_effect'].get(c))}</td>"
        f"<td class=m>{html.escape(', '.join(d['rules']) or 'defaults')}</td></tr>" for c, d in s["per_channel"].items())
    pics = "".join(f'<img src="{html.escape(p)}">' for p in s["pictures"])
    ill = "".join(f'<img src="illumination_{i}.png">' for i in range(len(s["channels"]))
                  if os.path.exists(os.path.join(out, f"illumination_{i}.png")))
    cfg = s["config"]
    ps = s.get("pixel_size") or {}
    psz = f"{ps.get('x'):.3g} {ps.get('unit') or ''}/px" if ps.get("x") else "pixel size unknown"
    page = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>QC - {html.escape(s['plate'])}</title>
<style>body{{font-family:system-ui,sans-serif;margin:24px;max-width:1300px;color:#222}}h1{{margin:0}}
.v{{display:inline-block;padding:6px 12px;border-radius:8px;color:#fff;background:{color};font-weight:600;margin:10px 0}}
table{{border-collapse:collapse;margin:8px 0 18px}}td,th{{border-bottom:1px solid #ddd;padding:5px 10px;text-align:left;font-size:14px}}
tr.problem td:first-child{{color:#d63c3c;font-weight:600}}tr.check td:first-child{{color:#b07000}}tr.info td{{color:#777}}
img{{max-width:420px;margin:6px;border:1px solid #eee}}.m{{color:#666}}</style></head><body>
<h1>Plate QC</h1><div class="m">{html.escape(s['plate'])} &middot; {s['n_wells']} wells, {s['n_fields']} fields, {s['z_planes']} Z &middot; {html.escape(psz)}
&middot; NGFF {html.escape(str(s['ngff']))} &middot; checked {s['checked']} in {s['seconds']} s (zoom level {html.escape(str(s['level']))})</div>
<div class="v">{words}: {s['n_flags']} flags ({s['n_problems']} problems) in {s['n_fields_flagged']} fields</div>
<h2>Findings</h2><table><tr><th>level</th><th>check</th><th>count</th><th>where</th><th>example</th></tr>{rows or '<tr><td colspan=5>none</td></tr>'}</table>
<h2>Channels</h2><table><tr><th>channel</th><th>typical sharpness</th><th>typical SNR</th><th>typical background</th><th>saturated fields</th><th>illumination corner/centre</th><th>outer/inner wells</th><th>rules</th></tr>{chans}</table>
<h2>Plate maps</h2><p class="m">Red boxes: wells with a finding for that map.</p>{pics}
<h2>Illumination (mean of all fields)</h2>{ill}
<p class="m">Thresholds: {html.escape(json.dumps(s['thresholds']))}<br>
Config: {html.escape(str(cfg['path'] or 'built-in defaults'))} {('sha256 ' + cfg['sha256'][:12]) if cfg['sha256'] else ''}; rules: {html.escape(', '.join(cfg['rules_used']) or 'none')}.<br>
Per-field table: qc_fields.csv. QC {s['version']}: deterministic, nothing in the plate is changed.</p>
</body></html>"""
    with open(os.path.join(out, "qc.html"), "w", encoding="utf-8") as f:
        f.write(page)


def run_all(args):
    os.makedirs(LOGS, exist_ok=True)
    lock = open(os.path.join(LOGS, ".qc.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print(f"[{now()}] another QC run is busy", flush=True)
        return
    with open(CATALOG, encoding="utf-8") as f:
        items = [e for e in json.load(f)["items"] if e.get("kind") == "plate"]
    _, cfg_sha = load_config()
    for e in items:
        zpath = os.path.join(SHARE, e["rel"])
        stem = e["rel"][:-5] if e["rel"].lower().endswith(".zarr") else e["rel"]
        done = os.path.join(SHARE, "_results", stem, "qc", "qc.json")
        meta = next((os.path.join(zpath, m) for m in (".zattrs", "zarr.json") if os.path.exists(os.path.join(zpath, m))), None)
        if meta is None:
            print(f"[{now()}] QC skipped {e['rel']}: no .zattrs or zarr.json", flush=True)
            continue
        if not args.force and os.path.exists(done) and os.path.getmtime(done) > os.path.getmtime(meta):
            try:   # redo when the plate was checked with other thresholds or an older QC
                with open(done, encoding="utf-8") as f:
                    old = json.load(f)
                if old.get("version") == VERSION and (old.get("config") or {}).get("sha256") == cfg_sha:
                    continue
            except Exception:
                pass
        print(f"[{now()}] QC start {e['rel']}", flush=True)
        try:
            s = qc_plate(zpath, max_side=args.size, workers=args.workers)
            print(f"[{now()}] QC {e['rel']}: {s['verdict']} ({s['n_flags']} flags, {s['seconds']} s)", flush=True)
        except Exception as ex:
            print(f"[{now()}] QC FAILED {e['rel']}: {type(ex).__name__}: {ex}", flush=True)
    print(f"[{now()}] QC run finished: {len(items)} plates in the catalog", flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("plate", nargs="?")
    ap.add_argument("--all", action="store_true", help="every plate in the catalog that needs QC")
    ap.add_argument("--force", action="store_true", help="with --all: redo every plate")
    ap.add_argument("--out")
    ap.add_argument("--size", type=int, default=None, help="analyse the zoom level closest to this many pixels")
    ap.add_argument("--no-copy", action="store_true", help="do not copy to <share>/_results/.../qc")
    ap.add_argument("--workers", type=int, default=None, help=f"parallel readers (default {WORKERS}, env QC_WORKERS)")
    ap.add_argument("--print-config", action="store_true", help="show the thresholds in force and exit")
    a = ap.parse_args()
    if a.print_config:
        cfg, sha = load_config()
        print(json.dumps(dict(config_file=CONFIG if sha else None, sha256=sha, defaults=thresholds(cfg, "")[0],
                              rules=cfg.get("rules", [])), indent=1))
        return
    if a.all:
        return run_all(a)
    if not a.plate:
        ap.error("give a plate, or --all")
    s = qc_plate(a.plate, a.out, a.size, not a.no_copy, a.workers)
    print(f"{s['plate']}: {s['verdict'].upper()}  {s['n_flags']} flags in {s['n_fields_flagged']} fields  ({s['seconds']} s)")
    print(f"  time: {s['workers']} parallel readers; summed over them {s['read_seconds']} s reading, {s['compute_seconds']} s computing")
    for f in s["flags"][:20]:
        print(f"  {f['level']:7} {f['check']:22} {f['well']:6} field {f['field']:4} {f['channel']:10} {f['detail']}")
    if len(s["flags"]) > 20:
        print(f"  ... {len(s['flags']) - 20} more in qc.html")


if __name__ == "__main__":
    main()
