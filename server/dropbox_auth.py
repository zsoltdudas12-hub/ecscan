"""One-time Dropbox setup for EC Scanner.

    python dropbox_auth.py

Uses the authorization-code flow WITHOUT a redirect URI: Dropbox shows the code
on screen and you paste it back here. That matters because the phone reaches this
machine on a LAN IP that changes when you move location - a registered redirect
URI would break every time, this cannot.

Writes dropbox.json next to this script. That file holds the refresh token, so it
stays out of the served document root.
"""
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "dropbox.json")
AUTH_URL = "https://www.dropbox.com/oauth2/authorize"
TOKEN_URL = "https://api.dropboxapi.com/oauth2/token"
API = "https://api.dropboxapi.com/2/"
UA = "ecScanner-dropbox-auth/1.0"
# content.write lets push_to_dropbox.py drop the stock export into an
# EXISTING folder. That also needs the app to be "Full Dropbox" scoped -
# an "App folder" app can only ever see its own sandbox, never a folder
# you already had.
SCOPES = ("files.metadata.read files.content.read files.content.write "
          "sharing.write sharing.read")   # sharing.* = the customer link


def post_form(url, fields):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(fields).encode(),
                                 headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        sys.exit(f"\nDropbox rejected the request ({exc.code}):\n  {body}\n")


def rpc(token, endpoint, body):
    req = urllib.request.Request(
        API + endpoint, data=json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + token,
                 "Content-Type": "application/json", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        sys.exit(f"\n{endpoint} failed ({exc.code}):\n  {body}\n"
                 "\nIf this mentions 'missing_scope', tick files.metadata.read and\n"
                 "files.content.read in the App Console Permissions tab, then run\n"
                 "this script again - scopes added after authorising do not apply\n"
                 "to an existing token.\n")


def main():
    print("EC Scanner - connect Dropbox\n" + "=" * 32)
    print("From https://www.dropbox.com/developers/apps -> your app.")
    print("Permissions tab, ticked BEFORE authorising below:")
    print("   files.metadata.read  files.content.read  files.content.write")
    print("   sharing.write  sharing.read      (for the customer share link)")
    print("Access type must be Full Dropbox to reach an existing folder.\n")

    app_key = input("App key    : ").strip()
    app_secret = input("App secret : ").strip()
    if not app_key or not app_secret:
        sys.exit("both are required")

    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": app_key,
        "response_type": "code",
        "token_access_type": "offline",
        "scope": SCOPES,
    })
    print("\n1. Open this in a browser and click Allow:\n")
    print("   " + url)
    print("\n2. Dropbox shows an access code. Paste it here.\n")
    code = input("Code       : ").strip()
    if not code:
        sys.exit("no code given")

    tok = post_form(TOKEN_URL, {
        "code": code,
        "grant_type": "authorization_code",
        "client_id": app_key,
        "client_secret": app_secret,
    })
    refresh = tok.get("refresh_token")
    if not refresh:
        sys.exit("Dropbox returned no refresh_token. The authorize URL must include\n"
                 "token_access_type=offline - re-run this script.")
    access = tok["access_token"]
    print("\nAuthorised.\n")

    # List what this token can actually see, so the folder is chosen not guessed.
    # Works for both App-folder and Full-Dropbox apps: "" is the root either way.
    res = rpc(access, "files/list_folder", {"path": "", "recursive": False})
    folders = [e for e in res.get("entries", []) if e.get(".tag") == "folder"]
    pdfs_at_root = [e for e in res.get("entries", [])
                    if e.get(".tag") == "file" and e.get("name", "").lower().endswith(".pdf")]

    print("Folders this app can see:")
    print("   0) /   (the root itself" +
          (f", {len(pdfs_at_root)} PDF(s) here)" if pdfs_at_root else ")"))
    for i, f in enumerate(folders, start=1):
        print(f"   {i}) {f.get('path_display')}")
    if not folders and not pdfs_at_root:
        print("   (nothing yet - you can still type a path below)")

    choice = input("\nWhich folder holds the order PDFs? [number, or type a path]: ").strip()
    if choice == "0":
        folder = ""
    elif choice.isdigit() and 1 <= int(choice) <= len(folders):
        folder = folders[int(choice) - 1]["path_lower"]
    elif choice:
        folder = choice if choice.startswith("/") else "/" + choice
    else:
        folder = ""

    check = rpc(access, "files/list_folder", {"path": folder, "recursive": False})
    pdfs = [e for e in check.get("entries", [])
            if e.get(".tag") == "file" and e.get("name", "").lower().endswith(".pdf")]
    print(f"\n{folder or '/'} contains {len(pdfs)} PDF(s):")
    for e in pdfs[:10]:
        print(f"   {e['name']}")
    if len(pdfs) > 10:
        print(f"   ... and {len(pdfs) - 10} more")

    cfg = {"app_key": app_key, "app_secret": app_secret, "refresh_token": refresh,
           "folder": folder, "poll_seconds": 30}
    with open(CONFIG, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=1)
    try:
        os.chmod(CONFIG, 0o600)
    except OSError:
        pass

    print(f"\nSaved to {CONFIG}")
    print("This file holds your refresh token - it stays out of the served folder.")
    print("\nRestart serve.py and the app will start importing on its own.")


if __name__ == "__main__":
    main()
