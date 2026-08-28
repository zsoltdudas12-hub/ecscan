"""Publish a customer-facing stock list to Dropbox and print its share link.

    python push_customer_stock.py
    python push_customer_stock.py --in-stock-only
    python push_customer_stock.py --path "/Public/Stoc Electro-Component.xlsx"
    python push_customer_stock.py --dry-run       # build the file, upload nothing

SEPARATE from push_to_dropbox.py on purpose. That one feeds the scanner's
shortfall check over a private API token; this one is a public link customers
open in a browser.

It deliberately does NOT upload stoc_export.xlsx. SAGA's own report carries
"Sold initial", "Val. intrata", "Val. iesita" and "Sold final" - stock
valuations and purchase/sale values - plus movement quantities and the internal
warehouse split. None of that belongs on a link anyone can open. The workbook
built here has three columns and nothing else.
"""
import argparse
import csv
import json
import pathlib
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
CSV_IN = HERE / "stoc_export.csv"
BUILD = HERE / "local" / "stoc_clienti.xlsx"
CREDS = HERE / "server" / "dropbox.json"
DEST = "/Stoc Electro-Component.xlsx"

TOKEN_URL = "https://api.dropboxapi.com/oauth2/token"
API = "https://api.dropboxapi.com/2/"
CONTENT = "https://content.dropboxapi.com/2/"
UA = "ecScanner-customer-stock/1.0"


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def die(msg, code=1):
    log("FAILED: " + msg)
    sys.exit(code)


# --------------------------------------------------------------------- build
def read_csv(path, in_stock_only):
    if not path.exists():
        die(f"{path} not found - run:  python export_stock.py --csv")
    with path.open(encoding="utf-8-sig", newline="") as fh:
        rows = [r for r in csv.DictReader(fh, delimiter=";")]
    if not rows:
        die(f"{path.name} has no data rows")

    def qty(r):
        try:
            return float(str(r.get("stoc", "0")).replace(",", "."))
        except ValueError:
            return 0.0

    out = [(r.get("cod", "").strip(), r.get("denumire", "").strip(), qty(r))
           for r in rows if r.get("cod", "").strip()]
    total = len(out)
    if in_stock_only:
        out = [r for r in out if r[2] > 0]
    log(f"{path.name}: {total} articles"
        + (f", {len(out)} with stock" if in_stock_only else ""))
    return out


def build_workbook(rows, out_path):
    try:
        import openpyxl
        from openpyxl.styles import Alignment, Font
        from openpyxl.utils import get_column_letter
    except ImportError:
        die("openpyxl is needed:  pip install openpyxl")

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Stoc"

    stamp = time.strftime("%d.%m.%Y %H:%M")
    ws.append(["Stoc curent", "", f"actualizat {stamp}"])
    ws["A1"].font = Font(bold=True, size=13)
    ws["C1"].font = Font(italic=True, color="666666")
    ws.append([])

    ws.append(["Cod", "Denumire", "Stoc"])
    for c in ws[3]:
        c.font = Font(bold=True)
        c.alignment = Alignment(horizontal="center" if c.column == 3 else "left")

    for code, name, qty in rows:
        ws.append([code, name, int(qty) if float(qty).is_integer() else qty])

    ws.freeze_panes = "A4"
    ws.auto_filter.ref = f"A3:C{ws.max_row}"
    for col, width in ((1, 18), (2, 52), (3, 10)):
        ws.column_dimensions[get_column_letter(col)].width = width
    for row in ws.iter_rows(min_row=4, min_col=3, max_col=3):
        row[0].alignment = Alignment(horizontal="right")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".part.xlsx")
    wb.save(tmp)
    tmp.replace(out_path)
    return out_path


# --------------------------------------------------------------------- dropbox
def load_creds(path):
    if not path.exists():
        die(f"{path} not found - run:  python server\\dropbox_auth.py")
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        die(f"{path.name} is not readable JSON: {exc}")
    if not cfg.get("refresh_token") or not cfg.get("app_key"):
        die(f"{path.name} is incomplete - re-run dropbox_auth.py")
    return cfg


def access_token(cfg):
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
        die(f"Dropbox refused the credentials ({exc.code}): "
            f"{exc.read().decode('utf-8', 'replace')[:200]}")
    except urllib.error.URLError as exc:
        die(f"cannot reach Dropbox: {exc.reason}")


def call(token, url, body=None, arg=None, data=b"", attempts=4):
    """One Dropbox call, retrying the failures that are worth retrying.

    Dropbox answers 429 too_many_write_operations when the account is busy, with
    a retry_after hint. Unattended on a schedule, treating that as fatal would
    mean a failed run and a notification for something that fixes itself in a
    second. 5xx gets the same treatment; 4xx does not - those need a human.
    """
    headers = {"Authorization": "Bearer " + token, "User-Agent": UA}
    if arg is not None:
        headers["Dropbox-API-Arg"] = json.dumps(arg)
        headers["Content-Type"] = "application/octet-stream"
    else:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body or {}).encode()

    last = None
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}, None
        except urllib.error.HTTPError as exc:
            body_text = exc.read().decode("utf-8", "replace")
            last = (exc.code, body_text)
            if exc.code == 429 or exc.code >= 500:
                wait = 2 ** attempt
                try:                                   # honour Dropbox's own hint
                    wait = max(wait, int(json.loads(body_text)["error"]["retry_after"]) + 1)
                except Exception:
                    pass
                if attempt < attempts:
                    log(f"Dropbox busy ({exc.code}), retrying in {wait}s "
                        f"[{attempt}/{attempts - 1}]")
                    time.sleep(wait)
                    continue
            return None, last
        except urllib.error.URLError as exc:
            last = (0, str(exc.reason))
            if attempt < attempts:
                log(f"network error ({exc.reason}), retrying in {2 ** attempt}s")
                time.sleep(2 ** attempt)
                continue
            die(f"cannot reach Dropbox: {exc.reason}")
    return None, last


def scope_hint(body):
    if "missing_scope" in body or "insufficient_scope" in body:
        return ("\n         The Dropbox app is missing a permission. Tick "
                "files.content.write,\n         sharing.write and sharing.read in "
                "the App Console, then re-run\n         server\\dropbox_auth.py - "
                "scopes added after authorising do not\n         apply to an "
                "existing token.")
    return ""


def upload(token, blob, dest):
    res, err = call(token, CONTENT + "files/upload", data=blob,
                    arg={"path": dest, "mode": "overwrite", "mute": True})
    if err:
        die(f"upload rejected ({err[0]}): {err[1][:300]}{scope_hint(err[1])}")
    return res


def share_link(token, dest):
    """Create the link, or reuse the one already on this path.

    Reuse matters: a new link every run would break every bookmark customers
    have. Overwriting the file leaves the link pointing at the fresh contents.
    """
    res, err = call(token, API + "sharing/create_shared_link_with_settings",
                    body={"path": dest})
    if not err:
        return res.get("url", ""), "created"

    code, body = err
    if "shared_link_already_exists" in body:
        res, err2 = call(token, API + "sharing/list_shared_links",
                         body={"path": dest, "direct_only": True})
        if err2:
            die(f"could not list existing links ({err2[0]}): "
                f"{err2[1][:300]}{scope_hint(err2[1])}")
        links = res.get("links") or []
        if not links:
            die("Dropbox says a link exists but returned none - "
                "check the file in Dropbox and remove any odd sharing state")
        return links[0].get("url", ""), "reused"

    die(f"could not create a share link ({code}): {body[:300]}{scope_hint(body)}")


def main():
    ap = argparse.ArgumentParser(
        description="Publish a customer-facing stock list to Dropbox.")
    ap.add_argument("--csv", default=str(CSV_IN))
    ap.add_argument("--path", default=DEST, help="destination path in Dropbox")
    ap.add_argument("--build", default=str(BUILD), help="where to write the xlsx locally")
    ap.add_argument("--credentials", default=str(CREDS))
    ap.add_argument("--in-stock-only", action="store_true",
                    help="list only articles with stock above zero")
    ap.add_argument("--dry-run", action="store_true",
                    help="build the workbook but do not upload")
    args = ap.parse_args()

    rows = read_csv(pathlib.Path(args.csv).resolve(), args.in_stock_only)
    xlsx = build_workbook(rows, pathlib.Path(args.build).resolve())
    log(f"built {xlsx} ({xlsx.stat().st_size:,} bytes, {len(rows)} rows, "
        "columns: Cod / Denumire / Stoc)")

    dest = args.path if args.path.startswith("/") else "/" + args.path
    if args.dry_run:
        log(f"dry run: would upload to {dest} and share it")
        return

    cfg = load_creds(pathlib.Path(args.credentials).resolve())
    token = access_token(cfg)

    meta = upload(token, xlsx.read_bytes(), dest)
    log(f"uploaded {meta.get('path_display', dest)} "
        f"({meta.get('size', 0):,} bytes, rev {meta.get('rev', '?')})")

    url, how = share_link(token, dest)
    # Dropbox links now look like ...?rlkey=abc&dl=0, so a naive "?dl=0" swap
    # silently does nothing and both links come out identical.
    # Dropbox links now look like ...?rlkey=abc&dl=0, so a naive "?dl=0" swap
    # silently does nothing and both links come out identical.
    view = re.sub(r"([?&])dl=1", r"\g<1>dl=0", url)
    if "dl=" in url:
        download = re.sub(r"([?&])dl=0", r"\g<1>dl=1", url)
    else:
        download = url + ("&" if "?" in url else "?") + "dl=1"
    print()
    print("  " + "=" * 66)
    print(f"  CUSTOMER LINK ({how})")
    print(f"    view     {view}")
    print(f"    download {download}")
    print("  " + "=" * 66)
    print("  The link is stable - it stays the same every run, so customers")
    print("  can bookmark it once and always see the latest stock.")
    print()


if __name__ == "__main__":
    main()
