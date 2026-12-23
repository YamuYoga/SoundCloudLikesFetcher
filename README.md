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

1. Requires Python 3.8+ and `requests`. In PowerShell or cmd:

   ```powershell
   pip install requests
   ```

2. Get SoundCloud credentials. Register an app at <https://soundcloud.com/you/apps> (you need an account with API access). In the app settings, add this **redirect URI** exactly:

   ```
   http://localhost:8080/callback
   ```

   The credentials are passed to the script as **environment variables**. These are named settings that live only in the terminal window where you set them, so the secret never ends up in the code or in git. Set them in the same window where you run the script.

   PowerShell:

   ```powershell
   $env:SOUNDCLOUD_CLIENT_ID="your-client-id"
   $env:SOUNDCLOUD_CLIENT_SECRET="your-client-secret"
   ```

   cmd:

   ```bat
   set SOUNDCLOUD_CLIENT_ID=your-client-id
   set SOUNDCLOUD_CLIENT_SECRET=your-client-secret
   ```

   In cmd, don't add quotes, because they would become part of the value.

   Notes on environment variables:
   - They last only for that terminal window. If you close it or open a new one, set them again.
   - A different window or an IDE won't see them.
   - Treat the secret like a password. Don't paste it into chat, commits or screenshots.
   - On macOS/Linux, use `export SOUNDCLOUD_CLIENT_ID="your-client-id"` instead.

3. **Log in once (for your own likes)**:

   ```powershell
   python soundcloud_likes.py auth
   ```

   Your browser opens SoundCloud's login page. After you approve, the script saves your tokens to `soundcloud_token.json` in the current folder. Later runs refresh the access token automatically (it expires after about an hour), so you don't need to log in again unless the saved login stops working. Keep `soundcloud_token.json` private; it's already in `.gitignore`.

   - If port 8080 is taken, register a different redirect URI (for example `http://localhost:8765/callback`) and pass it with `--redirect-uri`, or set `SOUNDCLOUD_REDIRECT_URI`. It must match the registered one exactly.
   - If the browser doesn't open, copy the URL the script prints. Use `--no-browser` to only print it.
   - You can still paste a token in `SOUNDCLOUD_ACCESS_TOKEN` instead; it takes priority over the saved login, but isn't refreshed.

   **Alternative: a public profile without logging in.** With only the client ID and secret set, pass the profile URL when you run the script (client-credentials flow, see Usage).

4. Deezer needs no key or login.

## Usage

In the same terminal where you set the variables (after `auth`):

```powershell
python soundcloud_likes.py -n 50
```

For a public profile without logging in, add the profile URL:

```powershell
python soundcloud_likes.py -n 50 --profile https://soundcloud.com/<you>
```

If `python` isn't found on Windows, try `py soundcloud_likes.py -n 50`.

Two files are written to the current folder:

- `likes.html`: open it in your browser to click the links. Each link has its own column.
- `likes.csv`: the full table for Excel. On Windows it uses your region's list separator (for example `;` on German systems), so Excel splits it into columns when you double-click it. Use `--delimiter` to choose another one.

The `download_url` in the CSV is a SoundCloud API address that needs a login token, so it doesn't work when pasted into a browser. The "Download" link in `likes.html` opens the track's SoundCloud page instead, where you can use the download button.

Options:

| Flag | Default | Description |
| --- | --- | --- |
| `-n` | 50 | Number of most recent likes |
| `--profile URL` | none | Profile URL, for the client-credentials mode |
| `--token-file` | `soundcloud_token.json` | Saved login written by `auth` |
| `--out` | `likes.csv` | Output CSV; the web page gets the same name ending in `.html` |
| `--delimiter` | Windows list separator, else `,` | CSV column separator |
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

- **"The saved login is no longer valid"**: run `python soundcloud_likes.py auth` again. This happens if the refresh token was revoked or already used (each one works only once).
- **401/403 from SoundCloud**: with a pasted `SOUNDCLOUD_ACCESS_TOKEN`, the token is invalid or expired; switch to `auth`. SoundCloud's docs use the `Authorization: OAuth <token>` header, which the script sends.
- **`redirect_uri` mismatch on the login page**: the redirect URI registered for your app must equal the one the script uses, character for character.
- **`download_url` doesn't download**: SoundCloud may require your token or client ID appended to the URL.
- **Wrong or missing Deezer matches**: lower `--min-score` for more matches (with more false positives), and check `match_score` in the CSV.
