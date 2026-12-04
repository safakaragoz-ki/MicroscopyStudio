#!/usr/bin/env python3
"""serve_web.py - Microscopy Studio as a hosted web app (for SciLifeLab Serve or any container host).

The same interface as the downloadable app, for many people at once. It holds NO data and NO user accounts:
every sign-in is checked by the gateway on NX1 (username + password, plus a 2-factor code from outside the
lab), and every image, QC report and result is fetched from NX1 for the signed-in person only.

  Browser --https--> this app (Serve) --https, pinned certificate--> studio_gateway.py on NX1

Settings (environment variables):
  STUDIO_GATEWAY_URL   https://130.237.251.219:8400   the NX1 gateway (https only)
  STUDIO_GATEWAY_CERT  path to NX1's certificate (default: gateway.crt beside this file); pinned
  STUDIO_APP_NAME      Microscopy Studio
  STUDIO_SUPPORT       text shown under Help
  PORT                 8410
  STUDIO_SESSION_HOURS 8      a session ends after this long, or after 2 hours without use

Run locally to try:  STUDIO_GATEWAY_URL=https://130.237.251.219:8400 python serve_web.py
"""
import http.server, json, os, secrets, socket, socketserver, ssl, sys, threading, time, traceback
import urllib.error, urllib.parse, urllib.request

VERSION = "2.2.0"
HERE = os.path.dirname(os.path.abspath(__file__))
UI = next(p for p in (os.path.join(HERE, "ui", "index.html"), os.path.join(HERE, "..", "app", "ui", "index.html"))
          if os.path.isfile(p))
GW_URL = os.environ.get("STUDIO_GATEWAY_URL", "").rstrip("/")
CERT = os.environ.get("STUDIO_GATEWAY_CERT", os.path.join(HERE, "gateway.crt"))
APP_NAME = os.environ.get("STUDIO_APP_NAME", "Microscopy Studio")
SUPPORT = os.environ.get("STUDIO_SUPPORT", "Questions: the imaging facility.")
PORT = int(os.environ.get("PORT", "8410"))
SESSION_S = float(os.environ.get("STUDIO_SESSION_HOURS", "8")) * 3600
IDLE_S = 2 * 3600
SECURE = "" if os.environ.get("STUDIO_COOKIE_SECURE", "1") == "0" else " Secure;"   # 0 only for local http tests
MAX_BODY = 1 << 20          # requests to the gateway are small JSON; no uploads in the web version

_u = urllib.parse.urlsplit(GW_URL)
if not (_u.scheme == "https" or (_u.scheme == "http" and _u.hostname in ("127.0.0.1", "localhost"))):
    sys.exit("STUDIO_GATEWAY_URL must be an https:// address")


def make_ssl():
    if not os.path.isfile(CERT):
        return ssl.create_default_context()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = False          # NX1 is trusted by its exact certificate (pinned), not by a name
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_verify_locations(CERT)
    return ctx


SSL = make_ssl()
_sessions = {}      # sid -> dict(csrf, token, user, created, seen)
_lock = threading.Lock()


def new_session():
    sid = secrets.token_urlsafe(32)
    s = dict(csrf=secrets.token_urlsafe(24), token=None, user=None, created=time.time(), seen=time.time())
    with _lock:
        t = time.time()
        for k in [k for k, v in _sessions.items() if t - v["seen"] > IDLE_S or t - v["created"] > SESSION_S]:
            _sessions.pop(k, None)
        if len(_sessions) > 5000:            # protect memory: drop the oldest
            for k in sorted(_sessions, key=lambda k: _sessions[k]["seen"])[:1000]:
                _sessions.pop(k, None)
        _sessions[sid] = s
    return sid, s


def get_session(sid):
    with _lock:
        s = _sessions.get(sid or "")
        if not s:
            return None
        t = time.time()
        if t - s["seen"] > IDLE_S or t - s["created"] > SESSION_S:
            _sessions.pop(sid, None)
            return None
        s["seen"] = t
        return s


def gateway(sess, path, method="GET", body=None, client_ip=None, extra=None):
    headers = {"Content-Type": "application/json"}
    if sess and sess.get("token"):
        headers["Authorization"] = "Bearer " + sess["token"]
    if client_ip:
        headers["X-Forwarded-For"] = client_ip      # NX1 uses it only if this app is on its trusted-proxy list
    headers.update(extra or {})
    req = urllib.request.Request(GW_URL + path, data=body, method=method, headers=headers)
    try:
        with urllib.request.build_opener(urllib.request.HTTPSHandler(context=SSL)).open(req, timeout=120) as r:
            return r.status, r.headers.get("Content-Type", "application/octet-stream"), r.read(), r.headers
    except urllib.error.HTTPError as e:
        if e.code == 401 and sess:
            sess["token"] = None
        return e.code, e.headers.get("Content-Type", "application/json"), e.read(), e.headers
    except (urllib.error.URLError, socket.timeout, ConnectionError, ssl.SSLError) as e:
        return 502, "application/json", json.dumps({"error": f"the lab server does not answer ({getattr(e, 'reason', e)})",
                                                     "offline": True}).encode(), {}


def diag():
    """Setup check: can this app reach NX1, and from which address does it come (for NX1's lists)."""
    out = dict(app=VERSION, gateway=GW_URL, certificate_pinned=os.path.isfile(CERT))
    t = time.time()
    code, _, data, _ = gateway(None, "/api/health")
    out["gateway_answers"] = code == 200
    out["gateway_reply"] = data[:300].decode("utf-8", "replace")
    out["gateway_ms"] = round((time.time() - t) * 1000)
    try:
        with urllib.request.urlopen("https://ifconfig.me/ip", timeout=8) as r:
            out["outgoing_ip"] = r.read(64).decode().strip()
    except Exception as e:
        out["outgoing_ip"] = f"unknown ({type(e).__name__})"
    return out


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "MicroscopyStudioWeb/" + VERSION

    def log_message(self, fmt, *args):
        pass

    def client_ip(self):
        # behind Serve's ingress: the LAST X-Forwarded-For entry is the one the ingress added itself;
        # earlier entries come from the visitor and can be made up
        xff = self.headers.get("X-Forwarded-For", "")
        return (xff.split(",")[-1].strip() if xff.strip() else self.client_address[0])[:64]

    def cookie(self, name):
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return None

    def send(self, code, body, ctype="application/json", extra=None, set_sid=None):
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
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Strict-Transport-Security", "max-age=31536000")
        if set_sid:
            self.send_header("Set-Cookie", f"studio_sid={set_sid}; Path=/; HttpOnly;{SECURE} SameSite=Strict")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        self.handle_any("GET")

    def do_HEAD(self):
        self.handle_any("GET")

    def do_POST(self):
        self.handle_any("POST")

    def read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("request too large")
        return self.rfile.read(n) if n else b""

    def handle_any(self, method):
        try:
            u = urllib.parse.urlsplit(self.path)
            path = u.path
            if path == "/healthz":
                return self.send(200, {"ok": True, "version": VERSION})
            if path == "/diag":
                return self.send(200, diag())
            sid = self.cookie("studio_sid")
            sess = get_session(sid)
            if path in ("/", "/index.html"):
                set_sid = None
                if not sess:
                    sid, sess = new_session()
                    set_sid = sid
                with open(UI, encoding="utf-8") as f:
                    page = f.read().replace("__STUDIO_KEY__", sess["csrf"]).replace("__APP_NAME__", APP_NAME)
                return self.send(200, page, "text/html; charset=utf-8", set_sid=set_sid)
            if not sess:
                return self.send(401, {"error": "your session ended; reload the page"})
            # state-changing calls must carry the page's key (another web site cannot read it)
            if method == "POST" and not secrets.compare_digest(self.headers.get("X-Studio-Key", ""), sess["csrf"]):
                return self.send(403, {"error": "missing page key; reload the page"})
            if path == "/local/status":
                return self.send(200, dict(app=APP_NAME, version=VERSION, gateway_url="NX1 lab server", web=True,
                                           signed_in=bool(sess["token"]), user=sess["user"], home="(web version: nothing is stored here)",
                                           mode="web", share_path="", share_available=False, config_mode="web",
                                           support=SUPPORT, default_user="", packages={}))
            if path == "/local/login" and method == "POST":
                code, ctype, data, _ = gateway(sess, "/api/login", "POST", self.read_body(), self.client_ip())
                if code == 200:
                    d = json.loads(data)
                    with _lock:                          # a fresh session id at sign-in (no session fixation)
                        _sessions.pop(sid, None)
                    nsid, nsess = new_session()
                    nsess.update(token=d["token"], user=d["user"], csrf=sess["csrf"])
                    return self.send(200, {"ok": True, "user": d["user"]}, set_sid=nsid)
                return self.send(code, data, ctype)
            if path == "/local/logout" and method == "POST":
                if sess["token"]:
                    gateway(sess, "/api/logout", "POST", b"{}", self.client_ip())
                sess["token"] = sess["user"] = None
                return self.send(200, {"ok": True})
            if path.startswith("/local/"):
                return self.send(404, {"error": "not available in the web version; use the downloadable app for files on your computer"})
            if path.startswith("/api/"):
                if not sess["token"]:
                    return self.send(401, {"error": "please sign in"})
                body = self.read_body() if method == "POST" else None
                xh = {"If-None-Match": self.headers["If-None-Match"]} if self.headers.get("If-None-Match") else None
                code, ctype, data, hdrs = gateway(sess, path + ("?" + u.query if u.query else ""), method, body,
                                                  self.client_ip(), xh)
                keep = {k: hdrs[k] for k in ("ETag", "Cache-Control") if hdrs and hdrs.get(k)} if path == "/api/tile" else None
                if code == 304:
                    self.send_response(304)
                    for k, v in (keep or {}).items():
                        self.send_header(k, v)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                return self.send(code, data, ctype, extra=keep)
            return self.send(404, {"error": "not found"})
        except BrokenPipeError:
            pass
        except ValueError as ex:
            self.send(400, {"error": str(ex)})
        except Exception as ex:
            traceback.print_exc()
            try:
                self.send(500, {"error": f"{type(ex).__name__}"})
            except Exception:
                pass


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    srv = Server(("0.0.0.0", PORT), Handler)
    print(f"{APP_NAME} web {VERSION} on port {PORT}; lab server {GW_URL}; certificate pinned: {os.path.isfile(CERT)}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
