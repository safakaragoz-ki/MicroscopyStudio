#!/usr/bin/env python3
"""studio_gateway.py - the NX1 side of Microscopy Studio.

One small server on NX1 that the downloadable Microscopy Studio app signs in to.
It gives each person their own username and password, shows them only the folders
they were given, renders images from the OME-Zarr plates, takes analysis requests
(the same _requests queue the Microscope Hub and nx1_request_worker.py use) and
serves the finished reports.

It only READS the share, except two places it writes: _requests/ (new requests) and
its own state folder (users, audit log, TLS key). It never touches Archive and never
writes inside a .zarr.

Needs: Python 3.9+, numpy, zarr (the NX1 analysis env has both).

Admin (run on NX1):
  python studio_gateway.py make-cert                 # once: TLS key + certificate
  python studio_gateway.py adduser anna --folders "Wiman/"      # prints a new password
  python studio_gateway.py adduser safa --folders "*" --admin
  python studio_gateway.py passwd anna               # new password
  python studio_gateway.py folders anna "Wiman/,Lundberg/DRC 250525/"
  python studio_gateway.py disable anna | enable anna | deluser anna
  python studio_gateway.py adduser cbcs --folders "*" --password cbcs   # a shared account
  python studio_gateway.py allow "130.237.0.0/16"   # only these networks may connect ("all" = everyone)
  python studio_gateway.py lab "130.237.0.0/16,130.229.0.0/16"   # these networks count as inside the lab
  python studio_gateway.py shared cbcs on            # shared account: refused from outside the lab networks
  python studio_gateway.py totp anna                 # 2-factor: prints a key for an authenticator app
  python studio_gateway.py proxy 1.2.3.4             # the hosted web app's address (passes on the visitor's address)
  python studio_gateway.py list
  python studio_gateway.py serve                     # port 8400, TLS if make-cert was run
"""
import argparse, ipaddress, base64, datetime, hashlib, hmac, http.server, json, os, re, secrets, socketserver
import ssl, struct, subprocess, sys, threading, time, urllib.parse, zlib
from collections import OrderedDict

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (_HERE, os.path.join(_HERE, "..", "common")):
    if os.path.isfile(os.path.join(_p, "omezarr_io.py")) and _p not in sys.path:
        sys.path.insert(0, _p)
import omezarr_io as oz  # noqa: E402  (the platform's one metadata-aware reader)

VERSION = "2.2.0"
SHARE = os.environ.get("STUDIO_SHARE", "/mnt/omezarr")
CATALOG = os.environ.get("STUDIO_CATALOG", "/data/omezarr/catalog")
STATE = os.environ.get("STUDIO_STATE", "/data/omezarr/studio")
REQ_DIR = os.path.join(SHARE, "_requests")
RES_DIR = os.path.join(SHARE, "_results")
SESSION_HOURS = 12
PBKDF2_ROUNDS = 240_000
ALLOWED_METHODS = ("cellpose", "classic", "qc")
TILE = 512
DEFAULT_COLORS = ["0000FF", "00FF00", "FF0000", "FF00FF", "00FFFF", "FFFF00"]
RESULT_TYPES = {".html": "text/html; charset=utf-8", ".png": "image/png", ".csv": "text/csv; charset=utf-8",
                ".gz": "application/gzip", ".json": "application/json", ".txt": "text/plain; charset=utf-8"}

_lock = threading.Lock()
_idem = {}              # (user, idempotency key) -> (request id, time): a double click or a retry makes one request
_sessions = {}          # token -> (user, expires)
_fails = {}             # ip -> [timestamps of failed logins]


# ---------------------------------------------------------------- users
def users_path():
    return os.path.join(STATE, "users.json")


def load_users():
    try:
        with open(users_path(), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_users(u):
    os.makedirs(STATE, exist_ok=True)
    tmp = users_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(u, f, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, users_path())


def hash_pw(pw, salt=None):
    salt = salt or secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), PBKDF2_ROUNDS).hex()
    return salt, h


def new_password():
    words = secrets.token_urlsafe(12).replace("-", "x").replace("_", "y")
    return f"{words[:4]}-{words[4:8]}-{words[8:12]}"


def norm_folders(s):
    if isinstance(s, list):
        items = s
    else:
        items = [x for x in re.split(r"[,;]", s or "")]
    out = []
    for x in items:
        x = x.strip().replace("\\", "/").strip("/")
        if x == "*":
            return ["*"]
        if x and ".." not in x.split("/"):
            out.append(x + "/")
    return out


def allowed(user_rec, rel):
    fs = user_rec.get("folders", [])
    if "*" in fs:
        return True
    rel = rel.strip("/") + "/"
    return any(rel.startswith(f) for f in fs)


# ---------------------------------------------------------------- who may connect at all
def load_allow():
    try:
        with open(os.path.join(STATE, "allow.json"), encoding="utf-8") as f:
            return [ipaddress.ip_network(n, strict=False) for n in json.load(f)]
    except (FileNotFoundError, ValueError):
        return []


def ip_allowed(ip):
    nets = load_allow()
    if not nets:
        return True
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return a.is_loopback or any(a in n for n in nets)


# ---------------------------------------------------------------- lab networks and 2-factor codes
def load_lab():
    """Networks that count as 'inside the lab' (lab.json). Empty = everything counts as inside (old behaviour)."""
    try:
        with open(os.path.join(STATE, "lab.json"), encoding="utf-8") as f:
            return [ipaddress.ip_network(n, strict=False) for n in json.load(f)]
    except (FileNotFoundError, ValueError):
        return []


def load_proxies():
    try:
        with open(os.path.join(STATE, "proxies.json"), encoding="utf-8") as f:
            return set(json.load(f))
    except (FileNotFoundError, ValueError):
        return set()


def is_inside(ip):
    nets = load_lab()
    if not nets:
        return True
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return a.is_loopback or any(a in n for n in nets)


def totp_code(secret_b32, step):
    key = base64.b32decode(secret_b32.upper() + "=" * (-len(secret_b32) % 8))
    h = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    o = h[-1] & 0x0F
    return "%06d" % ((struct.unpack(">I", h[o:o + 4])[0] & 0x7FFFFFFF) % 1000000)


_totp_used = {}   # user -> last time step accepted (a code works once)


def totp_ok(user, secret_b32, code):
    code = re.sub(r"\s", "", str(code or ""))
    if not re.fullmatch(r"\d{6}", code):
        return False
    now_step = int(time.time() // 30)
    for st in (now_step - 1, now_step, now_step + 1):          # allow 30 s clock drift either way
        if hmac.compare_digest(totp_code(secret_b32, st), code):
            with _lock:
                if _totp_used.get(user, -1) >= st:
                    return False
                _totp_used[user] = st
            return True
    return False


# ---------------------------------------------------------------- helpers
def now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def audit(user, ip, what):
    try:
        os.makedirs(STATE, exist_ok=True)
        with open(os.path.join(STATE, "audit.log"), "a", encoding="utf-8") as f:
            f.write(f"{now()}\t{ip}\t{user or '-'}\t{what}\n")
    except OSError:
        pass


def safe_rel(rel, must_be_zarr=True):
    """Relative path inside the share, or None if not allowed."""
    rel = str(rel or "").replace("\\", "/").strip("/")
    parts = rel.split("/")
    if not rel or any(p in ("", ".", "..") for p in parts) or parts[0].startswith(("_", ".")):
        return None
    if must_be_zarr and not rel.lower().endswith(".zarr"):
        return None
    full = os.path.realpath(os.path.join(SHARE, rel))
    if not full.startswith(os.path.realpath(SHARE) + os.sep) or not os.path.isdir(full):
        return None
    return rel


def read_attrs(path):
    p2 = os.path.join(path, ".zattrs")
    if os.path.isfile(p2):
        with open(p2, encoding="utf-8") as f:
            return json.load(f)
    p3 = os.path.join(path, "zarr.json")
    if os.path.isfile(p3):
        with open(p3, encoding="utf-8") as f:
            a = json.load(f).get("attributes", {})
        return a.get("ome", a)
    return {}


def jpeg_or_png(rgb):
    """Display tiles: JPEG (small, fast) when Pillow is there, else PNG. Returns (bytes, content type)."""
    try:
        from PIL import Image as _PIL
        import io as _io
        b = _io.BytesIO()
        _PIL.fromarray(rgb).save(b, "JPEG", quality=90)
        return b.getvalue(), "image/jpeg"
    except ImportError:
        return png_bytes(rgb), "image/png"


def png_bytes(rgb):
    h, w, _ = rgb.shape
    raw = b"".join(b"\x00" + rgb[y].tobytes() for y in range(h))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 5)) + chunk(b"IEND", b""))


_plate_cache = {}


def plate_info(rel):
    full = os.path.join(SHARE, rel)
    za = os.path.join(full, ".zattrs") if os.path.isfile(os.path.join(full, ".zattrs")) else os.path.join(full, "zarr.json")
    key = (rel, os.path.getmtime(za) if os.path.exists(za) else 0)
    if key in _plate_cache:
        return _plate_cache[key]
    pl = oz.open_plate(full)
    img, w0, f0 = pl.first_image()
    info = dict(rel=rel, name=pl.name, rows=pl.rows, columns=pl.columns, wells=pl.wells,
                fields=pl.fields(w0) if w0 else [], channels=[], colors=[], windows=[], levels=[], axes=[], shapes=[])
    if img:
        info.update(axes=img.axes, levels=img.levels, shapes=[list(x) for x in img.shapes], dtype=img.dtype,
                    channels=[c["label"] for c in img.channels], colors=[c["color"] for c in img.channels],
                    windows=[c["window"] for c in img.channels], pixel_size=img.pixel_size(0), ngff=img.ngff_version,
                    size=img.describe()["size"])
    if len(_plate_cache) > 200:
        _plate_cache.clear()
    _plate_cache[key] = info
    return info


def field_path(rel, well, field):
    info = plate_info(rel)
    if well not in info["wells"]:
        raise ValueError("no such well")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", str(field)) or str(field) in (".", ".."):
        raise ValueError("bad field")
    return os.path.join(SHARE, rel, well, str(field))


_win_cache = {}


def auto_windows(img, z=None):
    """Per-channel display window (0.5 / 99.8 percentile) from a small level: the same for every tile."""
    import numpy as np
    key = (img.path, str(z))
    if key in _win_cache:
        return _win_cache[key]
    lv = img.level_for(384)
    wins = []
    for c in range(img.size("c")):
        plane = img.read(lv, c=c, z=z).astype(np.float32)
        lo, hi = np.percentile(plane, [0.5, 99.8])
        wins.append([float(lo), float(max(hi, lo + 1))])
    if len(_win_cache) > 2000:
        _win_cache.clear()
    _win_cache[key] = wins
    return wins


def field_info(rel, well, field, z=None):
    img = oz.open_image(field_path(rel, well, field))
    d = img.describe()
    d["auto_windows"] = auto_windows(img, z)
    d["tile"] = TILE
    return d


def colorize(planes, chans, colors, wins, gamma=1.0):
    import numpy as np
    h, w = planes[0].shape
    rgb = np.zeros((h, w, 3), np.float32)
    for plane, c in zip(planes, chans):
        lo, hi = wins[c]
        norm = np.clip((plane.astype(np.float32) - lo) / max(hi - lo, 1e-6), 0, 1)
        if gamma != 1.0:
            norm = norm ** (1.0 / max(gamma, 0.05))
        col = colors[c]
        rgb += norm[..., None] * (np.array([int(col[k:k + 2], 16) for k in (0, 2, 4)], np.float32) / 255)
    return (np.clip(rgb, 0, 1) * 255).astype(np.uint8)


def parse_wins(s, n, auto):
    """'lo:hi,lo:hi,...' (empty entries = auto) -> list of [lo, hi] per channel."""
    wins = [list(w) for w in auto]
    for i, part in enumerate((s or "").split(",")[:n]):
        m = re.fullmatch(r"\s*(-?[\d.]+):(-?[\d.]+)\s*", part)
        if m:
            wins[i] = [float(m.group(1)), float(m.group(2))]
    return wins


def render(rel, well, field, channels, max_side, z=None, gamma=1.0, lo_p=1.0, hi_p=99.7, wins=None):
    """A whole field at about max_side pixels (overview / 'full resolution' button)."""
    import numpy as np
    img = oz.open_image(field_path(rel, well, field))
    lv = img.level_for(max_side)
    chans = [c for c in channels if 0 <= c < img.size("c")] or list(range(min(3, img.size("c"))))
    planes = [img.read(lv, c=c, z=z) for c in chans]
    h, w = planes[0].shape
    step = max(1, int(np.ceil(max(h, w) / max_side)))
    planes = [p[::step, ::step] for p in planes]
    if wins is None:
        auto = []
        for c in range(img.size("c")):
            if c in chans:
                p = planes[chans.index(c)].astype(np.float32)
                lo, hi = np.percentile(p, [lo_p, hi_p])
                auto.append([float(lo), float(max(hi, lo + 1))])
            else:
                auto.append([0.0, 1.0])
        wins = auto
    return png_bytes(colorize(planes, chans, [c["color"] for c in img.channels], wins, gamma))


_tiles = OrderedDict()
_tiles_lock = threading.Lock()
_idem = {}              # (user, idempotency key) -> (request id, time): a double click or a retry makes one request


def tile(rel, well, field, level, ty, tx, channels, wins_s, gamma, z):
    """One TILE x TILE piece of one resolution level: only the chunks under it are read."""
    img = oz.open_image(field_path(rel, well, field))
    level = max(0, min(int(level), len(img.levels) - 1))
    h, w = img.yx(level)
    y0, x0 = int(ty) * TILE, int(tx) * TILE
    if y0 >= h or x0 >= w or y0 < 0 or x0 < 0:
        raise ValueError("tile outside the image")
    chans = [c for c in channels if 0 <= c < img.size("c")] or list(range(min(3, img.size("c"))))
    wins = parse_wins(wins_s, img.size("c"), auto_windows(img, z))
    key = (img.path, level, ty, tx, tuple(chans), str(wins), gamma, str(z))
    with _tiles_lock:
        if key in _tiles:
            _tiles.move_to_end(key)
            return _tiles[key]
    planes = [img.read(level, c=c, z=z, y=(y0, min(y0 + TILE, h)), x=(x0, min(x0 + TILE, w))) for c in chans]
    png = jpeg_or_png(colorize(planes, chans, [c["color"] for c in img.channels], wins, gamma))
    with _tiles_lock:
        _tiles[key] = png
        while len(_tiles) > 600:
            _tiles.popitem(last=False)
    return png


def system_status():
    """What the NX1 worker last reported (GPUs, queue), plus the queue as seen on the share."""
    st = {}
    try:
        with open(os.path.join(SHARE, "_hub", "worker_status.json"), encoding="utf-8") as f:
            st = json.load(f)
        st["age_s"] = round(time.time() - os.path.getmtime(os.path.join(SHARE, "_hub", "worker_status.json")))
    except (OSError, ValueError):
        st = {"worker": "unknown"}
    counts = {}
    if os.path.isdir(REQ_DIR):
        for n in os.listdir(REQ_DIR):
            if n.endswith(".json"):
                try:
                    with open(os.path.join(REQ_DIR, n), encoding="utf-8-sig") as f:
                        stt = json.load(f).get("status", "?")
                except Exception:
                    continue
                counts[stt] = counts.get(stt, 0) + 1
    st["queue"] = counts
    st["gateway"] = VERSION
    return st


_qc_cache = {}


def qc_summary(rel, full=False):
    """The plate's QC (written by qc_plate.py to _results/<plate without .zarr>/qc/qc.json), or None."""
    p = os.path.join(RES_DIR, rel[:-5], "qc", "qc.json")
    try:
        m = os.path.getmtime(p)
    except OSError:
        return None
    hit = _qc_cache.get(p)
    if not hit or hit[0] != m:
        with open(p, encoding="utf-8") as f:
            hit = (m, json.load(f))
        _qc_cache[p] = hit
    d = hit[1]
    if full:
        return d
    return {k: d.get(k) for k in ("verdict", "n_flags", "n_fields_flagged", "checked", "flagged_wells")}


def catalog_items():
    try:
        with open(os.path.join(CATALOG, "catalog.json"), encoding="utf-8") as f:
            return json.load(f).get("items", [])
    except FileNotFoundError:
        return []


# ---------------------------------------------------------------- HTTP
class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "MicroscopyStudioGateway/" + VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # quiet; the audit log has what matters
        pass

    # --- plumbing
    def ip(self):
        """The visitor's address. Behind a trusted front end (the hosted web app, see 'proxy'), that front end
        passes the real address in X-Forwarded-For; from anyone else the header is ignored."""
        peer = self.client_address[0]
        self.via_proxy = peer in load_proxies()
        if self.via_proxy:
            xff = self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            try:
                return str(ipaddress.ip_address(xff))
            except ValueError:
                pass
        return peer

    def send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        extra = dict(extra or {})
        self.send_header("Cache-Control", extra.pop("Cache-Control", "no-store"))
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def err(self, code, msg):
        self.send(code, {"error": msg})

    def body_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 65536:
            raise ValueError("request too large")
        return json.loads(self.rfile.read(n) or b"{}")

    def current_user(self):
        auth = self.headers.get("Authorization", "")
        tok = auth[7:] if auth.startswith("Bearer ") else ""
        with _lock:
            s = _sessions.get(tok)
            if not s or s[1] < time.time():
                _sessions.pop(tok, None)
                return None, None
        users = load_users()
        rec = users.get(s[0])
        if not rec or rec.get("disabled"):
            return None, None
        return s[0], rec

    # --- routes
    def do_GET(self):
        try:
            self.route("GET")
        except BrokenPipeError:
            pass
        except (ValueError, KeyError) as ex:
            self.err(400, str(ex))
        except Exception as ex:
            self.err(500, f"{type(ex).__name__}: {ex}")

    def do_POST(self):
        try:
            self.route("POST")
        except BrokenPipeError:
            pass
        except (ValueError, KeyError) as ex:
            self.err(400, str(ex))
        except Exception as ex:
            self.err(500, f"{type(ex).__name__}: {ex}")

    def route(self, method):
        u = urllib.parse.urlsplit(self.path)
        path, q = u.path, {k: v[-1] for k, v in urllib.parse.parse_qs(u.query).items()}
        if not ip_allowed(self.ip()):
            audit("-", self.ip(), "refused: address not on the allow list")
            return self.err(403, "this network is not allowed to use the lab server")
        if path == "/api/health":
            return self.send(200, {"ok": True, "version": VERSION, "time": now()})
        if path == "/api/login" and method == "POST":
            return self.login()
        user, rec = self.current_user()
        if not user:
            return self.err(401, "please sign in")
        if path == "/api/logout" and method == "POST":
            tok = self.headers.get("Authorization", "")[7:]
            with _lock:
                _sessions.pop(tok, None)
            audit(user, self.ip(), "logout")
            return self.send(200, {"ok": True})
        if path == "/api/me":
            return self.send(200, {"user": user, "name": rec.get("name", user), "folders": rec.get("folders", []),
                                   "admin": bool(rec.get("admin")), "can_request": rec.get("can_request", True),
                                   "version": VERSION})
        if path == "/api/plates":
            items = [e for e in catalog_items() if allowed(rec, e.get("rel", ""))]
            for e in items:
                e.pop("win_path", None)
                if e.get("kind") == "plate" and safe_rel(e.get("rel")):
                    e["qc"] = qc_summary(e["rel"])
            return self.send(200, {"items": items})
        if path == "/api/thumb":
            rel = safe_rel(q.get("rel"))
            if not rel or not allowed(rec, rel):
                return self.err(403, "not your folder")
            e = next((e for e in catalog_items() if e.get("rel") == rel), None)
            if not e or not e.get("thumb"):
                return self.err(404, "no thumbnail")
            tp = os.path.realpath(os.path.join(CATALOG, e["thumb"]))
            if not tp.startswith(os.path.realpath(CATALOG) + os.sep):
                return self.err(403, "bad path")
            with open(tp, "rb") as f:
                return self.send(200, f.read(), "image/png", {"Cache-Control": "max-age=3600"})
        if path == "/api/plate":
            rel = safe_rel(q.get("rel"))
            if not rel or not allowed(rec, rel):
                return self.err(403, "not your folder")
            audit(user, self.ip(), f"open {rel}")
            return self.send(200, plate_info(rel))
        if path == "/api/qc":
            rel = safe_rel(q.get("rel"))
            if not rel or not allowed(rec, rel):
                return self.err(403, "not your folder")
            d = qc_summary(rel, full=True)
            if not d:
                return self.err(404, "no QC for this plate yet (it runs every night)")
            d = dict(d, report="_results/" + rel[:-5] + "/qc/qc.html")
            d.pop("wells", None)
            return self.send(200, d)
        if path in ("/api/image", "/api/tile", "/api/field"):
            rel = safe_rel(q.get("rel"))
            if not rel or not allowed(rec, rel):
                return self.err(403, "not your folder")
            z = q.get("z") or None
            if path == "/api/field":
                return self.send(200, field_info(rel, q.get("well", ""), q.get("field", "0"), z))
            chans = [int(c) for c in re.findall(r"\d+", q.get("channels", ""))]
            gamma = float(q.get("gamma", 1))
            if path == "/api/tile":
                etag = '"%s"' % hashlib.sha1((self.path + str(os.path.getmtime(os.path.join(SHARE, rel)))).encode()).hexdigest()[:20]
                if self.headers.get("If-None-Match") == etag:
                    self.send_response(304); self.send_header("ETag", etag); self.send_header("Content-Length", "0"); self.end_headers()
                    return
                data, ctype = tile(rel, q.get("well", ""), q.get("field", "0"), q.get("level", 0), q.get("ty", 0),
                                   q.get("tx", 0), chans, q.get("win", ""), gamma, z)
                return self.send(200, data, ctype, {"Cache-Control": "private, max-age=86400", "ETag": etag})
            size = max(64, min(int(q.get("size", 1024)), 8192))
            wins = None
            if q.get("win"):
                img = oz.open_image(field_path(rel, q.get("well", ""), q.get("field", "0")))
                wins = parse_wins(q["win"], img.size("c"), auto_windows(img, z))
            png = render(rel, q.get("well", ""), q.get("field", "0"), chans, size, z,
                         gamma, float(q.get("lo", 1)), float(q.get("hi", 99.7)), wins)
            return self.send(200, png, "image/png")
        if path == "/api/system":
            return self.send(200, system_status())
        if path == "/api/requests" and method == "GET":
            return self.send(200, {"items": self.my_requests(user, rec)})
        if path == "/api/requests" and method == "POST":
            return self.new_request(user, rec)
        if path.startswith("/api/results/"):
            return self.result_file(user, rec, urllib.parse.unquote(path[len("/api/results/"):]))
        if path == "/api/admin/users" and rec.get("admin"):
            us = load_users()
            return self.send(200, {"items": [dict(user=k, folders=v.get("folders"), admin=v.get("admin", False),
                                                   disabled=v.get("disabled", False), created=v.get("created"),
                                                   last_login=v.get("last_login")) for k, v in sorted(us.items())]})
        return self.err(404, "unknown address")

    def login(self):
        ip = self.ip()
        t = time.time()
        with _lock:
            recent = [x for x in _fails.get(ip, []) if t - x < 600]
            _fails[ip] = recent
            if len(recent) >= 10:
                return self.err(429, "too many wrong passwords; wait 10 minutes")
        d = self.body_json()
        name = str(d.get("user", "")).strip().lower()
        pw = str(d.get("password", ""))
        users = load_users()
        rec = users.get(name)
        ok = False
        if rec and not rec.get("disabled"):
            _, h = hash_pw(pw, rec["salt"])
            ok = hmac.compare_digest(h, rec["hash"])
        else:
            hash_pw(pw)  # same time cost for unknown users
        if not ok:
            with _lock:
                _fails.setdefault(ip, []).append(t)
            audit(name, ip, "login FAILED")
            return self.err(401, "wrong username or password")
        # a sign-in through the hosted web app is always from outside, whatever lab.json says
        inside = is_inside(ip) and not getattr(self, "via_proxy", False)
        if not inside and rec.get("shared"):
            audit(name, ip, "login REFUSED: shared account from outside the lab")
            return self.err(403, "this shared account only works inside the lab network; please use your personal account")
        if rec.get("totp") and (not inside or rec.get("totp_always")):
            if not d.get("code"):
                return self.send(401, {"error": "enter the 6-digit code from your authenticator app", "need_code": True})
            if not totp_ok(name, rec["totp"], d.get("code")):
                with _lock:
                    _fails.setdefault(ip, []).append(t)
                audit(name, ip, "login FAILED (code)")
                return self.send(401, {"error": "wrong or already used code; wait for the next one", "need_code": True})
        elif not inside:
            audit(name, ip, "login REFUSED: no 2-factor set up")
            return self.err(403, "from outside the lab a 2-factor code is needed; ask the imaging facility to set it up")
        tok = secrets.token_urlsafe(32)
        with _lock:
            _sessions[tok] = (name, t + SESSION_HOURS * 3600)
        rec["last_login"] = now()
        users[name] = rec
        save_users(users)
        audit(name, ip, "login" + ("" if inside else " from outside the lab"))
        return self.send(200, {"token": tok, "user": name, "hours": SESSION_HOURS})

    def my_requests(self, user, rec):
        out = []
        if not os.path.isdir(REQ_DIR):
            return out
        for n in sorted(os.listdir(REQ_DIR), reverse=True):
            if not n.endswith(".json"):
                continue
            try:
                with open(os.path.join(REQ_DIR, n), encoding="utf-8-sig") as f:
                    r = json.load(f)
            except Exception:
                continue
            if r.get("requested_by", "").lower() == user or (rec.get("admin") and allowed(rec, r.get("plate_rel", ""))):
                out.append({k: r.get(k) for k in ("id", "plate_rel", "method", "wells", "fields", "requested_by",
                                                   "created", "status", "objects", "minutes", "error", "result_rel",
                                                   "progress", "gpu", "analysis_qc", "started", "params")})
            if len(out) >= 200:
                break
        return out

    def new_request(self, user, rec):
        if not rec.get("can_request", True):
            return self.err(403, "your account can look but not start analyses")
        d = self.body_json()
        rel = safe_rel(d.get("rel"))
        if not rel or not allowed(rec, rel):
            return self.err(403, "not your folder")
        method = d.get("method", "cellpose")
        wells = str(d.get("wells", "all")).replace(" ", "").upper() or "ALL"
        wells = "all" if wells == "ALL" else wells
        fields = str(d.get("fields", "all")).replace(" ", "") or "all"
        if method not in ALLOWED_METHODS:
            return self.err(400, "method must be one of " + ", ".join(ALLOWED_METHODS))
        if not re.fullmatch(r"all|([A-Z]{1,2}\d{1,2})(,[A-Z]{1,2}\d{1,2})*", wells):
            return self.err(400, "wells must be 'all' or like B3,B4")
        if not re.fullmatch(r"all|\d+(,\d+)*", fields):
            return self.err(400, "fields must be 'all' or like 0,1")
        os.makedirs(REQ_DIR, exist_ok=True)
        ikey = str(d.get("idempotency_key", ""))[:64]
        if ikey:
            with _lock:
                for k in [k for k, v in _idem.items() if time.time() - v[1] > 900]:
                    _idem.pop(k, None)
                if (user, ikey) in _idem:
                    return self.send(200, {"ok": True, "id": _idem[(user, ikey)][0], "duplicate": True})
        # time-ordered, collision-proof id: millisecond time + 64 random bits (sorts like UUIDv7)
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        rid = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{stamp}_{user}_{method}_{os.path.basename(rel)[:-5]}")[:64] + "_" + secrets.token_hex(8)
        params = {}
        pin = d.get("params") or {}
        if pin.get("diameter") not in (None, ""):
            params["diameter"] = max(3.0, min(float(pin["diameter"]), 500.0))
        if pin.get("nuclear_channel") not in (None, ""):
            nc = str(pin["nuclear_channel"])
            if not re.fullmatch(r"[A-Za-z0-9 _.+-]{1,40}", nc):
                return self.err(400, "bad channel name")
            params["nuclear_channel"] = nc
        if pin.get("min_size") not in (None, ""):
            params["min_size"] = max(1, min(int(pin["min_size"]), 100000))
        req = dict(id=rid, plate_rel=rel, method=method, wells=wells, fields=fields, requested_by=user, params=params,
                   pc="Microscopy Studio", created=datetime.datetime.now().strftime("%Y-%m-%d %H:%M"), status="queued")
        p = os.path.join(REQ_DIR, rid + ".json")
        fd = os.open(p + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o664)   # never overwrite anything
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(req, f, indent=1)
        if os.path.exists(p):
            os.remove(p + ".tmp")
            return self.err(409, "request id collision, please retry")
        os.replace(p + ".tmp", p)
        if ikey:
            with _lock:
                _idem[(user, ikey)] = (rid, time.time())
        audit(user, self.ip(), f"request {rel} {method} wells={wells} fields={fields}")
        return self.send(200, {"ok": True, "id": rid})

    def result_file(self, user, rec, sub):
        parts = sub.replace("\\", "/").strip("/").split("/")
        if any(p in ("", ".", "..") for p in parts):
            return self.err(403, "bad path")
        stem = "/".join(parts)
        # results live at _results/<plate path without .zarr>/...: allowed if the folder, or the plate itself, is
        if not (allowed(rec, stem) or any(allowed(rec, "/".join(parts[:i]) + ".zarr") for i in range(1, len(parts)))):
            return self.err(403, "not your folder")
        full = os.path.realpath(os.path.join(RES_DIR, *parts))
        if not full.startswith(os.path.realpath(RES_DIR) + os.sep) or not os.path.isfile(full):
            return self.err(404, "not found")
        ext = os.path.splitext(full)[1].lower()
        if ext not in RESULT_TYPES:
            return self.err(403, "file type not served")
        with open(full, "rb") as f:
            data = f.read()
        if ext == ".html":
            audit(user, self.ip(), f"report {stem}")
        return self.send(200, data, RESULT_TYPES[ext])


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


# ---------------------------------------------------------------- CLI
def cmd_make_cert(a):
    os.makedirs(STATE, exist_ok=True)
    key, crt = os.path.join(STATE, "tls.key"), os.path.join(STATE, "tls.crt")
    if os.path.exists(crt) and not a.force:
        print(f"{crt} already exists (use --force to replace; every app must then get the new one)")
        return
    cn = a.name or os.uname().nodename
    subprocess.check_call(["openssl", "req", "-x509", "-newkey", "rsa:3072", "-nodes", "-days", "3650",
                           "-subj", f"/CN={cn}", "-addext", f"subjectAltName=DNS:{cn},DNS:localhost,IP:127.0.0.1",
                           "-keyout", key, "-out", crt], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    os.chmod(key, 0o600)
    fp = subprocess.check_output(["openssl", "x509", "-in", crt, "-noout", "-fingerprint", "-sha256"]).decode().strip()
    print(f"made {crt}\n{fp}\nThe app builder copies this certificate into the app so it only talks to this server.")


def chosen_password(a):
    pw = getattr(a, "password", None)
    if pw and len(pw) < 10:
        print("NOTE: a short password is easy to guess. Keep this account to the allow list "
              "(python studio_gateway.py allow ...) and to the folders it really needs.")
    return pw


def cmd_allow(a):
    os.makedirs(STATE, exist_ok=True)
    p = os.path.join(STATE, "allow.json")
    if a.networks is None:
        nets = [str(n) for n in load_allow()]
        print("allowed networks: " + (", ".join(nets) if nets else "ALL (no allow list)"))
        return
    nets = [] if a.networks.strip().lower() in ("all", "") else [
        str(ipaddress.ip_network(n.strip(), strict=False)) for n in a.networks.split(",") if n.strip()]
    with open(p, "w", encoding="utf-8") as f:
        json.dump(nets, f)
    print("allowed networks: " + (", ".join(nets) if nets else "ALL (no allow list)") + "  (takes effect at once)")


def cmd_adduser(a):
    users = load_users()
    name = a.user.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,31}", name):
        sys.exit("username: 2-32 letters, digits, . _ -")
    if name in users and not a.force:
        sys.exit(f"{name} exists (use passwd, or --force to recreate)")
    folders = norm_folders(a.folders)
    if not folders:
        sys.exit('give --folders, e.g. --folders "Wiman/" (or "*" for everything)')
    pw = chosen_password(a) or new_password()
    salt, h = hash_pw(pw)
    users[name] = dict(salt=salt, hash=h, folders=folders, admin=a.admin, can_request=not a.view_only,
                       name=a.fullname or name, created=now(), disabled=False)
    save_users(users)
    print(f"user:     {name}\npassword: {pw}\nfolders:  {', '.join(folders)}"
          f"{'  (admin)' if a.admin else ''}{'  (view only)' if a.view_only else ''}\n"
          "Give the password to the person directly (not by email together with the app).")


def cmd_passwd(a):
    users = load_users()
    if a.user not in users:
        sys.exit("no such user")
    pw = chosen_password(a) or new_password()
    users[a.user]["salt"], users[a.user]["hash"] = hash_pw(pw)
    save_users(users)
    print(f"user:     {a.user}\npassword: {pw}")


def cmd_folders(a):
    users = load_users()
    if a.user not in users:
        sys.exit("no such user")
    users[a.user]["folders"] = norm_folders(a.folders)
    save_users(users)
    print(f"{a.user}: {', '.join(users[a.user]['folders'])}")


def cmd_flag(a, key, val):
    users = load_users()
    if a.user not in users:
        sys.exit("no such user")
    if key is None:
        del users[a.user]
    else:
        users[a.user][key] = val
    save_users(users)
    print("ok")


def cmd_list(a):
    users = load_users()
    if not users:
        print("no users yet: python studio_gateway.py adduser NAME --folders \"Group/\"")
    for k, v in sorted(users.items()):
        flags = [x for x, on in (("admin", v.get("admin")), ("view-only", not v.get("can_request", True)),
                                 ("DISABLED", v.get("disabled")), ("2-factor", v.get("totp")),
                                 ("shared", v.get("shared"))) if on]
        print(f"{k:16} {', '.join(v.get('folders', [])):40} {' '.join(flags):20} last login {v.get('last_login', '-')}")


def cmd_serve(a):
    srv = Server((a.host, a.port), Handler)
    crt, key = os.path.join(STATE, "tls.crt"), os.path.join(STATE, "tls.key")
    scheme = "http"
    if os.path.exists(crt) and not a.no_tls:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(crt, key)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        scheme = "https"
    print(f"[{now()}] Microscopy Studio gateway {VERSION} on {scheme}://{a.host}:{a.port}  share={SHARE}  "
          f"users={len(load_users())}", flush=True)
    srv.serve_forever()


def cmd_lab(a):
    os.makedirs(STATE, exist_ok=True)
    p = os.path.join(STATE, "lab.json")
    if a.networks is None:
        nets = [str(n) for n in load_lab()]
        print("lab networks: " + (", ".join(nets) if nets else "NOT SET (every address counts as inside the lab)"))
        return
    nets = [] if a.networks.strip().lower() in ("none", "") else [
        str(ipaddress.ip_network(n.strip(), strict=False)) for n in a.networks.split(",") if n.strip()]
    with open(p, "w", encoding="utf-8") as f:
        json.dump(nets, f)
    print("lab networks: " + (", ".join(nets) if nets else "NOT SET") + "  (takes effect at once)")
    print("From any other address: shared accounts are refused, personal accounts need a 2-factor code.")


def cmd_totp(a):
    users = load_users()
    if a.user not in users:
        sys.exit(f"no user {a.user}")
    rec = users[a.user]
    if a.off:
        rec.pop("totp", None); rec.pop("totp_always", None)
        save_users(users); print(f"2-factor removed for {a.user}"); return
    secret = base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")
    rec["totp"] = secret
    rec["totp_always"] = bool(a.always)
    save_users(users)
    label = urllib.parse.quote(f"Microscopy Studio:{a.user}")
    uri = f"otpauth://totp/{label}?secret={secret}&issuer=Microscopy%20Studio&digits=6&period=30"
    print(f"2-factor set up for {a.user}" + (" (asked at every sign-in)" if a.always else " (asked when signing in from outside the lab)"))
    print("In Microsoft or Google Authenticator: Add account > enter a setup key")
    print(f"  account: Microscopy Studio ({a.user})")
    print(f"  key:     {' '.join(secret[i:i + 4] for i in range(0, len(secret), 4))}")
    print("  type:    time based")
    print(f"Or as a QR code: {uri}")
    print("Give the key to the person privately; anyone with it can make codes.")


def cmd_proxy(a):
    os.makedirs(STATE, exist_ok=True)
    p = os.path.join(STATE, "proxies.json")
    if a.addresses is None:
        print("trusted front ends: " + (", ".join(sorted(load_proxies())) or "none")); return
    ips = [] if a.addresses.strip().lower() in ("none", "") else [str(ipaddress.ip_address(x.strip())) for x in a.addresses.split(",") if x.strip()]
    with open(p, "w", encoding="utf-8") as f:
        json.dump(ips, f)
    print("trusted front ends: " + (", ".join(ips) or "none") + "  (their X-Forwarded-For is used for lockouts and the lab check)")


def cmd_shared(a):
    users = load_users()
    if a.user not in users:
        sys.exit(f"no user {a.user}")
    users[a.user]["shared"] = a.state == "on"
    save_users(users)
    print(f"{a.user}: shared account = {a.state} " + ("(refused from outside the lab networks)" if a.state == "on" else ""))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve"); s.add_argument("--host", default="0.0.0.0"); s.add_argument("--port", type=int, default=8400)
    s.add_argument("--no-tls", action="store_true")
    s = sub.add_parser("make-cert"); s.add_argument("--name"); s.add_argument("--force", action="store_true")
    s = sub.add_parser("adduser"); s.add_argument("user"); s.add_argument("--folders", required=True)
    s.add_argument("--admin", action="store_true"); s.add_argument("--view-only", action="store_true")
    s.add_argument("--fullname"); s.add_argument("--force", action="store_true")
    s.add_argument("--password", help="set this password instead of a generated one")
    s = sub.add_parser("passwd"); s.add_argument("user"); s.add_argument("--password")
    s = sub.add_parser("allow"); s.add_argument("networks", nargs="?",
                                                 help='e.g. "130.237.0.0/16,10.0.0.0/8", or "all"; nothing = show')
    s = sub.add_parser("folders"); s.add_argument("user"); s.add_argument("folders")
    s = sub.add_parser("lab"); s.add_argument("networks", nargs="?", help='networks that count as inside, e.g. "130.237.0.0/16,130.229.0.0/16"; "none" = clear')
    s = sub.add_parser("totp"); s.add_argument("user"); s.add_argument("--off", action="store_true"); s.add_argument("--always", action="store_true", help="ask for the code at every sign-in, also inside")
    s = sub.add_parser("shared"); s.add_argument("user"); s.add_argument("state", choices=["on", "off"])
    s = sub.add_parser("proxy"); s.add_argument("addresses", nargs="?", help='address(es) of the hosted web app, e.g. the Serve outgoing IP; "none" = clear')
    for n in ("disable", "enable", "deluser"):
        s = sub.add_parser(n); s.add_argument("user")
    sub.add_parser("list")
    a = ap.parse_args()
    if hasattr(a, "user"):
        a.user = a.user.strip().lower()
    {"serve": cmd_serve, "allow": cmd_allow, "make-cert": cmd_make_cert, "adduser": cmd_adduser, "passwd": cmd_passwd,
     "folders": cmd_folders, "list": cmd_list, "lab": cmd_lab, "totp": cmd_totp, "shared": cmd_shared, "proxy": cmd_proxy,
     "disable": lambda a: cmd_flag(a, "disabled", True), "enable": lambda a: cmd_flag(a, "disabled", False),
     "deluser": lambda a: cmd_flag(a, None, None)}[a.cmd](a)


if __name__ == "__main__":
    main()
