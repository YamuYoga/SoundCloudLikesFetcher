#!/usr/bin/env python3
"""Fetch your last N SoundCloud likes and look each one up on Deezer.

Output: a CSV table (default likes.csv), plus the same list as a web page with
clickable links (likes.html). The CSV columns are
    sc_id, title, artist, year, download_url, buy_url, sc_url,
    deezer_status, deezer_id, deezer_artist, deezer_title, deezer_url, match_score

State is kept in a JSON cache (default likes_cache.json) so repeated runs
never re-query tracks that were already resolved.

Auth (SoundCloud):
  Option A (recommended, "my own likes"): log in once with
             python soundcloud_likes.py auth
           (needs SOUNDCLOUD_CLIENT_ID / SOUNDCLOUD_CLIENT_SECRET). This opens the
           browser, saves tokens to soundcloud_token.json and refreshes them
           automatically. A pasted SOUNDCLOUD_ACCESS_TOKEN still works and wins.
           -> uses GET /me/likes/tracks
  Option B (public profile): export SOUNDCLOUD_CLIENT_ID / SOUNDCLOUD_CLIENT_SECRET
           and pass --profile https://soundcloud.com/<you>
           -> client-credentials token, /resolve, then /users/{id}/likes/tracks
Deezer search needs no authentication.

Usage:
  python soundcloud_likes.py auth                 # one-time browser login
  python soundcloud_likes.py -n 50
  python soundcloud_likes.py -n 200 --retry-missing
  python soundcloud_likes.py --no-deezer          # SoundCloud table only
"""
from __future__ import annotations

import argparse
import base64
import csv
import difflib
import hashlib
import html
import http.server
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import urllib.parse
import webbrowser
from pathlib import Path

import requests

SC_API = "https://api.soundcloud.com"
SC_TOKEN_URL = "https://secure.soundcloud.com/oauth/token"
SC_AUTHORIZE_URL = "https://secure.soundcloud.com/authorize"
DEFAULT_REDIRECT_URI = "http://localhost:8080/callback"
DEFAULT_TOKEN_FILE = "soundcloud_token.json"
DEEZER_SEARCH = "https://api.deezer.com/search"

CSV_FIELDS = [
    "sc_id", "title", "artist", "year", "download_url", "buy_url", "sc_url",
    "deezer_status", "deezer_id", "deezer_artist", "deezer_title",
    "deezer_url", "match_score",
]

# Deezer status values
FOUND, NOT_FOUND, ERROR = "found", "not_found", "error"

session = requests.Session()
session.headers["User-Agent"] = "soundcloud-likes-fetcher/1.0"


# --------------------------------------------------------------------------- #
# HTTP helper with retry / rate-limit handling
# --------------------------------------------------------------------------- #
def http_get(url, *, params=None, headers=None, retries=4):
    """GET with retries on 429/5xx. Returns the Response, or raises."""
    delay = 1.0
    for attempt in range(retries + 1):
        try:
            r = session.get(url, params=params, headers=headers, timeout=20)
        except requests.RequestException as exc:
            if attempt == retries:
                raise
            print(f"  network error ({exc}); retrying in {delay:.0f}s", file=sys.stderr)
        else:
            if r.status_code == 429 or r.status_code >= 500:
                wait = float(r.headers.get("Retry-After", delay))
                if attempt == retries:
                    r.raise_for_status()
                print(f"  HTTP {r.status_code}; retrying in {wait:.0f}s", file=sys.stderr)
                delay = wait
            else:
                return r
        time.sleep(delay)
        delay *= 2
    raise RuntimeError("unreachable")


# --------------------------------------------------------------------------- #
# SoundCloud
# --------------------------------------------------------------------------- #
def get_client_credentials_token(client_id, client_secret):
    r = session.post(
        SC_TOKEN_URL,
        data={"grant_type": "client_credentials"},
        auth=(client_id, client_secret),
        headers={"Accept": "application/json; charset=utf-8"},
        timeout=20,
    )
    r.raise_for_status()
    return r.json()["access_token"]


def sc_headers(token):
    return {"Authorization": f"OAuth {token}", "Accept": "application/json; charset=utf-8"}


# --------------------------------------------------------------------------- #
# SoundCloud user login: authorization code + PKCE, token file, refresh
# --------------------------------------------------------------------------- #
class AuthError(Exception):
    pass


def client_credentials_from_env():
    cid = os.environ.get("SOUNDCLOUD_CLIENT_ID")
    secret = os.environ.get("SOUNDCLOUD_CLIENT_SECRET")
    if not (cid and secret):
        raise AuthError("Set SOUNDCLOUD_CLIENT_ID and SOUNDCLOUD_CLIENT_SECRET first "
                        "(from https://soundcloud.com/you/apps).")
    return cid, secret


def pkce_pair():
    """Return (code_verifier, code_challenge) for PKCE S256."""
    verifier = secrets.token_urlsafe(64)[:96]  # 43..128 chars of [A-Za-z0-9-_]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def token_request(data):
    """POST to the token endpoint; return the JSON body or raise AuthError."""
    try:
        r = session.post(SC_TOKEN_URL, data=data, timeout=20,
                         headers={"Accept": "application/json; charset=utf-8"})
    except requests.RequestException as exc:
        raise AuthError(f"Could not reach SoundCloud: {exc}") from exc
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code != 200 or "access_token" not in body:
        detail = body.get("error_description") or body.get("error") or r.text[:200]
        raise AuthError(f"Token request failed ({r.status_code}): {detail}")
    return body


def save_token_file(path, body, previous=None):
    """Write tokens atomically. Refresh tokens are single-use, so always keep the newest."""
    data = {
        "access_token": body["access_token"],
        # SoundCloud returns a new refresh token on every refresh; fall back to
        # the old one only if a response ever omits it.
        "refresh_token": body.get("refresh_token") or (previous or {}).get("refresh_token"),
        "expires_at": int(time.time()) + int(body.get("expires_in") or 3600),
        "scope": body.get("scope", ""),
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # owner-only on Unix
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    tmp.replace(path)
    return data


class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        ctx = self.server.ctx
        url = urllib.parse.urlsplit(self.path)
        if url.path != ctx.expected_path or ctx.done.is_set():
            self.send_response(404)
            self.end_headers()
            return
        ctx.result = dict(urllib.parse.parse_qsl(url.query))
        ok = "code" in ctx.result
        msg = ("Login complete. You can close this tab and return to the terminal." if ok
               else "Login failed. Check the terminal for details.")
        self.send_response(200 if ok else 400)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(f"<html><body><h2>{msg}</h2></body></html>".encode("utf-8"))
        ctx.done.set()

    def log_message(self, *args):  # keep the terminal quiet
        pass


class _IPv6Server(http.server.HTTPServer):
    address_family = socket.AF_INET6


def _start_callback_servers(port, ctx):
    """Listen on loopback only. Browsers may resolve localhost to 127.0.0.1 or
    ::1, so listen on both where possible; IPv4 is required."""
    servers = [http.server.HTTPServer(("127.0.0.1", port), _CallbackHandler)]
    if socket.has_ipv6:
        try:
            servers.append(_IPv6Server(("::1", port), _CallbackHandler))
        except OSError:
            pass  # no IPv6 loopback, or port taken there: IPv4 is enough
    for srv in servers:
        srv.ctx = ctx
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.5},
                         daemon=True).start()
    return servers


def login(token_path, redirect_uri, timeout=300, open_browser=True):
    """Run the browser login and save tokens to token_path."""
    cid, secret = client_credentials_from_env()
    parts = urllib.parse.urlsplit(redirect_uri)
    if parts.scheme != "http" or parts.hostname not in ("localhost", "127.0.0.1"):
        raise AuthError("The redirect URI must be http://localhost:<port>/<path> "
                        f"(got {redirect_uri}).")
    port = parts.port or 80

    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(24)
    auth_url = SC_AUTHORIZE_URL + "?" + urllib.parse.urlencode({
        "client_id": cid,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
    })

    ctx = argparse.Namespace(expected_path=parts.path or "/", result=None,
                             done=threading.Event())
    try:
        servers = _start_callback_servers(port, ctx)
    except OSError as exc:
        raise AuthError(f"Can't listen on port {port} ({exc}). Close whatever uses it, "
                        "or register another redirect URI and pass --redirect-uri.") from exc
    try:
        print("Opening your browser to log in to SoundCloud.")
        print(f"If it doesn't open, paste this URL into your browser:\n\n  {auth_url}\n")
        if open_browser:
            webbrowser.open(auth_url)
        if not ctx.done.wait(timeout):
            raise AuthError(f"No login within {timeout // 60} minutes; run auth again.")
    finally:
        for srv in servers:
            srv.shutdown()
            srv.server_close()

    result = ctx.result or {}
    if "error" in result:
        raise AuthError(f"SoundCloud refused the login: "
                        f"{result.get('error_description') or result['error']}")
    if not secrets.compare_digest(result.get("state", ""), state):
        raise AuthError("State mismatch in the redirect; login aborted.")
    if "code" not in result:
        raise AuthError("The redirect had no authorization code.")

    body = token_request({
        "grant_type": "authorization_code",
        "client_id": cid,
        "client_secret": secret,
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
        "code": result["code"],
    })
    return save_token_file(token_path, body)


class UserToken:
    """Access token from the token file, refreshed when it expires."""

    REFRESH_MARGIN = 60  # seconds before expiry to refresh early

    def __init__(self, path):
        self.path = path
        try:
            self.data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise AuthError(f"Can't read {path} ({exc}). Run: python soundcloud_likes.py auth") from exc

    def token(self):
        if time.time() >= self.data.get("expires_at", 0) - self.REFRESH_MARGIN:
            self.refresh()
        return self.data["access_token"]

    def refresh(self):
        if not self.data.get("refresh_token"):
            raise AuthError("No refresh token saved. Run: python soundcloud_likes.py auth")
        cid, secret = client_credentials_from_env()
        print("Refreshing SoundCloud access token ...")
        try:
            body = token_request({
                "grant_type": "refresh_token",
                "client_id": cid,
                "client_secret": secret,
                "refresh_token": self.data["refresh_token"],
            })
        except AuthError as exc:
            raise AuthError(f"{exc}\nThe saved login is no longer valid. "
                            "Run: python soundcloud_likes.py auth") from exc
        self.data = save_token_file(self.path, body, self.data)
        return True


class StaticToken:
    """A token that can't be refreshed (pasted env token or client credentials)."""

    def __init__(self, token):
        self._token = token

    def token(self):
        return self._token

    def refresh(self):
        return False


def fetch_likes(n, auth, profile=None):
    """Return up to n distinct liked tracks (newest first).

    auth is a UserToken or StaticToken; a 401 triggers one refresh and a retry."""

    def get(url, params):
        r = http_get(url, params=params, headers=sc_headers(auth.token()))
        if r.status_code == 401 and auth.refresh():
            r = http_get(url, params=params, headers=sc_headers(auth.token()))
        if r.status_code in (401, 403):
            sys.exit(f"SoundCloud auth failed ({r.status_code}): {r.text[:200]}")
        r.raise_for_status()
        return r

    if profile:
        # /resolve answers with a redirect to the resource, which requests follows.
        user_id = get(f"{SC_API}/resolve", {"url": profile}).json()["id"]
        url = f"{SC_API}/users/{user_id}/likes/tracks"
    else:
        url = f"{SC_API}/me/likes/tracks"

    params = {"limit": min(n, 200), "linked_partitioning": "true", "access": "playable"}
    tracks, seen = [], set()
    while url and len(tracks) < n:
        data = get(url, params).json()
        items = data["collection"] if isinstance(data, dict) else data
        for t in items:
            # Sanity: skip null/deleted entries and duplicates across pages.
            if not t or not t.get("id") or t["id"] in seen:
                continue
            seen.add(t["id"])
            tracks.append(t)
            if len(tracks) >= n:
                break
        url = data.get("next_href") if isinstance(data, dict) else None
        params = None  # next_href already carries its query string
    return tracks


def track_row(t):
    """Flatten a SoundCloud track into our table row."""
    year = t.get("release_year")
    if not year:
        # fall back to upload date, e.g. "2021/03/04 12:00:00 +0000" or ISO
        m = re.match(r"(\d{4})", t.get("created_at") or "")
        year = int(m.group(1)) if m else ""
    download = t.get("download_url") if t.get("downloadable") else ""
    return {
        "sc_id": t["id"],
        "title": (t.get("title") or "").strip(),
        "artist": ((t.get("user") or {}).get("username") or "").strip(),
        "year": year,
        "download_url": download or "",
        "buy_url": t.get("purchase_url") or "",
        "sc_url": t.get("permalink_url") or "",
    }


# --------------------------------------------------------------------------- #
# Deezer
# --------------------------------------------------------------------------- #
_NOISE = re.compile(
    r"[\(\[][^)\]]*(free\s*download|out now|premiere|original mix|extended mix|"
    r"radio edit|official|video|audio|lyrics?|hq|hd|buy|dl)[^)\]]*[\)\]]",
    re.I,
)
_FEAT = re.compile(r"\s*[\(\[]?\b(feat\.?|ft\.?|featuring)\b[^)\]]*[\)\]]?", re.I)


def norm(s):
    s = re.sub(r"[^\w\s]", " ", s.lower())
    return re.sub(r"\s+", " ", s).strip()


def clean_title(s):
    s = _NOISE.sub("", s)
    s = _FEAT.sub("", s)
    return re.sub(r"\s+", " ", s).strip(" -–—_")


def candidate_queries(title, uploader):
    """Yield (artist, track) guesses. SoundCloud titles are often 'Artist - Track'."""
    title = title.strip()
    cands = []
    m = re.match(r"^(.+?)\s+[-–—]\s+(.+)$", title)
    if m:
        cands.append((m.group(1).strip(), clean_title(m.group(2))))
    cands.append((uploader, clean_title(title)))
    cands.append((None, clean_title(title)))  # last resort: title only
    seen, out = set(), []
    for c in cands:
        if c[1] and c not in seen:
            seen.add(c)
            out.append(c)
    return out


def score(sc_artist, sc_title, hit):
    """0..1 similarity between the SoundCloud entry and a Deezer hit."""
    want = norm(clean_title(sc_title))
    got = norm(clean_title(hit["title"]))
    title_sim = difflib.SequenceMatcher(None, want, got).ratio()
    # artist may be in the SC title ("Artist - Track") or the uploader name
    hay = norm(sc_artist + " " + sc_title)
    art = norm(hit["artist"]["name"])
    artist_ok = art and (art in hay or difflib.SequenceMatcher(None, art, norm(sc_artist)).ratio() > 0.8)
    # if the SC title contains "Artist - Track", compare only the track part
    if " - " in sc_title:
        tail = norm(clean_title(sc_title.split(" - ", 1)[1]))
        title_sim = max(title_sim, difflib.SequenceMatcher(None, tail, got).ratio())
    return title_sim * (1.0 if artist_ok else 0.75)


def deezer_lookup(row, min_score, delay):
    """Return a dict of deezer_* fields. Never raises."""
    best, best_score = None, 0.0
    try:
        for artist, track in candidate_queries(row["title"], row["artist"]):
            q = f'track:"{track}"' + (f' artist:"{artist}"' if artist else "")
            time.sleep(delay)  # Deezer limit: 50 requests / 5 s
            r = http_get(DEEZER_SEARCH, params={"q": q, "limit": 10})
            r.raise_for_status()
            payload = r.json()
            if "error" in payload:
                raise RuntimeError(str(payload["error"]))
            for hit in payload.get("data", []):
                s = score(row["artist"], row["title"], hit)
                if s > best_score:
                    best, best_score = hit, s
            if best_score >= 0.9:  # confident enough, stop issuing queries
                break
    except Exception as exc:  # network / API failure: record as retryable
        print(f"  Deezer error for '{row['title']}': {exc}", file=sys.stderr)
        return {"deezer_status": ERROR}

    if best and best_score >= min_score:
        return {
            "deezer_status": FOUND,
            "deezer_id": best["id"],
            "deezer_artist": best["artist"]["name"],
            "deezer_title": best["title"],
            "deezer_url": best["link"],
            "match_score": round(best_score, 3),
        }
    return {"deezer_status": NOT_FOUND, "match_score": round(best_score, 3)}


# --------------------------------------------------------------------------- #
# Cache + output
# --------------------------------------------------------------------------- #
def load_cache(path):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            backup = path.with_suffix(".corrupt")
            path.rename(backup)
            print(f"Cache was corrupt; moved to {backup}", file=sys.stderr)
    return {}


def save_cache(path, cache):
    tmp = path.with_suffix(".tmp")  # atomic write: never leave a half-written cache
    tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def windows_separators():
    """Return (list separator, decimal symbol) from the Windows region settings.

    Excel splits CSV columns on these settings, e.g. ";" and "," on German
    systems. Elsewhere, or if they can't be read, return ",", "."."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\International") as key:
            delimiter = winreg.QueryValueEx(key, "sList")[0]
            decimal = winreg.QueryValueEx(key, "sDecimal")[0]
    except (ImportError, OSError):
        return ",", "."
    if len(delimiter) != 1:
        delimiter = ","
    return delimiter, decimal


def write_csv(path, rows, delimiter=",", decimal="."):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:  # BOM: Excel-friendly
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore",
                           delimiter=delimiter)
        w.writeheader()
        for row in rows:
            if decimal == "," and row.get("match_score") not in (None, ""):
                row = {**row, "match_score": str(row["match_score"]).replace(".", ",")}
            w.writerow(row)


def html_link(url, label):
    """An <a> tag for a web URL, or "" for anything else."""
    url = str(url or "")
    if not url.lower().startswith(("http://", "https://")):
        return ""
    return (f'<a href="{html.escape(url)}" target="_blank" rel="noopener noreferrer">'
            f'{html.escape(label)}</a>')


def write_html(path, rows):
    """Write the rows as a web page with one column per link."""
    lines = []
    for row in rows:
        # download_url is an API address that needs a token, so a browser can't
        # open it. Link to the track page, which has SoundCloud's download button.
        download = html_link(row.get("sc_url"), "Download") if row.get("download_url") else ""
        cells = [
            html.escape(str(row.get("artist", ""))),
            html.escape(str(row.get("title", ""))),
            html.escape(str(row.get("year", ""))),
            html_link(row.get("sc_url"), "SoundCloud"),
            download,
            html_link(row.get("buy_url"), "Buy"),
            html_link(row.get("deezer_url"), "Deezer"),
        ]
        lines.append("<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>")
    headings = ("Artist", "Title", "Year", "SoundCloud", "Download", "Buy", "Deezer")
    Path(path).write_text(
        '<!doctype html>\n<html lang="en"><head><meta charset="utf-8">\n'
        "<title>SoundCloud likes</title>\n"
        "<style>body{font-family:sans-serif}table{border-collapse:collapse}"
        "th,td{border:1px solid #ccc;padding:4px 10px;text-align:left}</style>\n"
        "</head><body><table>\n"
        "<tr>" + "".join(f"<th>{h}</th>" for h in headings) + "</tr>\n"
        + "\n".join(lines) + "\n</table></body></html>\n",
        encoding="utf-8")


# --------------------------------------------------------------------------- #
def auth_main(argv):
    ap = argparse.ArgumentParser(
        prog="soundcloud_likes.py auth",
        description="Log in to SoundCloud in the browser and save tokens for later runs. "
                    "Needs SOUNDCLOUD_CLIENT_ID and SOUNDCLOUD_CLIENT_SECRET.")
    ap.add_argument("--redirect-uri",
                    default=os.environ.get("SOUNDCLOUD_REDIRECT_URI", DEFAULT_REDIRECT_URI),
                    help="must match the redirect URI registered for your app exactly "
                         f"(default {DEFAULT_REDIRECT_URI}, or $SOUNDCLOUD_REDIRECT_URI)")
    ap.add_argument("--token-file", default=DEFAULT_TOKEN_FILE)
    ap.add_argument("--no-browser", action="store_true", help="only print the login URL")
    args = ap.parse_args(argv)
    try:
        login(Path(args.token_file), args.redirect_uri, open_browser=not args.no_browser)
    except AuthError as exc:
        sys.exit(str(exc))
    print(f"Logged in. Tokens saved to {args.token_file} (keep this file private).")


def pick_auth(args):
    """Choose the token source: pasted env token > saved login > client credentials."""
    token = os.environ.get("SOUNDCLOUD_ACCESS_TOKEN")
    if token:
        return StaticToken(token)
    token_path = Path(args.token_file)
    if token_path.exists() and not args.profile:
        return UserToken(token_path)
    cid, secret = os.environ.get("SOUNDCLOUD_CLIENT_ID"), os.environ.get("SOUNDCLOUD_CLIENT_SECRET")
    if cid and secret and args.profile:
        return StaticToken(get_client_credentials_token(cid, secret))
    if token_path.exists():  # --profile given but no client credentials: use the login
        return UserToken(token_path)
    sys.exit("Not logged in. Run:  python soundcloud_likes.py auth\n"
             "(or set SOUNDCLOUD_ACCESS_TOKEN, or SOUNDCLOUD_CLIENT_ID + "
             "SOUNDCLOUD_CLIENT_SECRET together with --profile <url>).")


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "auth":
        return auth_main(sys.argv[2:])

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-n", type=int, default=50, help="number of most recent likes (default 50)")
    ap.add_argument("--profile", help="SoundCloud profile URL (needed when using client credentials)")
    ap.add_argument("--out", default="likes.csv")
    ap.add_argument("--delimiter",
                    help="CSV column separator, one character "
                         "(default: the Windows list separator, otherwise a comma)")
    ap.add_argument("--cache", default="likes_cache.json")
    ap.add_argument("--token-file", default=DEFAULT_TOKEN_FILE,
                    help=f"saved login from 'auth' (default {DEFAULT_TOKEN_FILE})")
    ap.add_argument("--no-deezer", action="store_true", help="skip the Deezer lookup")
    ap.add_argument("--retry-missing", action="store_true",
                    help="re-search tracks previously marked not_found (errors are always retried)")
    ap.add_argument("--min-score", type=float, default=0.75, help="min match score to accept (0-1)")
    ap.add_argument("--delay", type=float, default=0.15, help="seconds between Deezer requests")
    args = ap.parse_args()

    if args.n < 1:
        sys.exit("-n must be >= 1")
    delimiter, decimal = windows_separators()
    if args.delimiter is not None:
        if len(args.delimiter) != 1 or args.delimiter in '"\r\n':
            sys.exit("--delimiter must be a single character, for example ; or ,")
        delimiter = args.delimiter

    try:
        auth = pick_auth(args)
    except AuthError as exc:
        sys.exit(str(exc))

    cache_path = Path(args.cache)
    cache = load_cache(cache_path)  # {sc_id(str): row incl. deezer_* fields}

    print(f"Fetching last {args.n} likes from SoundCloud ...")
    try:
        tracks = fetch_likes(args.n, auth, args.profile)
    except AuthError as exc:
        sys.exit(str(exc))
    print(f"Got {len(tracks)} tracks.")

    rows, searched = [], 0
    for i, t in enumerate(tracks, 1):
        row = track_row(t)
        key = str(row["sc_id"])
        prev = cache.get(key, {})
        row.update({k: v for k, v in prev.items() if k.startswith("deezer_") or k == "match_score"})

        if not args.no_deezer:
            status = row.get("deezer_status")
            # Sanity checks: never re-search resolved tracks.
            skip = status == FOUND or (status == NOT_FOUND and not args.retry_missing)
            # Guard against a cached 'found' that lacks an id (damaged cache).
            if status == FOUND and not row.get("deezer_id"):
                skip = False
            if not row["title"]:
                row.update(deezer_status=NOT_FOUND)
                skip = True
            if not skip:
                searched += 1
                print(f"[{i}/{len(tracks)}] Deezer: {row['artist']} - {row['title']}")
                row.update(deezer_lookup(row, args.min_score, args.delay))
                cache[key] = row
                save_cache(cache_path, cache)  # persist after each search: safe to Ctrl-C
        cache.setdefault(key, row)
        rows.append(row)

    save_cache(cache_path, cache)
    write_csv(args.out, rows, delimiter, decimal)
    html_path = Path(args.out).with_suffix(".html")
    if html_path == Path(args.out):  # --out likes.html: don't overwrite the CSV
        html_path = Path(args.out + ".html")
    write_html(html_path, rows)

    found = sum(r.get("deezer_status") == FOUND for r in rows)
    print(f"\nWrote {len(rows)} rows to {args.out}")
    print(f"Clickable list: {html_path}")
    if not args.no_deezer:
        print(f"Deezer: {found} found, {searched} newly searched, "
              f"{len(rows) - searched} served from cache/skipped.")


if __name__ == "__main__":
    main()
