"""Export the current stock report from SAGA Web.

    python export_stock.py                 # headless, writes stoc_export.xlsx
    python export_stock.py --headed        # watch it work
    python export_stock.py --out other.xlsx
    python export_stock.py --fresh         # ignore saved state, use the cookies

Authentication, in order of preference:

  1. saved session state (local/saga_state.json) from the last good run
  2. sagaCookies.json.txt exported from a logged-in browser
  3. SAGA_USERNAME / SAGA_PASSWORD, if it still lands on the login form

Whichever succeeds, the resulting cookies and localStorage are written back to
the state file so the next run starts from a recognised session.

Authenticates with cookies exported from a logged-in browser session
(sagaCookies.json.txt). The path through the UI, confirmed by exploration:

    /sagac/SituatiiStocuri      the stock screen, reachable directly
    #extratoolbarTiparire       "Print" - opens the print dialog
    #modalTiparire_Stocuri_XLS  exports and dismisses the dialog in one click
                                (the Accept button is NOT part of this path)

Some days SAGA lands on the login or company-connect page instead. The script
branches on the URL it actually ends up at rather than assuming, so both days
work without a code change.
"""
import argparse
import csv
import json
import os
import pathlib
import re
import sys
import time

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

HERE = pathlib.Path(__file__).resolve().parent
COOKIES = HERE / "sagaCookies.json.txt"
OUT = HERE / "stoc_export.xlsx"
CSV_OUT = HERE / "stoc_export.csv"
CATALOG_HTML = HERE / "public" / "index.html"
CATALOG_CSV = HERE / "icotek-master-list.csv"
SHOTS = HERE / "local"
# Cookies AND localStorage from the last good run. Reusing it is what stops a
# scheduled run looking like a brand-new device to SAGA every time.
STATE = HERE / "local" / "saga_state.json"

STOCK_URL = "https://web3.sagasoft.ro/sagac/SituatiiStocuri"
APP_HOST = "web3.sagasoft.ro"

# Chrome extension exports use names Playwright rejects
SAME_SITE = {"no_restriction": "None", "unspecified": "Lax",
             "lax": "Lax", "strict": "Strict", "none": "None"}

# The connect page could not be mapped (with valid cookies it redirects away),
# so the control is found by meaning rather than by a selector guessed blind.
CONNECT_WORDS = re.compile(
    r"conect|conecteaz|selecteaz|intra|continu|acceseaz|connect|enter|continue",
    re.I)


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def die(msg, code=1):
    log("FAILED: " + msg)
    sys.exit(code)


def have_credentials():
    return bool(os.environ.get("SAGA_USERNAME", "").strip()
                and os.environ.get("SAGA_PASSWORD", ""))


def load_cookies(path):
    """Cookies if there are any, otherwise an empty list - never fatal.

    Cookies are one of three ways in, so "no cookies" is not an error on its own;
    it only matters if the saved state and the credentials are also missing, and
    that is decided in main(). Failing here used to abort the run before the
    login path could be tried at all.
    """
    if not path.exists():
        log(f"no cookie file at {path.name}")
        return []
    if path.stat().st_size == 0:
        log(f"{path.name} is empty")
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        log(f"{path.name} is not valid JSON ({exc}) - ignoring it")
        return []
    rows = raw if isinstance(raw, list) else raw.get("cookies", [])
    if not rows:
        log(f"{path.name} contains no cookies")
        return []

    out = []
    for c in rows:
        if not c.get("name") or c.get("value") is None:
            continue
        ck = {"name": c["name"], "value": c["value"],
              "domain": c.get("domain", ""), "path": c.get("path", "/")}
        exp = c.get("expirationDate") or c.get("expires")
        try:
            if exp and float(exp) > 0:
                ck["expires"] = float(exp)
        except (TypeError, ValueError):
            pass
        for k in ("httpOnly", "secure"):
            if k in c:
                ck[k] = bool(c[k])
        ss = str(c.get("sameSite", "")).lower()
        if ss in SAME_SITE:
            ck["sameSite"] = SAME_SITE[ss]
        out.append(ck)
    log(f"loaded {len(out)} cookies")
    return out


def shot(page, name):
    try:
        SHOTS.mkdir(parents=True, exist_ok=True)
        p = SHOTS / f"saga-{name}.png"
        page.screenshot(path=str(p), full_page=True)
        log(f"screenshot: {p}")
    except Exception:
        pass


def where_are_we(page):
    """login | connect | app | elsewhere - decided from the URL we actually got."""
    u = page.url.lower()
    if APP_HOST in u:
        return "app"
    if "/firme" in u:
        return "connect"
    if "sagasoft.ro" in u:
        # the login form is the tell; /Firme redirects here when the session died
        return "login" if page.locator("#wl_password").count() else "connect"
    return "elsewhere"


def pass_connect_page(page):
    """Click whatever moves the connect page along, and say what it found."""
    candidates = page.evaluate("""() => [...document.querySelectorAll(
            'a,button,input[type=submit],input[type=button],[role=button],tr[onclick],li[onclick]')]
        .filter(el => el.offsetParent !== null)
        .map((el, i) => ({i, tag: el.tagName.toLowerCase(),
                          text: (el.innerText || el.value || el.title || '').trim()
                                  .replace(/\\s+/g,' ').slice(0,60),
                          id: el.id || ''}))""")
    log(f"connect page shows {len(candidates)} controls:")
    for c in candidates[:20]:
        log(f"    <{c['tag']}> {c['text']!r} id={c['id']!r}")

    for c in candidates:
        if CONNECT_WORDS.search(c["text"] or "") or CONNECT_WORDS.search(c["id"] or ""):
            log(f"clicking {c['text'] or c['id']!r}")
            page.locator(
                "a,button,input[type=submit],input[type=button],[role=button],"
                "tr[onclick],li[onclick]"
            ).nth(c["i"]).click()
            return True

    # nothing matched by wording: a company list is often just rows to pick
    rows = page.locator("table tbody tr, .company, .firma")
    if rows.count():
        log(f"no worded control; clicking the first of {rows.count()} list rows")
        rows.first.click()
        return True
    return False


def cloudflare_challenge_page(page):
    """True when SAGA has paused on Cloudflare's anti-bot interstitial."""
    try:
        return bool(page.evaluate("""() => {
          const title = (document.title || '').toLowerCase();
          const text = (document.body?.innerText || '').toLowerCase();
          return text.includes('cloudflare')
              || title.includes('just a moment')
              || text.includes('checking your browser')
              || text.includes('verify you are human');
        }"""))
    except Exception:
        return False


def login_message(page):
    """Whatever SAGA is complaining about, without guessing at its markup."""
    try:
        return page.evaluate(r"""() => {
          const sel = '.validation-summary-errors,.field-validation-error,'
                    + '.alert,.alert-danger,.text-danger,.error,.sg-error,[role=alert]';
          for (const el of document.querySelectorAll(sel)) {
            const t = (el.innerText || '').trim();
            if (el.offsetParent !== null && t) return t.replace(/\s+/g, ' ').slice(0, 200);
          }
          return '';
        }""")
    except Exception:
        return ""


def do_login(page):
    """Attempt the login form. Returns 'ok', or 'no-credentials'.

    A rejected login ends the run here rather than returning, so the caller
    cannot mistake "the password was wrong" for "no password was configured" -
    which is exactly what the first version did, and it sent the reader looking
    for a missing secret that was in fact present.

    The button is type=button, not a submit, so the form is driven by the page's
    own JavaScript - click it and wait for the page to move rather than for a
    form navigation that never fires.
    """
    user = os.environ.get("SAGA_USERNAME", "").strip()
    secret = os.environ.get("SAGA_PASSWORD", "")
    if not user or not secret:
        return "no-credentials"

    log(f"logging in as {user}")
    page.fill("#wl_username", user)
    page.fill("#wl_password", secret)
    page.click("#login")

    try:
        page.wait_for_function(
            "() => !document.querySelector('#wl_password') "
            "|| location.pathname.toLowerCase() !== '/'",
            timeout=45000)
    except PWTimeout:
        pass
    page.wait_for_timeout(3000)

    if verification_wanted(page):
        shot(page, "email-code")
        die("SAGA is asking for an emailed verification code, which no unattended "
            "run can answer.\n"
            "         This happens when it does not recognise the machine. See the\n"
            "         note in .github/workflows/stock-sync.yml about caching the\n"
            "         session state, and check the cache is actually restoring.")

    if page.locator("#wl_password").count():          # still on the form
        shot(page, "login-rejected")
        note = login_message(page)
        die(f"SAGA did not accept the login for {user}."
            + (f"\n         It said: {note}" if note else
               "\n         It gave no message - check SAGA_USERNAME and "
               "SAGA_PASSWORD are correct.")
            + "\n         Screenshot above shows what the page looked like.")

    return "ok"


def verification_wanted(page):
    """Does the page want an emailed code? Look for a short numeric-ish input or
    wording about a code, rather than assuming a particular element id."""
    return page.evaluate("""() => {
      const text = (document.body.innerText || '').toLowerCase();
      const worded = ['cod de verificare', 'cod de securitate', 'verification code',
                      'security code', 'v-am trimis', 'trimis pe email',
                      'sent to your email', 'introduceti codul']
                     .some(w => text.includes(w));
      const field = [...document.querySelectorAll('input')].some(el => {
        if (el.offsetParent === null) return false;
        const s = ((el.id||'') + ' ' + (el.name||'') + ' ' +
                   (el.placeholder||'')).toLowerCase();
        return /(^|[^a-z])(cod|code|otp|token|pin)([^a-z]|$)/.test(s)
               && !/barcode|cod_bare|codbare/.test(s);
      });
      return worded || field;
    }""")


def reach_stock_screen(page, attempts=3):
    for attempt in range(1, attempts + 1):
        log(f"opening the stock screen (attempt {attempt}/{attempts})")
        page.goto(STOCK_URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3000)
        state = where_are_we(page)
        log(f"landed on: {state}  ({page.url})")

        if state == "app":
            try:
                page.wait_for_selector("#extratoolbarTiparire", timeout=30000)
                return True
            except PWTimeout:
                shot(page, "no-print-button")
                die("reached the app but the Print button (#extratoolbarTiparire) "
                    "never appeared - the page layout may have changed")

        if state == "connect":
            if not pass_connect_page(page):
                if cloudflare_challenge_page(page):
                    log("connect page looks like a Cloudflare challenge; waiting")
                    page.wait_for_timeout(12000)
                    continue
                shot(page, "connect-stuck")
                die("on the connect page but found nothing to click - see the "
                    "screenshot and the control list above")
            page.wait_for_timeout(4000)
            continue

        if state == "login":
            # do_login ends the run itself if the credentials are refused, so
            # reaching the die() below means there were none to try.
            if do_login(page) == "ok":
                log("logged in")
                page.wait_for_timeout(2000)
                continue
            shot(page, "login")
            die("SAGA wants a login and no credentials were provided.\n"
                "         Set SAGA_USERNAME and SAGA_PASSWORD, or re-export\n"
                "         sagaCookies.json.txt from a freshly logged-in browser.")

        shot(page, "unknown")
        die(f"unexpected page: {page.url}")

    return False


def export(page, out_path):
    log("opening the print dialog")
    page.click("#extratoolbarTiparire")
    page.wait_for_selector("#modalTiparire_Stocuri_XLS", state="visible", timeout=30000)

    title = page.locator("#DenumireRaport")
    if title.count():
        title.fill("Situatie stocuri")

    log("clicking XLS and waiting for the download")
    with page.expect_download(timeout=120000) as dl:
        page.click("#modalTiparire_Stocuri_XLS")     # this alone triggers the export
    download = dl.value
    log(f"SAGA offered: {download.suggested_filename}")

    tmp = out_path.with_suffix(out_path.suffix + ".part")
    download.save_as(str(tmp))

    head = tmp.read_bytes()[:4]
    if head[:2] != b"PK":
        tmp.unlink(missing_ok=True)
        die(f"downloaded file is not an XLSX (starts with {head!r}) - "
            "SAGA may have returned an error page instead")

    # replace only once the new file is known good, so a failure never leaves a
    # truncated export in place of yesterday's working one
    tmp.replace(out_path)
    return out_path.stat().st_size


# ---------------------------------------------------------------------------
# XLSX -> CSV
#
# The stock report lists a code once per warehouse section (SEDIU,
# MARF IN CURS DE APROV, ...), so the quantities have to be summed or a code
# that sits in one warehouse reads as zero from another's row.
#
# It also omits articles with no stock and no movement - roughly 2,700 of them.
# Absent is not the same as zero, so those are back-filled from the app's own
# built-in catalogue at zero; without that an order for a dormant article would
# never be flagged as short.
# ---------------------------------------------------------------------------

def normalize_code(raw):
    """The same rule as normalizeProductCode() in the app, so both sides agree."""
    code = str(raw or "").strip()
    if not code:
        return ""
    code = re.sub(r"\.0+$", "", code)              # 41211.0000 -> 41211
    if code.isdigit() and len(code) > 5:           # 48204200   -> 48204.200
        code = code[:5] + "." + code[5:]
    return code


def to_number(value):
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value or "").strip().replace(" ", "")
    if not s:
        return None
    if "," in s and "." in s:                      # 1.234,5 -> 1234.5
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def catalogue_names():
    """{canonical code: article name} from the app's own built-in catalogue."""
    if CATALOG_HTML.exists():
        html = CATALOG_HTML.read_text(encoding="utf-8", errors="replace")
        prefix_m = re.search(r'const CATALOG_PREFIX = ("(?:[^"\\]|\\.)*");', html)
        raw_m = re.search(r'const CATALOG_RAW = ("(?:[^"\\]|\\.)*");', html)
        if raw_m:
            raw = json.loads(raw_m.group(1))
            names = {}
            for line in raw.split("\n"):
                # barcode|code|pack|name - the name itself may contain '|',
                # so everything past the third field is the name
                parts = line.split("|")
                if len(parts) >= 2 and parts[1].strip():
                    names[normalize_code(parts[1])] = "|".join(parts[3:]).strip()
            if names:
                log(f"catalogue: {len(names)} codes from public/index.html")
                return names

    if CATALOG_CSV.exists():                       # fallback
        names = {}
        with CATALOG_CSV.open(encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                c = normalize_code(row.get("product_code"))
                if c:
                    names[c] = (row.get("name") or "").strip()
        log(f"catalogue: {len(names)} codes from {CATALOG_CSV.name}")
        return names

    log("catalogue: not found - dormant zero-stock articles will be missing")
    return {}


def read_stock(xlsx_path):
    """({code: summed 'Stoc final'}, {code: 'Denumire'}) from the report."""
    try:
        import openpyxl
    except ImportError:
        die("openpyxl is needed for --csv:  pip install openpyxl")

    ws = openpyxl.load_workbook(xlsx_path, data_only=True).active
    grid = [[c.value for c in row] for row in ws.iter_rows()]

    header, col = None, {}
    for i, row in enumerate(grid[:40]):
        vals = [str(v).strip() if v is not None else "" for v in row]
        if "Cod" in vals and "Stoc final" in vals:
            header = i
            col = {"cod": vals.index("Cod"), "stoc": vals.index("Stoc final")}
            if "Denumire" in vals:
                col["nume"] = vals.index("Denumire")
            break
    if header is None:
        die("could not find the 'Cod' / 'Stoc final' header row in the export")
    log(f"header row {header + 1}, Cod=col {col['cod'] + 1}, "
        f"Stoc final=col {col['stoc'] + 1}")

    totals, names, rows_used = {}, {}, 0
    for row in grid[header + 1:]:
        if col["cod"] >= len(row) or col["stoc"] >= len(row):
            continue
        code = normalize_code(row[col["cod"]])
        qty = to_number(row[col["stoc"]])
        if not code or qty is None:
            continue                               # section headings, blanks, totals
        totals[code] = totals.get(code, 0.0) + qty
        if "nume" in col and col["nume"] < len(row) and not names.get(code):
            names[code] = str(row[col["nume"]] or "").strip()
        rows_used += 1
    log(f"{rows_used} data rows -> {len(totals)} distinct codes (warehouses summed), "
        f"{sum(1 for v in names.values() if v)} named")
    return totals, names


def write_csv(totals, names, out_path):
    catalogue = catalogue_names()
    filled = sorted(set(catalogue) - set(totals))
    rows = dict(totals)
    for code in filled:
        rows[code] = 0.0                           # in the catalogue, absent from
                                                   # the report => genuinely zero
    log(f"{len(totals)} from the export + {len(filled)} back-filled at zero "
        f"= {len(rows)} rows")

    # SAGA's own wording wins for anything it reported; the catalogue supplies a
    # name for the dormant articles SAGA left out.
    def name_for(code):
        return (names.get(code) or catalogue.get(code) or "").strip()

    named = sum(1 for c in rows if name_for(c))
    log(f"names: {named}/{len(rows)} ({len(rows) - named} unnamed)")

    tmp = out_path.with_suffix(out_path.suffix + ".part")
    with tmp.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(["cod", "denumire", "stoc"])
        for code in sorted(rows):
            qty = rows[code]
            w.writerow([code, name_for(code),
                        int(qty) if float(qty).is_integer() else round(qty, 3)])
    tmp.replace(out_path)
    return len(rows)


def main():
    ap = argparse.ArgumentParser(description="Export the SAGA Web stock report.")
    ap.add_argument("--out", default=str(OUT), help="output path (overwritten)")
    ap.add_argument("--cookies", default=str(COOKIES))
    ap.add_argument("--csv", action="store_true",
                    help="also write stoc_export.csv (cod;stoc) for the scanner app")
    ap.add_argument("--csv-out", default=str(CSV_OUT))
    ap.add_argument("--state", default=str(STATE),
                    help="where the reusable session state is kept")
    ap.add_argument("--fresh", action="store_true",
                    help="ignore any cached session state and start from the cookies")
    ap.add_argument("--headed", action="store_true", help="show the browser")
    ap.add_argument("--keep-open", action="store_true",
                    help="leave the browser open on failure, to inspect")
    args = ap.parse_args()

    out_path = pathlib.Path(args.out).resolve()
    state_path = pathlib.Path(args.state).resolve()
    cookies_path = pathlib.Path(args.cookies).resolve()

    # Whichever was refreshed most recently is the better bet: a hand-exported
    # cookie file when the user has just fixed things, the saved state when a
    # scheduled run has been keeping itself alive.
    use_state = (not args.fresh and state_path.exists()
                 and (not cookies_path.exists()
                      or state_path.stat().st_mtime >= cookies_path.stat().st_mtime))
    cookies = [] if use_state else load_cookies(cookies_path)

    # Say up front which ways in are available. The first CI run failed on an
    # empty cookie file while perfectly good credentials sat unused, and a line
    # like this would have shown that at a glance.
    ways = []
    if use_state:
        ways.append(f"saved state ({state_path.name})")
    if cookies:
        ways.append(f"{len(cookies)} cookies")
    if have_credentials():
        ways.append(f"login as {os.environ['SAGA_USERNAME'].strip()}")
    log("authentication available: " + (", ".join(ways) if ways else "NONE"))

    if not ways:
        die("no way to authenticate.\n"
            "         Provide any one of:\n"
            "           - SAGA_USERNAME and SAGA_PASSWORD\n"
            f"           - cookies in {cookies_path.name}\n"
            f"           - a saved session at {state_path}")

    with sync_playwright() as pw:
        # Edge locally, bundled Chromium on a Linux CI runner where Edge does
        # not exist. Falls back rather than failing if the channel is missing.
        channel = os.environ.get("PLAYWRIGHT_CHANNEL", "msedge")
        try:
            browser = pw.chromium.launch(
                headless=not args.headed,
                **({"channel": channel} if channel and channel != "chromium" else {}))
        except Exception as exc:
            log(f"channel {channel!r} unavailable ({type(exc).__name__}); "
                "falling back to bundled Chromium")
            browser = pw.chromium.launch(headless=not args.headed)
        ctx = browser.new_context(
            viewport={"width": 1440, "height": 950}, accept_downloads=True,
            **({"storage_state": str(state_path)} if use_state else {}))
        if cookies:
            ctx.add_cookies(cookies)
        page = ctx.new_page()
        try:
            reach_stock_screen(page)

            # Save cookies AND localStorage now that we are authenticated, so the
            # next run can skip the login and, more importantly, not look like a
            # new device.
            try:
                state_path.parent.mkdir(parents=True, exist_ok=True)
                ctx.storage_state(path=str(state_path))
                log(f"session state saved to {state_path}")
            except Exception as exc:
                log(f"could not save session state: {type(exc).__name__}: {exc}")

            size = export(page, out_path)
            log(f"saved {out_path} ({size:,} bytes)")

            if args.csv:
                csv_path = pathlib.Path(args.csv_out).resolve()
                totals, names = read_stock(out_path)
                n = write_csv(totals, names, csv_path)
                log(f"saved {csv_path} ({n:,} rows)")
        except SystemExit:
            raise
        except Exception as exc:
            shot(page, "error")
            log(f"unexpected error: {type(exc).__name__}: {exc}")
            if args.keep_open:
                input("browser left open - press Enter to close ")
            sys.exit(1)
        finally:
            if not args.keep_open:
                browser.close()


if __name__ == "__main__":
    main()
