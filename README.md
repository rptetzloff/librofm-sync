# librofm-sync

Self-hosted [Libro.fm](https://libro.fm) library downloader, built for
feeding an [Audiobookshelf](https://www.audiobookshelf.org/) library.

Logs in the same way the website does (CSRF token + session cookies), parses
your library page, and downloads anything not already on disk — audio,
cover art, metadata, and PDF extras — into a folder structure you control.

> **⚠️ Vibe-coded disclosure:** this tool was written by Claude (Anthropic's
> AI) in a working session with a human who tested each piece against a real
> Libro.fm account. The parsing logic was verified against real library and
> book-detail pages as of mid-2026, but Libro.fm has **no official API** —
> this works by parsing their website, so a site redesign can break it.
> Failures are designed to be loud rather than silent, but review the code
> and run with `DRY_RUN=true` first. Use at your own risk; this is not
> affiliated with or endorsed by Libro.fm.

## Why this exists

Libro.fm is a great DRM-free audiobook source, but has no API and no
official bulk-download/sync tool. Existing community tools work, but this
one was built for a specific set of wants:

- Real conditional logic in file naming (Libation-style `<if>` templates)
- Metadata + cover art captured alongside the audio
- Credentials kept out of the compose file
- Dry-run before anything touches disk
- Loud, inspectable failures

## Features

- **M4B preferred, MP3 fallback** — downloads the single-file M4B when
  available; otherwise downloads the MP3 zip(s) and extracts the tracks.
- **Conditional naming templates** — Libation-style `<if series->` blocks.
- **Metadata capture** — `metadata.json` per book: title, authors,
  narrators, ISBN, series, publication date, language, genres, publisher,
  description. Parsed from JSON-LD structured data when present, with
  HTML fallbacks.
- **Cover art** — high-res `cover.jpg` from Libro.fm's CDN.
- **PDF extras** downloaded alongside the audio.
- **Idempotent** — a book is skipped if its ISBN appears anywhere under
  the media directory (filename or folder name), so you can reorganize
  freely as long as the ISBN stays in the name.
- **Pagination** — walks `?page=N` until no new books appear.
- **Run-once or daemon** — `SYNC_INTERVAL_HOURS` turns it into a standing
  sync loop, which is the intended Docker mode.
- **Dry run** — preview everything without writing a byte.
- **Interrupted-download safe** — files download to a `.part` temp name
  and are renamed only on completion. Each sync starts by sweeping stale
  `.part` files, and removes any book folder left with no completed audio,
  so a killed download can never be mistaken for a finished book or block
  its own re-download (see limitations: partials are discarded, not
  resumed).

## Quick start — no clone needed

A prebuilt image is published to GitHub Container Registry on every push to
`main`, so you don't need to clone or build anything:

```bash
mkdir librofm-sync && cd librofm-sync

# grab the compose file and env template
curl -O https://raw.githubusercontent.com/rptetzloff/librofm-sync/main/docker-compose.yml
curl -o .env https://raw.githubusercontent.com/rptetzloff/librofm-sync/main/.env.example
nano .env          # set LIBROFM_USERNAME, LIBROFM_PASSWORD, MEDIA_HOST_DIR
chmod 600 .env

# dry run first -- see what it WOULD do
docker compose run --rm -e DRY_RUN=true librofm-sync

# looks right? start the standing sync (daily by default)
docker compose up -d
docker compose logs -f librofm-sync
```

> Note: Docker Compose can't consume a compose file directly from a URL --
> the two `curl` commands above are the minimal local footprint. The build
> itself happens on GitHub's side (see `.github/workflows/docker-publish.yml`),
> so `docker compose up` just pulls `ghcr.io/rptetzloff/librofm-sync:latest`.

## Quick start — clone and build

If you'd rather build from source (or want to modify the script):

```bash
git clone https://github.com/rptetzloff/librofm-sync.git
cd librofm-sync
cp .env.example .env && nano .env && chmod 600 .env
# in docker-compose.yml: comment out `image:`, uncomment `build: .`
docker compose run --rm -e DRY_RUN=true librofm-sync
docker compose up -d --build
```

`MEDIA_HOST_DIR` in `.env` is the host folder where books land (mapped to
`/media` inside the container). Point it at the same folder your
Audiobookshelf library reads. Compose refuses to start with a clear error
if it's unset.

### Useful Docker commands

```bash
docker compose run --rm -e DRY_RUN=true librofm-sync   # one-off dry run
docker compose run --rm librofm-sync                   # one-off real sync
docker compose restart librofm-sync                    # restart the daemon
docker exec -it librofm-sync sh                        # shell into container
docker compose pull && docker compose up -d            # update to newest image
```

## Run without Docker

```bash
pip install -r requirements.txt
export LIBROFM_USERNAME=you@example.com
export LIBROFM_PASSWORD=...
export MEDIA_DIR=/path/to/audiobooks/Books
export DRY_RUN=true        # first time
python librofm_sync.py
```

## Configuration (environment variables)

| Variable | Default | Notes |
|---|---|---|
| `LIBROFM_USERNAME` | *(required)* | Your libro.fm email |
| `LIBROFM_PASSWORD` | *(required)* | Your libro.fm password |
| `MEDIA_DIR` | `/media` | Library root (inside container; host side is `MEDIA_HOST_DIR` in `.env`) |
| `PATH_PATTERN` | *(see below)* | Folder structure + file basename. Supports conditionals. |
| `FORMAT` | `M4B_MP3_FALLBACK` | Or `M4B_ONLY`, `MP3` |
| `SAVE_METADATA` | `true` | Write `metadata.json` per book |
| `DOWNLOAD_COVER` | `true` | Write `cover.jpg` per book |
| `DOWNLOAD_EXTRAS` | `true` | Download PDF extras |
| `SYNC_INTERVAL_HOURS` | unset | Unset/0 = run once and exit; `24` = daily loop |
| `DRY_RUN` | `false` | Log what would happen, write nothing |
| `REFRESH_METADATA` | `false` | Rewrite `metadata.json` (and fetch missing `cover.jpg`) for already-downloaded books, without re-downloading audio. Useful after metadata parser improvements. |

## PATH_PATTERN

The pattern defines the **book folder** and, as its last `/` segment, the
**file basename** (extension added automatically). Default:

```
{author}/<if series->{series}/<-if series><if series_num->{series_num} - <-if series_num>{title} [{isbn}]/<if series_num->{series_num} - <-if series_num>{title}
```

which produces:

```
Andy Weir/The Martian [9780553418026]/The Martian.m4b
Brandon Sanderson/Stormlight Archive/01 - The Way of Kings [9781250301697]/01 - The Way of Kings.m4b
Some Author/Some Series/Companion Novella [9781234567890]/Companion Novella.m4b
```

(standalone book / series book with number / series book without number)

### Tokens

`{author}` (first author) · `{authors}` (all, comma-joined) · `{title}` ·
`{isbn}` · `{series}` · `{series_num}`

Whole series numbers are zero-padded (`1` → `01`) for clean sorting;
decimals (`1.5`) pass through unchanged.

### Conditionals (Libation-style)

```
<if series->  ...content...  <-if series>     included only when {series} is non-empty
<!if series-> ...content...  <-if series>     included only when {series} IS empty
```

Conditionals work on any token name and may be nested. Unknown tokens or
unbalanced blocks fail loudly at startup instead of producing garbage paths.

### Where non-audio files go

`cover.jpg`, `metadata.json`, and PDF extras are written into the book
folder. MP3-fallback books have their tracks extracted into the book folder
with original track names. This matches Audiobookshelf's
one-folder-per-book model, and the ISBN in the folder name keeps the
skip-if-downloaded check working regardless of audio format.

## metadata.json example

```json
{
  "title": "Give and Take",
  "authors": ["Adam Grant"],
  "narrators": ["Brian Keith Lewis"],
  "isbn": "9781101621479",
  "series": "",
  "series_num": "",
  "publication_date": "2013-04-09",
  "language": "en",
  "genres": ["Business", "Self-Improvement", "Nonfiction"],
  "publisher": "Penguin Random House Audio Publishing Group",
  "description": "...",
  "source": "libro.fm"
}
```

Note: Audiobookshelf doesn't read this file natively — it's a durable
sidecar record of what Libro.fm knew about the book. ABS's own Quick Match
can fill its metadata from online providers; `cover.jpg` in the folder IS
picked up by ABS automatically.

## How it works (and how it breaks)

1. Fetches the login page, extracts the Rails CSRF token, POSTs credentials
   to `/user/attempt-login`, and keeps the session cookies.
2. Fetches `/user/library` (paginating via `?page=N`) and parses each
   book's title, authors, ISBN, and download links from the HTML.
3. For new books, fetches the public book detail page for series info and
   metadata (JSON-LD first, labeled-text and link parsing as fallback).
4. Downloads M4B (or MP3 zips), cover, PDFs; writes `metadata.json`.

Because this parses HTML rather than calling an API, **a Libro.fm redesign
can break any of these steps.** When that happens the tool errors loudly
(bad login detection, zero books parsed, missing CSRF token) rather than
silently doing the wrong thing. Fixes will generally mean updating a
selector or regex in `librofm_sync.py` — the file is a single script and
deliberately kept readable.

## Security notes

- Credentials are supplied via environment variables from a `.env` file
  that should be `chmod 600` and is `.gitignore`d — never committed, never
  in the compose file itself.
- Your password is sent only to libro.fm's own login endpoint over HTTPS,
  exactly like the website login form.
- No telemetry, no third-party services, no phoning home.

## Known limitations

- Series parsing is best-effort from the detail page (a `/series/` link
  plus nearby "Book N" text) and was the least-verified piece at time of
  writing — check the first series book that syncs and confirm the folder
  looks right.
- No mid-file resume: an interrupted download is discarded (the `.part`
  temp file is abandoned) and the next run redownloads that book from
  byte zero. Safe, just not bandwidth-efficient — the flip side of the
  interrupted-download safety above.
- Metadata is normally only written when a book is downloaded; use
  `REFRESH_METADATA=true` for a one-off pass that rewrites `metadata.json`
  for everything already on disk (e.g. `docker compose run --rm -e
  REFRESH_METADATA=true librofm-sync`).
- One Libro.fm account per container instance.

## License

MIT. Do whatever you like; no warranty of any kind.