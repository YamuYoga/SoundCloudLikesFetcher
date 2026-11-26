# SoundCloud Likes Fetcher

Fetches your last *N* liked tracks from SoundCloud, stores them in a CSV table, and looks each one up on Deezer.

| Column | Meaning |
| --- | --- |
| `sc_id`, `title`, `artist` | SoundCloud track ID, title, uploader name |
| `year` | Release year, or upload year if none is set |
| `download_url` | Only filled when the track is downloadable |
| `buy_url` | The track's purchase link, if any |
| `sc_url` | SoundCloud permalink |
| `deezer_status` | `found`, `not_found` or `error` |
| `deezer_id`, `deezer_artist`, `deezer_title`, `deezer_url` | Best Deezer match |
| `match_score` | Similarity score, 0 to 1 |

## Setup

1. Requires Python 3.8+ and `requests`:

   ```bash
   pip install requests
   ```

2. Get SoundCloud credentials. Register an app at <https://soundcloud.com/you/apps> (you need an account with API access). Then pick one option:

   **A. Your own likes (recommended)**: obtain a user OAuth access token for your account and export it:

   ```bash
   export SOUNDCLOUD_ACCESS_TOKEN="your-user-token"
   ```

   **B. A public profile**: use your app's client ID and secret (client-credentials flow) and pass the profile URL:

   ```bash
   export SOUNDCLOUD_CLIENT_ID="your-client-id"
   export SOUNDCLOUD_CLIENT_SECRET="your-client-secret"
   ```

3. Deezer needs no key or login.

## Usage

```bash
python soundcloud_likes.py -n 50                          # option A
python soundcloud_likes.py -n 50 --profile https://soundcloud.com/<you>   # option B
```

Options:

| Flag | Default | Description |
| --- | --- | --- |
| `-n` | 50 | Number of most recent likes |
| `--profile URL` | none | Profile URL, required for option B |
| `--out` | `likes.csv` | Output CSV |
| `--cache` | `likes_cache.json` | Cache file |
| `--no-deezer` | off | Skip the Deezer lookup |
| `--retry-missing` | off | Search `not_found` tracks again |
| `--min-score` | 0.75 | Minimum match score to accept a Deezer hit |
| `--delay` | 0.15 | Seconds between Deezer requests |

## How repeat runs behave

Results are cached per SoundCloud track ID in `likes_cache.json`:

- Tracks already `found` on Deezer are never searched again.
- `not_found` tracks are skipped unless you pass `--retry-missing`.
- `error` results (network or API failures) are retried on the next run.
- The cache is saved after every search, so you can interrupt and resume.

## Matching

SoundCloud titles are often `Artist - Track`. The script tries that split, then the uploader name plus the title, then the title alone. It strips tags such as "(Free Download)" and "feat. ...", and accepts a Deezer hit only if its score is at least `--min-score`.

## Troubleshooting

- **401/403 from SoundCloud**: the token is invalid or expired. If it persists, change `OAuth` to `Bearer` in `sc_headers()`, as SoundCloud's newer API docs may expect that.
- **`download_url` doesn't download**: SoundCloud may require your token or client ID appended to the URL.
- **Wrong or missing Deezer matches**: lower `--min-score` for more matches (with more false positives), and check `match_score` in the CSV.
