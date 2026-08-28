"""Current SAGA stock levels -> a JSON endpoint the app can poll.

Two possible sources, in priority order:

  Dropbox   STOCK_DROPBOX_PATH, e.g. /Orders/stoc_export.csv - fetched with the
            same token the order sync uses. Nothing is made public.
  URL       STOCK_URL - any http(s) endpoint serving CSV or JSON.


Same shape as dropbox_sync.py: a daemon thread, a snapshot() the server hands
out, and last_sync/last_error so the UI can say something truthful.

Fetching happens here rather than in the browser on purpose. A published Google
Sheet redirects to googleusercontent.com, and cross-origin reads of it are not
reliable; going through the server removes the CORS question entirely, works the
same on the phone, and keeps the URL configured in one place.

Product codes are passed through RAW. Canonicalisation is the browser's job, so
normalizeProductCode() stays the single implementation on both sides.
"""
import csv
import io
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "stock.json")
UA = "ecScanner-stock-sync/1.0"

# Header names seen in SAGA exports, Romanian and English, in normalised form
CODE_KEYS = ("cod", "code", "codprodus", "productcode", "articol", "artno", "codarticol")
NAME_KEYS = ("denumire", "name", "nume", "descriere", "description", "produs")
QTY_KEYS = ("stoc", "stock", "cantitate", "disponibil", "cantitatedisponibila",
            "available", "qty", "quantity", "stocdisponibil")


def norm_header(h):
    return re.sub(r"[^a-z0-9]", "", (h or "").strip().lower())


def to_number(raw):
    """'12', '12.000', '1.234,5' and '' all have to survive."""
    s = str(raw or "").strip()
    if not s:
        return None
    s = s.replace(" ", "")
    if "," in s and "." in s:              # 1.234,5 -> thousands dot, decimal comma
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


class StockSync:
    def __init__(self, config_path=CONFIG, dropbox=None):
        self.config_path = config_path
        self.dropbox = dropbox            # a DropboxSync, when stock lives there
        self.cfg = {}
        self.rows = []
        self.last_sync = None
        self.last_error = None
        self.lock = threading.Lock()
        self._load()

    # ---------------------------------------------------------------- config
    @property
    def dropbox_path(self):
        return (self.cfg.get("dropbox_path") or "").strip()

    @property
    def source(self):
        if self.dropbox_path and self.dropbox is not None:
            return "dropbox"
        return "url" if self.url else ""

    @property
    def configured(self):
        return bool(self.source)

    @property
    def url(self):
        return (self.cfg.get("url") or "").strip()

    @property
    def poll_seconds(self):
        try:
            return max(30, int(self.cfg.get("poll_seconds", 300)))
        except (TypeError, ValueError):
            return 300

    def _load(self):
        env_url = os.environ.get("STOCK_URL", "").strip()
        env_path = os.environ.get("STOCK_DROPBOX_PATH", "").strip()
        if env_url or env_path:
            self.cfg = {"url": env_url, "dropbox_path": env_path,
                        "poll_seconds": os.environ.get("STOCK_POLL_SECONDS", "300")}
            return
        try:
            with open(self.config_path, encoding="utf-8") as fh:
                self.cfg = json.load(fh)
        except (OSError, ValueError):
            self.cfg = {}

    # ---------------------------------------------------------------- fetch
    def _get(self):
        req = urllib.request.Request(self.url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read(), (r.headers.get("Content-Type") or "")

    @staticmethod
    def _decode(blob):
        for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
            try:
                return blob.decode(enc)
            except UnicodeDecodeError:
                continue
        return blob.decode("utf-8", "replace")

    @staticmethod
    def _from_json(text):
        data = json.loads(text)
        if isinstance(data, dict):
            for key in ("rows", "items", "data", "stock"):
                if isinstance(data.get(key), list):
                    data = data[key]
                    break
        return data if isinstance(data, list) else []

    @staticmethod
    def _from_csv(text):
        sample = text[:4096]
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
        return list(csv.DictReader(io.StringIO(text), dialect=dialect))

    @staticmethod
    def _pick(row, keys):
        by_norm = {norm_header(k): v for k, v in row.items() if k}
        for k in keys:
            if by_norm.get(k) not in (None, ""):
                return by_norm[k]
        return None

    def parse(self, text, content_type=""):
        stripped = text.lstrip()
        looks_json = "json" in content_type.lower() or stripped[:1] in ("[", "{")
        raw = self._from_json(text) if looks_json else self._from_csv(text)

        out = []
        for row in raw:
            if not isinstance(row, dict):
                continue
            code = self._pick(row, CODE_KEYS)
            qty = to_number(self._pick(row, QTY_KEYS))
            if code is None or qty is None:
                continue
            code = str(code).strip()
            if not code:
                continue
            out.append({"code": code,                       # raw: the app canonicalises
                        "name": str(self._pick(row, NAME_KEYS) or "").strip(),
                        "qty": qty})
        return out

    def poll_once(self):
        if not self.configured:
            return 0
        if self.source == "dropbox":
            blob, ctype = self.dropbox.download_file(self.dropbox_path), ""
        else:
            blob, ctype = self._get()
        rows = self.parse(self._decode(blob), ctype)
        if not rows:
            raise RuntimeError("no usable rows - check the export has a code column "
                               "and a stock column")
        with self.lock:
            self.rows = rows
        return len(rows)

    def snapshot(self):
        with self.lock:
            rows = list(self.rows)
        return {
            "configured": self.configured,
            "source": self.source,
            "origin": self.dropbox_path if self.source == "dropbox" else self.url,
            "connected": self.configured and self.last_error is None,
            "last_sync": self.last_sync,
            "last_error": self.last_error,
            "poll_seconds": self.poll_seconds,
            "count": len(rows),
            "rows": rows,
        }

    # ---------------------------------------------------------------- thread
    def run_forever(self):
        while True:
            try:
                n = self.poll_once()
                self.last_error = None
                self.last_sync = time.time()
                print(f"[stock] {n} rows", flush=True)
            except Exception as exc:                     # keep the thread alive
                self.last_error = str(exc)[:300]
                print(f"[stock] {self.last_error}", flush=True)
            time.sleep(self.poll_seconds)

    def start(self):
        if not self.configured:
            print("[stock] not configured - set STOCK_DROPBOX_PATH (or STOCK_URL) "
                  "to enable", flush=True)
            return None
        t = threading.Thread(target=self.run_forever, daemon=True)
        t.start()
        where = self.dropbox_path if self.source == "dropbox" else self.url
        print(f"[stock] source={self.source} {where} every {self.poll_seconds}s",
              flush=True)
        return t
