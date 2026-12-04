#!/usr/bin/env python3
"""Microscopy Studio - the app on your computer.

Opens a page in your browser (only on this computer, 127.0.0.1). You sign in with the
username and password you were given; the app then talks to the lab server (NX1) over an
encrypted connection that only trusts the lab server's own certificate (gateway.crt).

  python run_app.py            start and open the browser
  python run_app.py --no-browser
"""
import base64, datetime, io, json, os, secrets, socket, ssl, sys, threading, time, traceback
import http.server, socketserver, urllib.error, urllib.parse, urllib.request, webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
VERSION = "2.1.0"
HOME = os.path.join(os.path.expanduser("~"), "MicroscopyStudio")
SETTINGS = os.path.join(HOME, "settings.json")
MAX_UPLOAD = 8 * 1024 ** 3      # streamed to a temporary file, never held in memory

KEY = secrets.token_urlsafe(24)         # the page gets this; other web sites cannot call the app without it
STATE = {"token": None, "user": None}


def load_config():
    cfg = {"app_name": "Microscopy Studio", "gateway_url": "", "port": 8410, "support": "",
           "share_path": "", "mode": "auto"}
    try:
        with open(os.path.join(HERE, "config.json"), encoding="utf-8") as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        pass
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            s = json.load(f)
        if s.get("gateway_url"):
            cfg["gateway_url"] = s["gateway_url"]
    except (FileNotFoundError, ValueError):
        pass
    return cfg


def url_allowed(url):
    """Remote lab servers only over https (encrypted, certificate-pinned). Plain http only to this computer."""
    u = urllib.parse.urlsplit(url)
    return u.scheme == "https" or (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost"))


CFG = load_config()
if CFG.get("gateway_url") and not url_allowed(CFG["gateway_url"]):
    print("  The configured lab server address is not https:// - refusing to use it.", flush=True)
    CFG["gateway_url"] = ""


def ssl_ctx():
    crt = os.path.join(HERE, "gateway.crt")
    if not os.path.exists(crt):
        return ssl.create_default_context()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = False          # the lab server is trusted by its exact certificate, not by its name
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_verify_locations(crt)
    return ctx


SSL = ssl_ctx()


def gateway(path, method="GET", body=None, timeout=120, extra_headers=None, want_headers=False):
    base = SHARE_GW["url"] if STATE.get("mode") == "share" else CFG["gateway_url"]
    url = (base or "").rstrip("/") + path
    if not url_allowed(url):
        res = (502, "application/json", json.dumps({"error": "no https:// lab server address is set (Settings)"}).encode())
        return res + ({},) if want_headers else res
    headers = {"Content-Type": "application/json"}
    if STATE["token"]:
        headers["Authorization"] = "Bearer " + STATE["token"]
    headers.update(extra_headers or {})
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=SSL if url.startswith("https") else None) as r:
            res = (r.status, r.headers.get("Content-Type", "application/octet-stream"), r.read())
            return res + ({k: r.headers[k] for k in ("ETag", "Cache-Control") if r.headers.get(k)},) if want_headers else res
    except urllib.error.HTTPError as e:
        if e.code == 401:
            STATE["token"] = None
        res = (e.code, e.headers.get("Content-Type", "application/json"), e.read())
        return res + ({k: e.headers[k] for k in ("ETag",) if e.headers.get(k)},) if want_headers else res
    except (urllib.error.URLError, socket.timeout, ConnectionError, ssl.SSLError) as e:
        why = getattr(e, "reason", e)
        msg = (f"Cannot reach the lab server at {CFG['gateway_url']} ({why}). "
               "Are you on the lab network or VPN? If the address changed, set it under Settings.")
        res = (502, "application/json", json.dumps({"error": msg, "offline": True}).encode())
        return res + ({},) if want_headers else res


# ------------------------------------------------------------- local analysis (on this computer)
def read_image(path, z="middle"):
    """(channels, y, x) from a local file, using the axes in the file's own metadata. TIFFs are read lazily:
    only the plane(s) needed are loaded, so a large stack does not fill the memory."""
    sys.path.insert(0, HERE)
    import omezarr_io as oz
    arr, axes, meta, close = oz.open_local(path)
    try:
        return oz.to_cyx(arr, axes, z=z), axes, meta
    finally:
        close()


def segment(plane, method, diameter, min_size):
    import numpy as np
    from scipy import ndimage as ndi
    if method == "cellpose":
        try:
            from cellpose import models
            try:
                import torch
                gpu = bool(torch.cuda.is_available() or (getattr(torch.backends, "mps", None) and torch.backends.mps.is_available()))
            except Exception:
                gpu = False
            m = models.CellposeModel(gpu=gpu)
            masks = m.eval(plane, diameter=diameter or None)[0]
            return masks.astype(np.int32), "Cellpose (this computer, %s)" % ("GPU" if gpu else "CPU")
        except ImportError:
            pass
    from skimage import filters, measure, morphology, segmentation, feature
    sm = filters.gaussian(plane, 1.5, preserve_range=True)
    th = filters.threshold_otsu(sm)
    fg = morphology.remove_small_objects(sm > th, max(min_size, 1))
    fg = ndi.binary_fill_holes(fg)
    dist = ndi.distance_transform_edt(fg)
    md = max(3, int((diameter or 12) / 3))
    peaks = feature.peak_local_max(dist, min_distance=md, labels=measure.label(fg), exclude_border=False)
    markers = np.zeros(plane.shape, np.int32)
    markers[tuple(peaks.T)] = np.arange(1, len(peaks) + 1)
    lab = segmentation.watershed(-dist, markers, mask=fg)
    lab = morphology.remove_small_objects(lab, max(min_size, 1))
    return lab.astype(np.int32), "classic (threshold + watershed)" + (
        " - Cellpose is not installed here, used classic" if method == "cellpose" else "")


def png_from_rgb(rgb):
    from PIL import Image
    b = io.BytesIO()
    Image.fromarray(rgb).save(b, "PNG")
    return b.getvalue()


def analyze_local(name, path, q):
    import numpy as np
    from skimage import measure, segmentation
    t0 = time.time()
    img, axes, meta = read_image(path, q.get("z", "middle") or "middle")
    if img.shape[1] * img.shape[2] > 400_000_000:
        raise ValueError("this plane is larger than 400 megapixels; crop it first")
    nch = img.shape[0]
    ch = min(int(q.get("channel", 0) or 0), nch - 1)
    method = q.get("method", "classic")
    diameter = float(q.get("diameter") or 0) or None
    min_size = int(q.get("min_size") or 30)
    lab, used = segment(img[ch], method, diameter, min_size)
    props = measure.regionprops_table(lab, intensity_image=np.moveaxis(img, 0, -1),
                                      properties=("label", "area", "centroid", "eccentricity", "intensity_mean"))
    n = len(props["label"])
    cols = ["label", "area", "centroid-0", "centroid-1", "eccentricity"] + [f"intensity_mean-{i}" for i in range(nch)]
    lines = [",".join(["label", "area_px", "y", "x", "eccentricity"] + [f"mean_ch{i}" for i in range(nch)])]
    for i in range(n):
        lines.append(",".join(f"{props[c][i]:.4g}" if c in props else "" for c in cols))
    csv = "\n".join(lines) + "\n"
    # overlay picture
    p = img[ch]
    lo, hi = np.percentile(p, [1, 99.7])
    g = (np.clip((p - lo) / max(hi - lo, 1e-6), 0, 1) * 255).astype(np.uint8)
    rgb = np.stack([g, g, g], -1)
    edge = segmentation.find_boundaries(lab, mode="outer")
    rgb[edge] = (255, 210, 0)
    step = max(1, int(np.ceil(max(rgb.shape[:2]) / 1400)))
    rgb = np.ascontiguousarray(rgb[::step, ::step])
    areas = np.asarray(props["area"], float) if n else np.zeros(0)
    hist, edges = np.histogram(areas, bins=30) if n else (np.zeros(0), np.zeros(0))
    # keep a copy in the user's folder
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in os.path.splitext(name)[0])[:60]
    out = os.path.join(HOME, "results", f"{safe}_{stamp}")
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "objects.csv"), "w", encoding="utf-8") as f:
        f.write(csv)
    ov = png_from_rgb(rgb)
    with open(os.path.join(out, "outlines.png"), "wb") as f:
        f.write(ov)
    summary = dict(file=name, axes=axes, source=meta.get("source"), pixel_size=meta.get("pixel_size"),
                   channel_names=meta.get("channels"), channels=nch, channel=ch, shape=list(img.shape[1:]), method=used, objects=n,
                   mean_area=float(areas.mean()) if n else 0, median_area=float(np.median(areas)) if n else 0,
                   mean_intensity=[float(np.mean(props[f"intensity_mean-{i}"])) if n else 0 for i in range(nch)],
                   seconds=round(time.time() - t0, 1), saved_to=out,
                   hist=dict(counts=hist.tolist(), edges=[float(x) for x in edges]))
    with open(os.path.join(out, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=1)
    summary["overlay_png"] = base64.b64encode(ov).decode()
    summary["csv"] = csv
    return summary


def check_packages():
    out = {}
    for m in ("numpy", "scipy", "skimage", "tifffile", "PIL", "zarr", "cellpose", "torch"):
        try:
            mod = __import__(m)
            out[m] = getattr(mod, "__version__", "yes")
        except Exception:
            out[m] = None
    return out


# ------------------------------------------------------------- share mode (microscope PCs)
def share_available():
    p = CFG.get("share_path") or ""
    try:
        return bool(p) and os.path.isdir(os.path.join(p, "_catalog"))
    except OSError:
        return False


SHARE_GW = {"url": None}


def start_share_mode():
    """Run the same server code as NX1, inside this app, reading the OME-Zarr share directly.
    Who may see what is then decided by the share's own Windows permissions."""
    import getpass
    sys.path.insert(0, HERE)
    import studio_gateway as gw
    share = CFG["share_path"]
    gw.SHARE, gw.CATALOG = share, os.path.join(share, "_catalog")
    gw.REQ_DIR, gw.RES_DIR = os.path.join(share, "_requests"), os.path.join(share, "_results")
    gw.STATE = os.path.join(HOME, "share-mode")
    user = "".join(c for c in getpass.getuser().lower() if c.isalnum() or c in "._-") or "user"
    gw.save_users({user: dict(salt="", hash="", folders=["*"], admin=False, can_request=True, name=user)})
    if not SHARE_GW["url"]:
        srv = gw.Server(("127.0.0.1", 0), gw.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        SHARE_GW["url"] = f"http://127.0.0.1:{srv.server_address[1]}"
    tok = secrets.token_urlsafe(32)
    gw._sessions[tok] = (user, time.time() + 365 * 86400)
    STATE.update(token=tok, user=user, mode="share")
    return user


# ------------------------------------------------------------- HTTP
class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def send(self, code, body, ctype="application/json", cookie=False, extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        extra = dict(extra or {})
        self.send_header("Cache-Control", extra.pop("Cache-Control", "no-store"))
        for k, v in extra.items():
            self.send_header(k, v)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if cookie:
            self.send_header("Set-Cookie", f"studio_key={KEY}; Path=/; HttpOnly; SameSite=Strict")
        self.end_headers()
        self.wfile.write(body)

    def keyed(self, q):
        # the page gets the key as a SameSite=Strict cookie (pictures, reports) and sends it as a header (fetch);
        # other web sites open in the browser cannot send either
        if secrets.compare_digest(self.headers.get("X-Studio-Key", ""), KEY):
            return True
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "studio_key" and secrets.compare_digest(v, KEY):
                return True
        return False

    def do_GET(self):
        self.handle_any("GET")

    def do_POST(self):
        self.handle_any("POST")

    def handle_any(self, method):
        try:
            u = urllib.parse.urlsplit(self.path)
            q = {k: v[-1] for k, v in urllib.parse.parse_qs(u.query).items()}
            path = u.path
            if self.headers.get("Host", "").split(":")[0] not in ("127.0.0.1", "localhost"):
                return self.send(403, {"error": "local use only"})
            if path in ("/", "/index.html"):
                with open(os.path.join(HERE, "ui", "index.html"), encoding="utf-8") as f:
                    page = f.read().replace("__STUDIO_KEY__", KEY).replace("__APP_NAME__", CFG["app_name"])
                return self.send(200, page, "text/html; charset=utf-8", cookie=True)
            if path.startswith("/ui/") and method == "GET":
                name = os.path.basename(path)
                fp = os.path.join(HERE, "ui", name)
                if os.path.isfile(fp):
                    ctype = {"svg": "image/svg+xml", "png": "image/png", "css": "text/css", "js": "text/javascript"
                             }.get(name.rsplit(".", 1)[-1], "application/octet-stream")
                    with open(fp, "rb") as f:
                        return self.send(200, f.read(), ctype)
                return self.send(404, {"error": "not found"})
            if not self.keyed(q):
                return self.send(403, {"error": "missing app key; reload the page"})
            if path == "/local/status":
                return self.send(200, dict(app=CFG["app_name"], version=VERSION, gateway_url=CFG["gateway_url"],
                                           signed_in=bool(STATE["token"]), user=STATE["user"], home=HOME,
                                           mode=STATE.get("mode", "server"), share_path=CFG.get("share_path", ""),
                                           share_available=share_available(), config_mode=CFG.get("mode", "auto"),
                                           support=CFG.get("support", ""), default_user=CFG.get("default_user", ""), packages=check_packages()))
            if path == "/local/login" and method == "POST":
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n)
                code, ctype, data = gateway("/api/login", "POST", body)
                if code == 200:
                    d = json.loads(data)
                    STATE["token"], STATE["user"], STATE["mode"] = d["token"], d["user"], "server"
                    return self.send(200, {"ok": True, "user": d["user"]})
                return self.send(code, data, ctype)
            if path == "/local/share-login" and method == "POST":
                if not share_available():
                    return self.send(400, {"error": f"The OME-Zarr share is not reachable from this computer ({CFG.get('share_path')})."})
                return self.send(200, {"ok": True, "user": start_share_mode()})
            if path == "/local/logout" and method == "POST":
                if STATE["token"] and STATE.get("mode") != "share":
                    gateway("/api/logout", "POST", b"{}")
                STATE["token"] = STATE["user"] = None
                STATE["mode"] = "server"
                return self.send(200, {"ok": True})
            if path == "/local/settings" and method == "POST":
                n = int(self.headers.get("Content-Length") or 0)
                d = json.loads(self.rfile.read(n) or b"{}")
                url = str(d.get("gateway_url", "")).strip()
                if not url_allowed(url):
                    return self.send(400, {"error": "the lab server address must start with https://"})
                CFG["gateway_url"] = url
                os.makedirs(HOME, exist_ok=True)
                with open(SETTINGS, "w", encoding="utf-8") as f:
                    json.dump({"gateway_url": url}, f)
                STATE["token"] = None
                return self.send(200, {"ok": True})
            if path == "/local/analyze" and method == "POST":
                n = int(self.headers.get("Content-Length") or 0)
                if n <= 0 or n > MAX_UPLOAD:
                    return self.send(400, {"error": "pick an image up to 8 GB"})
                name = os.path.basename(urllib.parse.unquote(self.headers.get("X-Filename", "image.tif")))
                ext = os.path.splitext(name)[1].lower()
                if ext not in (".tif", ".tiff", ".btf", ".png", ".jpg", ".jpeg"):
                    return self.send(400, {"error": "TIFF, PNG or JPG only"})
                import tempfile
                tmpdir = os.path.join(HOME, "tmp")
                os.makedirs(tmpdir, exist_ok=True)
                fd, tmp = tempfile.mkstemp(suffix=ext, dir=tmpdir)
                try:
                    with os.fdopen(fd, "wb") as f:      # stream to disk in 4 MB pieces
                        left = n
                        while left > 0:
                            chunk = self.rfile.read(min(left, 4 << 20))
                            if not chunk:
                                break
                            f.write(chunk)
                            left -= len(chunk)
                    return self.send(200, analyze_local(name, tmp, q))
                finally:
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
            if path == "/local/open-folder" and method == "POST":
                target = HOME
                n = int(self.headers.get("Content-Length") or 0)
                d = json.loads(self.rfile.read(n) or b"{}")
                if d.get("path") and os.path.realpath(d["path"]).startswith(os.path.realpath(HOME)):
                    target = d["path"]
                os.makedirs(target, exist_ok=True)
                if sys.platform.startswith("win"):
                    os.startfile(target)  # noqa
                elif sys.platform == "darwin":
                    os.spawnlp(os.P_NOWAIT, "open", "open", target)
                else:
                    os.spawnlp(os.P_NOWAIT, "xdg-open", "xdg-open", target)
                return self.send(200, {"ok": True})
            if path.startswith("/api/"):
                if not STATE["token"]:
                    return self.send(401, {"error": "please sign in"})
                body = None
                if method == "POST":
                    body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                qs = urllib.parse.urlencode(q)
                xh = {"If-None-Match": self.headers["If-None-Match"]} if self.headers.get("If-None-Match") else None
                code, ctype, data, hdrs = gateway(path + ("?" + qs if qs else ""), method, body, extra_headers=xh,
                                                  want_headers=True)
                if code == 304:
                    self.send_response(304)
                    for k, v in hdrs.items():
                        self.send_header(k, v)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                return self.send(code, data, ctype, extra=hdrs if path == "/api/tile" else None)
            return self.send(404, {"error": "not found"})
        except BrokenPipeError:
            pass
        except Exception as ex:
            traceback.print_exc()
            try:
                self.send(500, {"error": f"{type(ex).__name__}: {ex}"})
            except Exception:
                pass


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def main():
    os.makedirs(HOME, exist_ok=True)
    srv = None
    for port in range(int(CFG.get("port", 8410)), int(CFG.get("port", 8410)) + 20):
        try:
            srv = Server(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if srv is None:
        sys.exit("No free port between 8410 and 8429.")
    url = f"http://127.0.0.1:{port}/"
    if CFG.get("mode") in ("auto", "share") and share_available():
        start_share_mode()   # on a microscope PC: straight to the share, no sign-in
    print(f"\n  {CFG['app_name']} {VERSION} is running: {url}\n"
          f"  Connection: {'the OME-Zarr share ' + CFG['share_path'] if STATE.get('mode') == 'share' else 'lab server ' + (CFG['gateway_url'] or '(not set yet)')}\n"
          f"  Your results on this computer: {HOME}\n\n"
          "  Leave this window open while you use the app. Close it to stop the app.\n", flush=True)
    if "--no-browser" not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
