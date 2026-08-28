"""Upload stoc_export.csv to Dropbox, where the scanner app reads it.

    python push_to_dropbox.py
    python push_to_dropbox.py --path /Orders/stoc_export.csv
    python push_to_dropbox.py --dry-run

Replaces the Google Sheets step. The app's server pulls the file back with the
same Dropbox token it uses for order PDFs, so the stock levels are never exposed
on a public link, and there is one credential rather than two.

Credentials come from server/dropbox.json, written by server/dropbox_auth.py.
Standalone on purpose: export_stock.py makes the CSV, this publishes it, and
either can be rerun without the other.
"""
import argparse
import json
import pathlib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
CSV_IN = HERE / "stoc_export.csv"
CREDS = HERE / "server" / "dropbox.json"
DEST = "/stoc_export.csv"

TOKEN_URL = "https://api.dropboxapi.com/oauth2/token"
CONTENT = "https://content.dropboxapi.com/2/"
UA = "ecScanner-stock-push/1.0"


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def die(msg, code=1):
    log("FAILED: " + msg)
    sys.exit(code)


def load_creds(path):
    if not path.exists():
        die(f"{path} not found - run:  python server\\dropbox_auth.py")
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        die(f"{path.name} is not readable JSON: {exc}")
    missing = [k for k in ("app_key", "refresh_token") if not cfg.get(k)]
    if missing:
        die(f"{path.name} is missing {', '.join(missing)} - re-run dropbox_auth.py")
    return cfg


def access_token(cfg):
    """Short-lived token from the long-lived refresh token."""
    data = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": cfg["refresh_token"],
        "client_id": cfg["app_key"],
        "client_secret": cfg.get("app_secret", ""),
    }).encode()
    req = urllib.request.Request(TOKEN_URL, data=data, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)["access_token"]
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:200]
        die(f"Dropbox refused the credentials ({exc.code}): {body}\n"
            "         The refresh token may have been revoked - re-run dropbox_auth.py")
    except urllib.error.URLError as exc:
        die(f"cannot reach Dropbox: {exc.reason}")


def upload(token, blob, dest):
    """Overwrite mode: the app watches one stable path, not a pile of dated files."""
    arg = {"path": dest, "mode": "overwrite", "mute": True,
           "strict_conflict": False}
    req = urllib.request.Request(
        CONTENT + "files/upload", data=blob,
        headers={"Authorization": "Bearer " + token,
                 "Dropbox-API-Arg": json.dumps(arg),
                 "Content-Type": "application/octet-stream",
                 "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.load(r)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:300]
        if exc.code == 401:
            die(f"Dropbox rejected the token (401): {body}")
        if "insufficient_scope" in body or "missing_scope" in body:
            die("the Dropbox app lacks files.content.write.\n"
                "         Tick it in the App Console Permissions tab, then re-run\n"
                "         dropbox_auth.py - scopes added after authorising do not\n"
                f"         apply to an existing token.\n\n         {body}")
        die(f"upload rejected ({exc.code}): {body}")
    except urllib.error.URLError as exc:
        die(f"cannot reach Dropbox: {exc.reason}")


def main():
    ap = argparse.ArgumentParser(
        description="Upload the stock export to Dropbox for the scanner app.")
    ap.add_argument("--csv", default=str(CSV_IN))
    ap.add_argument("--path", default=DEST, help="destination path in Dropbox")
    ap.add_argument("--credentials", default=str(CREDS))
    ap.add_argument("--dry-run", action="store_true",
                    help="check the file and credentials, upload nothing")
    args = ap.parse_args()

    csv_path = pathlib.Path(args.csv).resolve()
    if not csv_path.exists():
        die(f"{csv_path} not found - run:  python export_stock.py --csv")
    blob = csv_path.read_bytes()
    if not blob:
        die(f"{csv_path.name} is empty")

    text = blob.decode("utf-8-sig", "replace")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    log(f"{csv_path.name}: {len(blob):,} bytes, {len(lines) - 1} data rows, "
        f"header={lines[0]!r}")

    dest = args.path if args.path.startswith("/") else "/" + args.path
    cfg = load_creds(pathlib.Path(args.credentials).resolve())

    if args.dry_run:
        log(f"dry run: would upload to Dropbox at {dest} (overwrite)")
        return

    token = access_token(cfg)
    meta = upload(token, blob, dest)
    log(f"uploaded to {meta.get('path_display', dest)} "
        f"({meta.get('size', len(blob)):,} bytes, rev {meta.get('rev', '?')})")
    log(f"point the server at it:  STOCK_DROPBOX_PATH={dest}")


if __name__ == "__main__":
    main()
