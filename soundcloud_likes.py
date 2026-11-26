#!/usr/bin/env python3
"""Fetch your last N SoundCloud likes and look each one up on Deezer.

Output: a CSV table (default likes.csv) with
    sc_id, title, artist, year, download_url, buy_url, sc_url,
    deezer_status, deezer_id, deezer_artist, deezer_title, deezer_url, match_score

State is kept in a JSON cache (default likes_cache.json) so repeated runs
never re-query tracks that were already resolved.

Auth (SoundCloud):
  Option A (recommended, "my own likes"): export SOUNDCLOUD_ACCESS_TOKEN=<user token>
           -> uses GET /me/likes/tracks
  Option B (public profile): export SOUNDCLOUD_CLIENT_ID / SOUNDCLOUD_CLIENT_SECRET
           and pass --profile https://soundcloud.com/<you>
           -> client-credentials token, /resolve, then /users/{id}/likes/tracks
Deezer search needs no authentication.

Usage:
  python soundcloud_likes.py -n 50
  python soundcloud_likes.py -n 200 --retry-missing
  python soundcloud_likes.py --no-deezer          # SoundCloud table only
"""
from __future__ import annotations

import argparse
import csv
import difflib
import json
import os
import re
import sys
import time
from pathlib import Path

import requests

SC_API = "https://api.soundcloud.com"
SC_TOKEN_URL = "https://secure.soundcloud.com/oauth/token"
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


def fetch_likes(n, token, profile=None):
    """Return up to n distinct liked tracks (newest first)."""
    headers = sc_headers(token)
    if profile:
        r = http_get(f"{SC_API}/resolve", params={"url": profile}, headers=headers)
        r.raise_for_status()
        # /resolve answers with a redirect to the resource, which requests follows.
        user_id = r.json()["id"]
        url = f"{SC_API}/users/{user_id}/likes/tracks"
    else:
        url = f"{SC_API}/me/likes/tracks"

    params = {"limit": min(n, 200), "linked_partitioning": "true", "access": "playable"}
    tracks, seen = [], set()
    while url and len(tracks) < n:
        r = http_get(url, params=params, headers=headers)
        if r.status_code in (401, 403):
            sys.exit(f"SoundCloud auth failed ({r.status_code}): {r.text[:200]}")
        r.raise_for_status()
        data = r.json()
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


def write_csv(path, rows):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:  # BOM: Excel-friendly
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-n", type=int, default=50, help="number of most recent likes (default 50)")
    ap.add_argument("--profile", help="SoundCloud profile URL (needed when using client credentials)")
    ap.add_argument("--out", default="likes.csv")
    ap.add_argument("--cache", default="likes_cache.json")
    ap.add_argument("--no-deezer", action="store_true", help="skip the Deezer lookup")
    ap.add_argument("--retry-missing", action="store_true",
                    help="re-search tracks previously marked not_found (errors are always retried)")
    ap.add_argument("--min-score", type=float, default=0.75, help="min match score to accept (0-1)")
    ap.add_argument("--delay", type=float, default=0.15, help="seconds between Deezer requests")
    args = ap.parse_args()

    if args.n < 1:
        sys.exit("-n must be >= 1")

    token = os.environ.get("SOUNDCLOUD_ACCESS_TOKEN")
    if not token:
        cid, secret = os.environ.get("SOUNDCLOUD_CLIENT_ID"), os.environ.get("SOUNDCLOUD_CLIENT_SECRET")
        if not (cid and secret and args.profile):
            sys.exit("Set SOUNDCLOUD_ACCESS_TOKEN, or SOUNDCLOUD_CLIENT_ID + SOUNDCLOUD_CLIENT_SECRET "
                     "together with --profile <url>.")
        token = get_client_credentials_token(cid, secret)

    cache_path = Path(args.cache)
    cache = load_cache(cache_path)  # {sc_id(str): row incl. deezer_* fields}

    print(f"Fetching last {args.n} likes from SoundCloud ...")
    tracks = fetch_likes(args.n, token, args.profile)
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
    write_csv(args.out, rows)

    found = sum(r.get("deezer_status") == FOUND for r in rows)
    print(f"\nWrote {len(rows)} rows to {args.out}")
    if not args.no_deezer:
        print(f"Deezer: {found} found, {searched} newly searched, "
              f"{len(rows) - searched} served from cache/skipped.")


if __name__ == "__main__":
    main()
