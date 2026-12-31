"""
librofm-sync -- self-hosted Libro.fm library downloader.

Logs into libro.fm with a normal web session (CSRF + cookies), parses the
library page, and downloads anything not already on disk.

Features:
  - M4B preferred, falls back to MP3 zips (extracted) when no M4B exists
  - Configurable folder/file naming via PATH_PATTERN tokens
  - Saves metadata.json (title, authors, narrators, description, isbn, ...)
  - Downloads cover art (cover.jpg) from Libro.fm's CDN
  - Downloads PDF extras
  - Run-once, or loop on an interval (for Docker)

Configuration is via environment variables (see README / compose file):
  LIBROFM_USERNAME     required
  LIBROFM_PASSWORD     required
  MEDIA_DIR            default /media
  PATH_PATTERN         default "{author}/{title} [{isbn}]"
  FORMAT               M4B_MP3_FALLBACK (default) | M4B_ONLY | MP3
  SAVE_METADATA        true (default) | false
  DOWNLOAD_COVER       true (default) | false
  DOWNLOAD_EXTRAS      true (default) | false
  SYNC_INTERVAL_HOURS  unset/0 = run once; N = loop every N hours
  DRY_RUN              false (default) | true
"""

import os
import re
import sys
import html
import json
import time
import zipfile
import tempfile
from pathlib import Path

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://libro.fm"
LOGIN_PAGE_URL = f"{BASE_URL}/login"
LOGIN_POST_URL = f"{BASE_URL}/user/attempt-login"
LIBRARY_URL = f"{BASE_URL}/user/library"

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")


# ----------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------

def env_bool(name, default):
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


class Config:
    def __init__(self):
        self.username = os.environ.get("LIBROFM_USERNAME")
        self.password = os.environ.get("LIBROFM_PASSWORD")
        self.media_dir = Path(os.environ.get("MEDIA_DIR", "/media"))
        # PATH_PATTERN defines the full path: book FOLDER plus FILE BASENAME
        # as the last /-separated segment. Supports Libation-style conditionals:
        #   <if series->...<-if series>     included only when series exists
        #   <!if series->...<-if series>    included only when series does NOT exist
        # Conditionals work on any token: series, series_num, author, etc.
        # Tokens: {author} {authors} {title} {isbn} {series} {series_num}
        self.path_pattern = os.environ.get(
            "PATH_PATTERN",
            "{author}/"
            "<if series->{series}/<-if series>"
            "<if series_num->{series_num} - <-if series_num>{title} [{isbn}]/"
            "<if series_num->{series_num} - <-if series_num>{title}"
        )
        self.format = os.environ.get("FORMAT", "M4B_MP3_FALLBACK").upper()
        self.save_metadata = env_bool("SAVE_METADATA", True)
        self.download_cover = env_bool("DOWNLOAD_COVER", True)
        self.download_extras = env_bool("DOWNLOAD_EXTRAS", True)
        self.sync_interval_hours = float(os.environ.get("SYNC_INTERVAL_HOURS", "0") or 0)
        self.dry_run = env_bool("DRY_RUN", False)
        # When true, already-downloaded books get their metadata.json
        # rewritten (and cover.jpg fetched if missing) without re-downloading
        # audio. Useful after metadata parser fixes.
        self.refresh_metadata = env_bool("REFRESH_METADATA", False)

        if not self.username or not self.password:
            sys.exit("ERROR: LIBROFM_USERNAME and LIBROFM_PASSWORD must be set.")
        if self.format not in ("M4B_MP3_FALLBACK", "M4B_ONLY", "MP3"):
            sys.exit(f"ERROR: FORMAT must be M4B_MP3_FALLBACK, M4B_ONLY, or MP3 (got {self.format})")


# ----------------------------------------------------------------------
# Session / parsing
# ----------------------------------------------------------------------

def login(cfg):
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})
    resp = session.get(LOGIN_PAGE_URL)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    token_input = soup.find("input", {"name": "authenticity_token"})
    if not token_input or not token_input.get("value"):
        raise RuntimeError("Could not find authenticity_token on login page "
                           "(page structure may have changed).")
    payload = {
        "authenticity_token": token_input["value"],
        "email": cfg.username,
        "password": cfg.password,
        "commit": "Log in",
    }
    resp = session.post(LOGIN_POST_URL, data=payload)
    resp.raise_for_status()
    # Verify we're actually logged in
    check = session.get(LIBRARY_URL)
    if "Please log in" in check.text:
        raise RuntimeError("Login appears to have failed (library page still asks to log in). "
                           "Check credentials.")
    return session, check.text


def parse_library(library_html):
    """Parse the library page HTML into a list of book dicts."""
    soup = BeautifulSoup(library_html, "html.parser")
    books = []
    for item in soup.find_all("section", class_="account-list-item"):
        title_tag = item.find("h3")
        if not title_tag:
            continue
        title = html.unescape(title_tag.get_text(strip=True))

        # Detail page link (for metadata) and cover image
        detail_href = None
        book_link = item.find("a", class_="book", href=True)
        if book_link:
            detail_href = book_link["href"]

        # Authors from cover alt text: "View audiobook of {title} by {authors}"
        img = item.find("img", class_="book-cover")
        authors = []
        cover_src = None
        if img:
            if img.get("alt"):
                alt = html.unescape(img["alt"])
                m = re.search(r"\bby\s+(.+)$", alt)
                if m:
                    raw = m.group(1).strip()
                    authors = [a.strip() for a in re.split(r",|\s+&\s+", raw) if a.strip()]
            if img.get("src"):
                cover_src = img["src"]

        pane = item.find("div", class_="dropdown-pane")
        isbn = None
        m4b_url = None
        zip_urls = []
        pdf_urls = []
        if pane:
            for a in pane.find_all("a", href=True):
                href = html.unescape(a["href"])
                m = re.search(r"/user/library/(\d+)/download", href)
                if m:
                    isbn = m.group(1)
                if "file_type=m4b" in href:
                    m4b_url = href
                elif "file_type=zip" in href:
                    zip_urls.append(href)
                elif "file_type=extra" in href:
                    pdf_urls.append(href)

        if not isbn:
            continue

        books.append({
            "title": title,
            "authors": authors or ["Unknown Author"],
            "isbn": isbn,
            "detail_href": detail_href,
            "cover_src": cover_src,
            "m4b_url": m4b_url,
            "zip_urls": zip_urls,
            "pdf_urls": pdf_urls,
        })
    return books


def fetch_all_library(session, first_page_html):
    """Fetch every page of the library (?page=N) until a page yields no new
    books. Page 1 is passed in (already fetched during login verification)."""
    all_books = []
    seen_isbns = set()

    def add(books):
        added = 0
        for b in books:
            if b["isbn"] not in seen_isbns:
                seen_isbns.add(b["isbn"])
                all_books.append(b)
                added += 1
        return added

    add(parse_library(first_page_html))

    page = 2
    MAX_PAGES = 100  # safety valve
    while page <= MAX_PAGES:
        resp = session.get(LIBRARY_URL, params={"page": page}, timeout=30)
        if resp.status_code != 200:
            break
        books = parse_library(resp.text)
        if not books or add(books) == 0:
            # empty page, or same books repeated (site ignoring ?page=N)
            break
        page += 1

    return all_books


def _parse_json_ld(soup, meta):
    """Extract schema.org Audiobook/Book structured data if present.
    This is the most stable metadata source when available."""
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        # May be a single object or a list of objects
        candidates = data if isinstance(data, list) else [data]
        for obj in candidates:
            if not isinstance(obj, dict):
                continue
            obj_type = obj.get("@type", "")
            types = obj_type if isinstance(obj_type, list) else [obj_type]
            if not any(t in ("Audiobook", "Book", "Product") for t in types):
                continue

            def names(val):
                """Normalize a person/thing field to a list of name strings."""
                if not val:
                    return []
                items = val if isinstance(val, list) else [val]
                out = []
                for it in items:
                    if isinstance(it, dict) and it.get("name"):
                        out.append(it["name"])
                    elif isinstance(it, str):
                        out.append(it)
                return out

            if obj.get("datePublished"):
                meta.setdefault("publication_date", str(obj["datePublished"]))
            if obj.get("inLanguage"):
                lang = obj["inLanguage"]
                meta.setdefault("language", lang.get("name") if isinstance(lang, dict) else str(lang))
            if obj.get("genre"):
                g = obj["genre"]
                meta.setdefault("genres", g if isinstance(g, list) else [g])
            if obj.get("description"):
                meta.setdefault("description", html.unescape(str(obj["description"])).strip())
            if names(obj.get("readBy")):
                meta.setdefault("narrators", names(obj["readBy"]))
            if names(obj.get("author")):
                meta.setdefault("authors", names(obj["author"]))
            if obj.get("publisher"):
                meta.setdefault("publisher", names(obj["publisher"])[0]
                                if names(obj["publisher"]) else str(obj["publisher"]))
            if obj.get("isbn"):
                meta.setdefault("isbn_from_page", str(obj["isbn"]))
    return meta


def _parse_labeled_fields(soup, meta):
    """Fallback: scan for 'Label: value' style fields in the page text/DOM.
    Handles both 'Label: value' inline text and label-element/value-element pairs."""
    LABELS = {
        "publication date": "publication_date",
        "published": "publication_date",
        "release date": "publication_date",
        "language": "language",
        "publisher": "publisher",
    }
    text = soup.get_text("\n", strip=True)
    for label, key in LABELS.items():
        if key in meta:
            continue
        m = re.search(rf"{label}\s*:?\s*\n?\s*([^\n]+)", text, re.IGNORECASE)
        if m:
            val = m.group(1).strip()
            if val and len(val) < 100:  # sanity: don't capture a paragraph
                meta[key] = val

    # Genres: Libro.fm links genres to /genres/{slug}. Only used as a
    # fallback when JSON-LD didn't provide genres, and only from links
    # outside the site navigation/footer (which contain the full site-wide
    # genre menu on every page).
    if "genres" not in meta:
        def in_site_chrome(el):
            """True only for confirmed site chrome: <nav>/<footer> elements,
            ids starting with 'navigation', or off-canvas flyout panels.
            NOTE: exact class-token match on 'off-canvas' is essential --
            Libro.fm wraps the ENTIRE page body in class='off-canvas-content',
            so a substring match excludes everything on the page."""
            for parent in el.parents:
                if parent.name in ("nav", "footer"):
                    return True
                pid = parent.get("id") or ""
                classes = parent.get("class") or []
                if pid.startswith("navigation") or "off-canvas" in classes:
                    return True
            return False

        genres = []
        for a in soup.find_all("a", href=re.compile(r"/genres/")):
            if in_site_chrome(a):
                continue  # site-wide genre menu, not this book's genres
            g = html.unescape(a.get_text(" ", strip=True))
            # Strip screen-reader/emoji annotations like "(Emoji: 📖 )"
            g = re.sub(r"\s*\(Emoji:.*?\)\s*", "", g).strip()
            if g:
                genres.append(g)
        genres = list(dict.fromkeys(genres))
        if genres:
            meta["genres"] = genres
    return meta


def fetch_detail_metadata(session, book):
    """Fetch the public book detail page and pull richer metadata.
    Best-effort: returns {} on any failure."""
    if not book.get("detail_href"):
        return {}
    try:
        url = BASE_URL + book["detail_href"] if book["detail_href"].startswith("/") else book["detail_href"]
        resp = session.get(url, timeout=30)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        meta = {}

        # Structured data first (most reliable), then labeled-field fallback
        _parse_json_ld(soup, meta)
        _parse_labeled_fields(soup, meta)

        desc_tag = soup.find("meta", {"property": "og:description"}) or \
                   soup.find("meta", {"name": "description"})
        if desc_tag and desc_tag.get("content"):
            meta.setdefault("description", html.unescape(desc_tag["content"]).strip())

        og_image = soup.find("meta", {"property": "og:image"})
        if og_image and og_image.get("content"):
            meta["cover_url"] = og_image["content"]

        # Narrators: the detail page typically lists them as links to /narrators/...
        if "narrators" not in meta:
            narrators = [html.unescape(a.get_text(strip=True))
                         for a in soup.find_all("a", href=re.compile(r"/narrators?/"))]
            if narrators:
                meta["narrators"] = sorted(set(narrators))

        # Authors from detail page links (more reliable than alt-text parsing)
        if "authors" not in meta:
            authors = [html.unescape(a.get_text(strip=True))
                       for a in soup.find_all("a", href=re.compile(r"/authors?/"))]
            if authors:
                meta["authors"] = list(dict.fromkeys(authors))  # dedupe, keep order

        # Series: best-effort. Detail pages for series books typically link
        # to /series/{slug} and often show "Book N" nearby.
        series_link = soup.find("a", href=re.compile(r"/series/"))
        if series_link:
            series_name = html.unescape(series_link.get_text(strip=True))
            # Strip a trailing "Series" word if present ("Stormlight Archive Series")
            series_name = re.sub(r"\s+Series$", "", series_name, flags=re.IGNORECASE)
            if series_name:
                meta["series"] = series_name
            # Look for "Book N" / "#N" near the series link or anywhere on page
            context = series_link.find_parent() or soup
            m = re.search(r"\bBook\s+(\d+(?:\.\d+)?)\b|#(\d+(?:\.\d+)?)\b",
                          context.get_text(" ", strip=True))
            if m:
                meta["series_num"] = m.group(1) or m.group(2)

        return meta
    except Exception as e:
        print(f"  (metadata fetch failed for {book['title']}: {e})")
        return {}


# ----------------------------------------------------------------------
# Filesystem helpers
# ----------------------------------------------------------------------

def sanitize(name):
    return re.sub(r'[<>:"/\\|?*]', "", name).strip().rstrip(".")


def render_pattern(pattern, tokens):
    """Render a pattern containing {tokens} and Libation-style conditionals:
        <if NAME->content<-if NAME>    kept only if tokens[NAME] is non-empty
        <!if NAME->content<-if NAME>   kept only if tokens[NAME] IS empty
    Conditionals may be nested; innermost blocks are resolved first."""
    IF_RE = re.compile(
        r"<(?P<neg>!?)if (?P<name>\w+)->(?P<body>(?:(?!<!?if \w+->).)*?)<-if (?P=name)>",
        re.DOTALL,
    )

    def resolve(m):
        name, neg, body = m.group("name"), m.group("neg") == "!", m.group("body")
        if name not in tokens:
            sys.exit(f"ERROR: pattern conditional references unknown token '{name}'. "
                     f"Valid tokens: {', '.join(sorted(tokens))}")
        present = bool(str(tokens.get(name, "")).strip())
        return body if (present != neg) else ""

    prev = None
    while prev != pattern:              # keep resolving until stable (handles nesting)
        prev = pattern
        pattern = IF_RE.sub(resolve, pattern)

    if "<if" in pattern or "<-if" in pattern or "<!if" in pattern:
        sys.exit(f"ERROR: unbalanced <if> conditional in pattern: {pattern!r}")

    try:
        return pattern.format(**tokens)
    except KeyError as e:
        sys.exit(f"ERROR: pattern contains unknown token {e}. "
                 f"Valid tokens: {', '.join('{'+t+'}' for t in sorted(tokens))}")


def build_book_paths(cfg, book):
    """Render PATH_PATTERN into (book_folder, file_basename).
    The last /-separated segment of the pattern is the file basename;
    everything before it is the book folder."""
    series_num = book.get("series_num") or ""
    if series_num and re.fullmatch(r"\d+", series_num):
        series_num = f"{int(series_num):02d}"     # zero-pad whole numbers

    tokens = {
        "author": sanitize(book["authors"][0]),
        "authors": sanitize(", ".join(book["authors"])),
        "title": sanitize(book["title"]),
        "isbn": book["isbn"],
        "series": sanitize(book.get("series", "")),
        "series_num": series_num,
    }
    rel = render_pattern(cfg.path_pattern, tokens)
    rel = re.sub(r"\s{2,}", " ", rel).strip("/")   # tidy doubled spaces / slashes

    parts = [p.strip() for p in rel.split("/") if p.strip()]
    if len(parts) < 2:
        sys.exit(f"ERROR: PATH_PATTERN must contain at least folder/filename "
                 f"(rendered to {rel!r})")
    folder = cfg.media_dir.joinpath(*parts[:-1])
    basename = parts[-1]
    return folder, basename


def already_downloaded(cfg, isbn):
    if not cfg.media_dir.exists():
        return False
    for _ in cfg.media_dir.rglob(f"*{isbn}*"):
        return True
    return False


def download_file(session, url, dest_path, label=None):
    full_url = BASE_URL + url if url.startswith("/") else url
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")
    with session.get(full_url, stream=True, timeout=60) as r:
        r.raise_for_status()
        total = int(r.headers.get("content-length", 0))
        done = 0
        with open(tmp_path, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                f.write(chunk)
                done += len(chunk)
                if total:
                    print(f"\r  {label or dest_path.name}: {done / total * 100:5.1f}%",
                          end="", flush=True)
        print()
    tmp_path.rename(dest_path)


def download_and_extract_zip(session, zip_url, book_dir, label):
    """Download an MP3 zip to a temp file and extract audio files into book_dir."""
    book_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        download_file(session, zip_url, tmp_path, label=label)
        with zipfile.ZipFile(tmp_path) as zf:
            for member in zf.namelist():
                # flatten: ignore any internal folder structure, keep filenames
                name = Path(member).name
                if not name:
                    continue
                target = book_dir / sanitize(name)
                with zf.open(member) as src, open(target, "wb") as dst:
                    dst.write(src.read())
    finally:
        tmp_path.unlink(missing_ok=True)


# ----------------------------------------------------------------------
# Sync
# ----------------------------------------------------------------------

def build_metadata(book, detail_meta):
    return {
        "title": book["title"],
        "authors": detail_meta.get("authors", book["authors"]),
        "narrators": detail_meta.get("narrators", []),
        "isbn": book["isbn"],
        "series": book.get("series", ""),
        "series_num": book.get("series_num", ""),
        "publication_date": detail_meta.get("publication_date", ""),
        "language": detail_meta.get("language", ""),
        "genres": detail_meta.get("genres", []),
        "publisher": detail_meta.get("publisher", ""),
        "description": detail_meta.get("description", ""),
        "source": "libro.fm",
    }


def find_existing_book_dir(cfg, isbn):
    """Locate the folder of an already-downloaded book by ISBN."""
    for path in cfg.media_dir.rglob(f"*{isbn}*"):
        return path if path.is_dir() else path.parent
    return None


def refresh_book_metadata(cfg, session, book):
    """Re-fetch and rewrite metadata.json (and cover.jpg if missing) for a
    book that's already on disk, without touching the audio."""
    book_dir = find_existing_book_dir(cfg, book["isbn"])
    if not book_dir:
        return
    detail_meta = fetch_detail_metadata(session, book)
    if detail_meta.get("series"):
        book["series"] = detail_meta["series"]
    if detail_meta.get("series_num"):
        book["series_num"] = detail_meta["series_num"]

    if cfg.dry_run:
        print(f"[DRY RUN] Would refresh metadata for '{book['title']}' in {book_dir}")
        return

    if cfg.save_metadata:
        with open(book_dir / "metadata.json", "w", encoding="utf-8") as f:
            json.dump(build_metadata(book, detail_meta), f, indent=2, ensure_ascii=False)
        print(f"Refreshed metadata: {book['title']}")

    if cfg.download_cover and not (book_dir / "cover.jpg").exists():
        cover_url = detail_meta.get("cover_url")
        if not cover_url and book.get("cover_src"):
            src = book["cover_src"]
            if src.startswith("//"):
                src = "https:" + src
            cover_url = re.sub(r"_140(\.\w+)$", r"_1120\1", src)
        if cover_url:
            try:
                download_file(session, cover_url, book_dir / "cover.jpg", label="cover")
            except Exception as e:
                print(f"  (cover download failed: {e})")


def sync_book(cfg, session, book):
    # Fetch detail-page metadata FIRST -- series info can change the folder path
    detail_meta = {}
    needs_detail = (cfg.save_metadata or cfg.download_cover or
                    "series" in cfg.path_pattern)
    if needs_detail:
        detail_meta = fetch_detail_metadata(session, book)
        if detail_meta.get("authors"):
            book["authors"] = detail_meta["authors"]
        if detail_meta.get("series"):
            book["series"] = detail_meta["series"]
        if detail_meta.get("series_num"):
            book["series_num"] = detail_meta["series_num"]

    book_dir, basename = build_book_paths(cfg, book)
    isbn = book["isbn"]

    wants_m4b = cfg.format in ("M4B_MP3_FALLBACK", "M4B_ONLY")
    use_m4b = wants_m4b and book["m4b_url"]
    use_zip = (cfg.format == "MP3" and book["zip_urls"]) or \
              (cfg.format == "M4B_MP3_FALLBACK" and not book["m4b_url"] and book["zip_urls"])

    if not use_m4b and not use_zip:
        print(f"WARNING: no acceptable format for '{book['title']}' "
              f"(FORMAT={cfg.format}, m4b={'yes' if book['m4b_url'] else 'no'}, "
              f"zips={len(book['zip_urls'])}) -- skipping")
        return False

    if cfg.dry_run:
        fmt = "m4b" if use_m4b else f"{len(book['zip_urls'])} mp3 zip(s)"
        print(f"[DRY RUN] Would download '{book['title']}' as {fmt} -> {book_dir}")
        return False

    print(f"Downloading: {book['title']} by {', '.join(book['authors'])}")

    if use_m4b:
        dest = book_dir / f"{basename}.m4b"
        download_file(session, book["m4b_url"], dest)
    else:
        for i, zip_url in enumerate(book["zip_urls"], start=1):
            download_and_extract_zip(session, zip_url, book_dir,
                                     label=f"zip {i}/{len(book['zip_urls'])}")

    # PDF extras
    if cfg.download_extras:
        for i, pdf_url in enumerate(book["pdf_urls"], start=1):
            pdf_dest = book_dir / f"{basename} - extra{i}.pdf"
            download_file(session, pdf_url, pdf_dest, label="pdf extra")

    if cfg.download_cover:
        cover_url = detail_meta.get("cover_url")
        if not cover_url and book.get("cover_src"):
            src = book["cover_src"]
            if src.startswith("//"):
                src = "https:" + src
            # library page uses _140 thumbnails; request the large version
            cover_url = re.sub(r"_140(\.\w+)$", r"_1120\1", src)
        if cover_url:
            try:
                download_file(session, cover_url, book_dir / "cover.jpg", label="cover")
            except Exception as e:
                print(f"  (cover download failed: {e})")

    if cfg.save_metadata:
        with open(book_dir / "metadata.json", "w", encoding="utf-8") as f:
            json.dump(build_metadata(book, detail_meta), f, indent=2, ensure_ascii=False)

    return True


AUDIO_EXTS = {".m4b", ".mp3", ".m4a"}


def clean_stale_parts(cfg):
    """Delete leftover .part files from interrupted downloads, AND remove the
    book folder itself if the failure left it with no completed audio.
    Both matter: with the folder-per-book pattern the ISBN lives in the
    FOLDER name, so an empty husk folder would satisfy already_downloaded()
    and silently block that book's re-download forever."""
    if not cfg.media_dir.exists():
        return
    for part in cfg.media_dir.rglob("*.part"):
        folder = part.parent
        has_audio = any(p.suffix.lower() in AUDIO_EXTS
                        for p in folder.iterdir() if p != part)
        if cfg.dry_run:
            print(f"[DRY RUN] Would delete stale partial: {part}")
            if not has_audio:
                print(f"[DRY RUN] Would remove incomplete book folder: {folder}")
            continue
        try:
            part.unlink()
            print(f"Deleted stale partial: {part}")
        except OSError as e:
            print(f"WARNING: could not delete stale partial {part}: {e}")
            continue
        if not has_audio and folder != cfg.media_dir:
            # Failed download husk: only sidecars (metadata/cover/pdf) remain.
            try:
                for leftover in folder.iterdir():
                    leftover.unlink()
                folder.rmdir()
                print(f"Removed incomplete book folder: {folder}")
                # Tidy the author folder too if this left it empty
                parent = folder.parent
                if parent != cfg.media_dir and not any(parent.iterdir()):
                    parent.rmdir()
            except OSError as e:
                print(f"WARNING: could not remove incomplete folder {folder}: {e}")


def run_sync(cfg):
    clean_stale_parts(cfg)
    print("Logging in to libro.fm ...")
    session, library_html = login(cfg)
    books = fetch_all_library(session, library_html)
    print(f"Found {len(books)} books in library (all pages).\n")
    if not books:
        print("WARNING: no books found. If your library is not empty, the "
              "libro.fm page layout may have changed.")

    new_count = 0
    for book in books:
        if already_downloaded(cfg, book["isbn"]):
            if cfg.refresh_metadata:
                refresh_book_metadata(cfg, session, book)
            else:
                print(f"Skipping (already have): {book['title']}")
            continue
        if sync_book(cfg, session, book):
            new_count += 1

    print(f"\nSync complete. Downloaded {new_count} new book(s).")


def main():
    cfg = Config()
    if cfg.sync_interval_hours > 0:
        print(f"Running in loop mode: every {cfg.sync_interval_hours}h")
        while True:
            try:
                run_sync(cfg)
            except Exception as e:
                print(f"ERROR during sync: {e}")
            time.sleep(cfg.sync_interval_hours * 3600)
    else:
        run_sync(cfg)


if __name__ == "__main__":
    main()