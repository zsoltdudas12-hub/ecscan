"""Push stoc_export.csv into the "Stoc actual Electro-Component" Google Sheet.

    python push_to_sheets.py
    python push_to_sheets.py --csv other.csv --sheet "Some Other Sheet"
    python push_to_sheets.py --key 1AbC...          # no Drive API needed
    python push_to_sheets.py --dry-run        # read and report, write nothing

Standalone on purpose: export_stock.py produces the CSV, this publishes it, and
either can fail or be rerun without the other.

Every run fully replaces the sheet contents, so it always mirrors the latest
export rather than accumulating.
"""
import argparse
import csv
import json
import pathlib
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
CSV_IN = HERE / "stoc_export.csv"
CREDS = HERE / "saga-credentials.json"
SHEET_NAME = "Stoc actual Electro-Component"


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def die(msg, code=1):
    log("FAILED: " + msg)
    sys.exit(code)


def service_account_email(path):
    """Named in errors: 'not found' almost always means 'not shared with it'."""
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("client_email", "?")
    except Exception:
        return "?"


def read_rows(path):
    """The CSV is semicolon-delimited with a UTF-8 BOM; utf-8-sig eats the BOM so
    the first column is 'cod' and not '﻿cod'."""
    if not path.exists():
        die(f"{path} not found - run export_stock.py --csv first")
    if path.stat().st_size == 0:
        die(f"{path} is empty")

    with path.open(encoding="utf-8-sig", newline="") as fh:
        rows = [r for r in csv.reader(fh, delimiter=";") if any(c.strip() for c in r)]

    if len(rows) < 2:
        die(f"{path.name} has no data rows (found {len(rows)} line(s))")
    header = [c.strip() for c in rows[0]]
    if "cod" not in header or "stoc" not in header:
        log(f"warning: header {header!r} has no 'cod'/'stoc' column")
    log(f"read {len(rows) - 1} data rows from {path.name}  header={header}")
    return rows


def push(rows, sheet_name, creds_path, key=None):
    try:
        import gspread
        from gspread.exceptions import APIError, SpreadsheetNotFound, WorksheetNotFound
    except ImportError:
        die("gspread is not installed:  pip install gspread google-auth")

    email = service_account_email(creds_path)

    try:
        client = gspread.service_account(filename=str(creds_path))
    except FileNotFoundError:
        die(f"credentials not found at {creds_path}")
    except ValueError as exc:
        die(f"{creds_path.name} is not a valid service-account key: {exc}")
    except Exception as exc:
        die(f"could not authenticate with {creds_path.name}: "
            f"{type(exc).__name__}: {exc}")

    try:
        # Opening by NAME makes gspread search Drive for the file, so it needs the
        # Drive API enabled. Opening by KEY talks only to the Sheets API, which is
        # why --key works when the project has Drive switched off.
        book = client.open_by_key(key) if key else client.open(sheet_name)
    except SpreadsheetNotFound:
        die(f'no spreadsheet {"with that key" if key else chr(34) + sheet_name + chr(34)} '
            f"is visible to this service account.\n"
            f"         Share it with {email} (Editor), or check for typos.")
    except APIError as exc:
        msg = str(exc)
        if "drive.googleapis.com" in msg or "Drive API has not been used" in msg:
            die("opening by name needs the Google Drive API, which is not enabled "
                "for this project.\n"
                "         Either enable it (the link is in the message below), or "
                "rerun with\n"
                "           python push_to_sheets.py --key <spreadsheet-id>\n"
                "         which uses only the Sheets API. The id is the long string "
                "in the sheet URL:\n"
                "           docs.google.com/spreadsheets/d/<THIS PART>/edit\n\n"
                f"         {msg}")
        die(f"Google API rejected the open: {exc}")
    except Exception as exc:
        die(f"could not open the spreadsheet: {type(exc).__name__}: {exc}")

    try:
        ws = book.sheet1
    except (WorksheetNotFound, IndexError):
        die(f'"{sheet_name}" has no first worksheet')

    log(f'opened "{book.title}" / worksheet "{ws.title}" '
        f"(currently {ws.row_count}x{ws.col_count})")

    width = max(len(r) for r in rows)
    padded = [r + [""] * (width - len(r)) for r in rows]

    try:
        ws.clear()
        # a fresh sheet is 1000 rows; writing ~3,300 without resizing fails with
        # "range exceeds grid limits". Resizing also drops rows left over from a
        # previous, longer export.
        ws.resize(rows=max(len(padded), 1), cols=max(width, 1))
        # RAW, not USER_ENTERED: Sheets would read the code 48204.200 as the
        # number 48204.2 and silently corrupt it.
        ws.update(values=padded, range_name="A1", value_input_option="RAW")
    except APIError as exc:
        die(f"Google API rejected the write: {exc}")
    except Exception as exc:
        die(f"write failed: {type(exc).__name__}: {exc}")

    return book, ws, len(padded)


def main():
    ap = argparse.ArgumentParser(
        description="Overwrite a Google Sheet with the current stock export.")
    ap.add_argument("--csv", default=str(CSV_IN))
    ap.add_argument("--sheet", default=SHEET_NAME)
    ap.add_argument("--key", default=None,
                    help="spreadsheet id from its URL; avoids needing the Drive API")
    ap.add_argument("--credentials", default=str(CREDS))
    ap.add_argument("--dry-run", action="store_true",
                    help="read the CSV and report, but do not write")
    args = ap.parse_args()

    csv_path = pathlib.Path(args.csv).resolve()
    creds_path = pathlib.Path(args.credentials).resolve()

    if not creds_path.exists():
        die(f"credentials not found at {creds_path}")

    rows = read_rows(csv_path)

    if args.dry_run:
        target = f"key {args.key}" if args.key else f'"{args.sheet}"'
        log(f"dry run: would replace {target} with {len(rows)} rows "
            f"({len(rows) - 1} articles)")
        log(f"first data row: {rows[1]}   last: {rows[-1]}")
        return

    book, ws, written = push(rows, args.sheet, creds_path, args.key)
    log(f"wrote {written} rows ({written - 1} articles) to \"{book.title}\"")
    log(f"url: {book.url}")


if __name__ == "__main__":
    main()
