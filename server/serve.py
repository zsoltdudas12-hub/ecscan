"""EC Scanner server.

Runs in two shapes from one file:

  local   two listeners - http://127.0.0.1:8765 for this machine and
          https://<lan-ip>:8443 for the phone, using the self-signed cert.
          HTTPS is needed because the barcode camera (getUserMedia) only
          runs in a secure context.

  hosted  one listener on $PORT, plain HTTP. The platform terminates TLS in
          front of it, so requests that did not arrive over HTTPS are
          redirected rather than served.

Only ./public is served. Server code, credentials, the Dropbox cache and any
customer documents live outside it and are therefore unreachable over HTTP.

Auth: HTTP Basic, applied to every request including the very first byte of the
app. The in-page access code is a convenience, not a protection - it is checked
in JavaScript inside a file the visitor already has. Set ECSCAN_USERS to turn
this on; with it unset the server is open, which is fine on a private LAN and
never fine on the internet.
"""
import base64
import functools
import hmac
import http.server
import json
import os
import socket
import socketserver
import ssl
import sys
import threading
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from dropbox_sync import DropboxSync                                  # noqa: E402
from stock_sync import StockSync                                      # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(os.path.dirname(HERE), "public")
CERT = os.path.join(HERE, "cert.pem")
KEY = os.path.join(HERE, "key.pem")
HTTP_PORT = 8765
HTTPS_PORT = 8443

CLOUD_PORT = os.environ.get("PORT")            # set by the hosting platform
HOSTED = bool(CLOUD_PORT)

dbx = DropboxSync()
stock = StockSync(dropbox=dbx)      # so stock can read from Dropbox too


def load_users():
    """ECSCAN_USERS='alice:pw1,bob:pw2' — or a local users.json for development."""
    raw = os.environ.get("ECSCAN_USERS", "").strip()
    users = {}
    for pair in raw.split(","):
        if ":" in pair:
            name, _, pw = pair.partition(":")
            if name.strip() and pw:
                users[name.strip()] = pw
    if not users:
        try:
            with open(os.path.join(HERE, "users.json"), encoding="utf-8") as fh:
                users = {str(k): str(v) for k, v in json.load(fh).items()}
        except (OSError, ValueError):
            pass
    return users


USERS = load_users()


def lan_ip():
    """The address this machine would use to reach the local network."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.168.1.1", 1))          # no packet is sent
        return s.getsockname()[0]
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return "127.0.0.1"
    finally:
        s.close()


class Handler(http.server.SimpleHTTPRequestHandler):
    # ---------------------------------------------------------------- headers
    def end_headers(self):
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if HOSTED:
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        super().end_headers()

    def send_head(self):
        for h in ("If-Modified-Since", "If-None-Match"):
            if h in self.headers:
                del self.headers[h]
        return super().send_head()

    def log_message(self, fmt, *args):
        port = self.server.server_address[1]
        print(f"[{port}] {self.address_string()} {fmt % args}", flush=True)

    # ---------------------------------------------------------------- guards
    def _https_ok(self):
        """Behind a platform router, refuse to answer plaintext requests."""
        if not HOSTED:
            return True
        proto = self.headers.get("X-Forwarded-Proto", "https")
        if proto == "https":
            return True
        host = self.headers.get("Host", "")
        self.send_response(301)
        self.send_header("Location", "https://" + host + self.path)
        self.end_headers()
        return False

    def _authorised(self):
        if not USERS:
            return True
        header = self.headers.get("Authorization", "")
        if header.startswith("Basic "):
            try:
                raw = base64.b64decode(header[6:]).decode("utf-8", "replace")
            except Exception:
                raw = ""
            name, _, pw = raw.partition(":")
            expected = USERS.get(name)
            # constant-time, and still compared when the user is unknown so the
            # response time does not reveal which half was wrong
            if hmac.compare_digest(pw or "", expected or os.urandom(16).hex()):
                return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="EC Scanner", charset="UTF-8"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    # ---------------------------------------------------------------- routes
    def do_HEAD(self):
        if not self._https_ok() or not self._authorised():
            return
        super().do_HEAD()

    def do_GET(self):
        if not self._https_ok() or not self._authorised():
            return
        path = urllib.parse.urlparse(self.path).path

        if path == "/healthz":                       # platform health check
            return self._json({"ok": True, "hosted": HOSTED})

        if path == "/stock.json":
            return self._json(stock.snapshot())

        if path == "/stock/check":
            try:
                n = stock.poll_once()
                stock.last_error = None
                stock.last_sync = __import__("time").time()
                return self._json({"ok": True, "rows": n, **stock.snapshot()})
            except Exception as exc:
                stock.last_error = str(exc)[:300]
                return self._json({"ok": False, "error": stock.last_error, **stock.snapshot()})

        if path == "/dropbox/orders.json":
            return self._json(dbx.snapshot())

        if path == "/dropbox/check":
            try:
                added = dbx.poll_once()
                dbx.last_error = None
                dbx.last_sync = __import__("time").time()
                return self._json({"ok": True, "added": added, **dbx.snapshot()})
            except Exception as exc:
                dbx.last_error = str(exc)[:300]
                return self._json({"ok": False, "error": dbx.last_error, **dbx.snapshot()})

        if path.startswith("/dropbox/file/"):
            file_id = urllib.parse.unquote(path[len("/dropbox/file/"):])
            if file_id.endswith(".pdf"):
                file_id = file_id[:-4]
            local = dbx.cached_path(file_id)
            if not local:
                self.send_error(404, "not cached")
                return None
            with open(local, "rb") as fh:
                blob = fh.read()
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            self.wfile.write(blob)
            return None

        return super().do_GET()

    def _json(self, payload):
        blob = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(blob)))
        self.end_headers()
        self.wfile.write(blob)
        return None


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


handler = functools.partial(Handler, directory=ROOT)


def banner():
    print(f"root  : {ROOT}", flush=True)
    print(f"auth  : {'Basic, ' + str(len(USERS)) + ' user(s)' if USERS else 'OPEN - set ECSCAN_USERS to protect'}",
          flush=True)


def serve_local_http():
    with Server(("127.0.0.1", HTTP_PORT), handler) as httpd:
        print(f"http  : http://127.0.0.1:{HTTP_PORT}/index.html  (this machine only)", flush=True)
        httpd.serve_forever()


def serve_local_https():
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(CERT, KEY)
    with Server(("0.0.0.0", HTTPS_PORT), handler) as httpd:
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
        print(f"https : https://{lan_ip()}:{HTTPS_PORT}/index.html  (phone, same Wi-Fi)", flush=True)
        httpd.serve_forever()


def serve_hosted():
    with Server(("0.0.0.0", int(CLOUD_PORT)), handler) as httpd:
        print(f"hosted: listening on :{CLOUD_PORT} (TLS terminated upstream)", flush=True)
        httpd.serve_forever()


banner()
dbx.start()                       # no-op until Dropbox is configured
stock.start()                     # no-op until STOCK_URL is set
if HOSTED:
    serve_hosted()
else:
    threading.Thread(target=serve_local_http, daemon=True).start()
    serve_local_https()
