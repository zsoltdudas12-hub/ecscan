"""Dropbox -> local cache sync for EC Scanner.

Watches one Dropbox folder for order PDFs and keeps a local copy of each, plus a
manifest the app can poll. Only fetching happens here; parsing stays in the
browser, which already has a pipeline proven against the real SAGA files.

No third-party packages are installed on this machine, so this is stdlib only -
the same urllib approach that already worked for the icotek catalogue pull.

Credentials live in dropbox.json in THIS directory, never in the served document
root: that folder is exposed on the LAN and would publish the token to every
device on the Wi-Fi.
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "dropbox.json")
CACHE = os.environ.get("DROPBOX_CACHE") or os.path.join(HERE, "dropbox-cache")
MANIFEST = os.path.join(CACHE, "manifest.json")

TOKEN_URL = "https://api.dropboxapi.com/oauth2/token"
API = "https://api.dropboxapi.com/2/"
CONTENT = "https://content.dropboxapi.com/2/"
UA = "ecScanner-dropbox-sync/1.0"


def safe_name(file_id):
    """Dropbox ids look like 'id:aBc123' - the colon is illegal in Windows paths."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", file_id)


class DropboxError(Exception):
    pass


class DropboxSync:
    def __init__(self, config_path=CONFIG, cache_dir=CACHE):
        self.config_path = config_path
        self.cache_dir = cache_dir
        self.cfg = {}
        self.manifest = {}          # id -> record
        self.cursor = None
        self.token = None
        self.token_expires = 0
        self.last_sync = None
        self.last_error = None
        self.lock = threading.Lock()
        self._load()

    # ---------------------------------------------------------------- config
    @property
    def configured(self):
        return bool(self.cfg.get("refresh_token") and self.cfg.get("app_key"))

    @property
    def folder(self):
        return self.cfg.get("folder", "")

    @property
    def poll_seconds(self):
        try:
            return max(10, int(self.cfg.get("poll_seconds", 30)))
        except (TypeError, ValueError):
            return 30

    def _load(self):
        env = {
            "app_key": os.environ.get("DROPBOX_APP_KEY", ""),
            "app_secret": os.environ.get("DROPBOX_APP_SECRET", ""),
            "refresh_token": os.environ.get("DROPBOX_REFRESH_TOKEN", ""),
            "folder": os.environ.get("DROPBOX_FOLDER", ""),
            "poll_seconds": os.environ.get("DROPBOX_POLL_SECONDS", "30"),
        }
        if env["app_key"] and env["refresh_token"]:
            self.cfg = env                       # hosted: config vars win
        else:
            try:
                with open(self.config_path, encoding="utf-8") as fh:
                    self.cfg = json.load(fh)
            except (OSError, ValueError):
                self.cfg = {}
        os.makedirs(self.cache_dir, exist_ok=True)
        try:
            with open(MANIFEST, encoding="utf-8") as fh:
                data = json.load(fh)
            self.manifest = data.get("files", {})
            self.cursor = data.get("cursor")
        except (OSError, ValueError):
            self.manifest, self.cursor = {}, None

    def _save_manifest(self):
        tmp = MANIFEST + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"cursor": self.cursor, "files": self.manifest}, fh, indent=1)
        os.replace(tmp, MANIFEST)

    # ---------------------------------------------------------------- http
    def _access_token(self, force=False):
        if self.token and not force and time.time() < self.token_expires - 60:
            return self.token
        data = urllib.parse.urlencode({
            "grant_type": "refresh_token",
            "refresh_token": self.cfg["refresh_token"],
            "client_id": self.cfg["app_key"],
            "client_secret": self.cfg.get("app_secret", ""),
        }).encode()
        req = urllib.request.Request(TOKEN_URL, data=data,
                                     headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                payload = json.load(r)
        except urllib.error.HTTPError as exc:
            raise DropboxError(f"token refresh failed ({exc.code}): "
                               f"{exc.read().decode('utf-8', 'replace')[:200]}") from None
        self.token = payload["access_token"]
        self.token_expires = time.time() + int(payload.get("expires_in", 14400))
        return self.token

    def _post(self, url, body=None, arg=None, retry=True):
        headers = {"Authorization": "Bearer " + self._access_token(),
                   "User-Agent": UA}
        data = b""
        if arg is not None:                      # content endpoints
            headers["Dropbox-API-Arg"] = json.dumps(arg)
        elif body is not None:                   # rpc endpoints
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            if exc.code == 401 and retry:        # token expired mid-flight
                self._access_token(force=True)
                return self._post(url, body, arg, retry=False)
            raise DropboxError(f"{url.rsplit('/', 1)[-1]} failed "
                               f"({exc.code}): {detail}") from None

    def rpc(self, endpoint, body):
        return json.loads(self._post(API + endpoint, body=body) or b"{}")

    # ---------------------------------------------------------------- sync
    def _entries(self):
        """Changed entries since last poll; falls back to a full list."""
        if self.cursor:
            try:
                res = self.rpc("files/list_folder/continue", {"cursor": self.cursor})
            except DropboxError as exc:
                if "reset" not in str(exc):
                    raise
                self.cursor = None
                res = None
            if res is not None:
                out = list(res.get("entries", []))
                self.cursor = res.get("cursor", self.cursor)
                while res.get("has_more"):
                    res = self.rpc("files/list_folder/continue", {"cursor": self.cursor})
                    out += res.get("entries", [])
                    self.cursor = res.get("cursor", self.cursor)
                return out

        res = self.rpc("files/list_folder", {"path": self.folder, "recursive": False})
        out = list(res.get("entries", []))
        self.cursor = res.get("cursor")
        while res.get("has_more"):
            res = self.rpc("files/list_folder/continue", {"cursor": self.cursor})
            out += res.get("entries", [])
            self.cursor = res.get("cursor", self.cursor)
        return out

    def poll_once(self):
        if not self.configured:
            return 0
        entries = self._entries()
        added = 0
        for e in entries:
            tag = e.get(".tag")
            if tag == "deleted":
                self._forget(e.get("path_lower", ""))
                continue
            if tag != "file" or not e.get("name", "").lower().endswith(".pdf"):
                continue
            fid, rev = e.get("id"), e.get("rev")
            have = self.manifest.get(fid)
            if have and have.get("rev") == rev and os.path.exists(
                    os.path.join(self.cache_dir, safe_name(fid) + ".pdf")):
                continue
            blob = self._post(CONTENT + "files/download",
                              arg={"path": e.get("path_lower") or e.get("path_display")})
            path = os.path.join(self.cache_dir, safe_name(fid) + ".pdf")
            with open(path, "wb") as fh:
                fh.write(blob)
            self.manifest[fid] = {
                "id": fid,
                "name": e.get("name"),
                "rev": rev,
                "size": e.get("size", len(blob)),
                "client_modified": e.get("client_modified"),
                "path": e.get("path_display"),
                "cached_at": time.time(),
            }
            added += 1
        with self.lock:
            self._save_manifest()
        return added

    def _forget(self, path_lower):
        for fid, rec in list(self.manifest.items()):
            if (rec.get("path") or "").lower() == path_lower:
                try:
                    os.remove(os.path.join(self.cache_dir, safe_name(fid) + ".pdf"))
                except OSError:
                    pass
                self.manifest.pop(fid, None)

    def download_file(self, path):
        """Raw bytes of one Dropbox file. Used by the stock feed so it can share
        this connection's token instead of carrying a second copy of the OAuth
        dance. Additive - the order polling above does not go through here."""
        if not self.configured:
            raise DropboxError("Dropbox is not configured")
        return self._post(CONTENT + "files/download", arg={"path": path})

    def cached_path(self, file_id):
        rec = self.manifest.get(file_id)
        if not rec:
            return None
        path = os.path.join(self.cache_dir, safe_name(file_id) + ".pdf")
        return path if os.path.exists(path) else None

    def snapshot(self):
        with self.lock:
            files = sorted(self.manifest.values(),
                           key=lambda r: r.get("client_modified") or "", reverse=True)
        return {
            "configured": self.configured,
            "connected": self.configured and self.last_error is None,
            "folder": self.folder,
            "last_sync": self.last_sync,
            "last_error": self.last_error,
            "poll_seconds": self.poll_seconds,
            "files": files,
        }

    # ---------------------------------------------------------------- thread
    def run_forever(self):
        while True:
            try:
                n = self.poll_once()
                self.last_error = None
                self.last_sync = time.time()
                if n:
                    print(f"[dropbox] cached {n} new PDF(s)", flush=True)
            except Exception as exc:                     # keep the thread alive
                self.last_error = str(exc)[:300]
                print(f"[dropbox] {self.last_error}", flush=True)
            time.sleep(self.poll_seconds)

    def start(self):
        if not self.configured:
            print("[dropbox] not configured - run dropbox_auth.py to connect", flush=True)
            return None
        t = threading.Thread(target=self.run_forever, daemon=True)
        t.start()
        print(f"[dropbox] watching {self.folder or '/'} every {self.poll_seconds}s", flush=True)
        return t
