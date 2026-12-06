# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "requests",
#     "beautifulsoup4",
#     "pyyaml",
#     "pillow",
# ]
# ///
"""Scaffold a monthly Bugle edition from input.yaml and TEMPLATE.md.

Usage: uv run scaffold.py [--input input.yaml] [--force]

Each entry in input.yaml is a URL, or a mapping for when a fetch fails:
  - url: https://someone.bandcamp.com/album/thing
    artist: Someone
    release: Thing
    art: https://f4.bcbits.com/img/a123_10.jpg   # optional

Writes src/content/posts/<date>.md, artwork to
src/content/posts/images/<date>/{releases,singles,mixes}/, and the releases
board to src/content/posts/images/<date>/board.jpg (needs an even number of
releases, at least 6).
"""

import argparse
import html
import json
import re
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

import requests
import yaml
from bs4 import BeautifulSoup
from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parent
# input.yaml key -> (image subfolder, template link line that ends its block)
SECTIONS = {
    "releases": ("releases", "Buy it on"),
    "singles": ("singles", "Listen on [SoundCloud]"),
    "mix": ("mixes", "Listen on [Mixcloud]"),
}
TEMPLATE = ROOT / "TEMPLATE.md"
POSTS = ROOT / "src" / "content" / "posts"
BOARD_TEMPLATE = ROOT / "image-templates" / "auto" / "breakcore-bugle-board-template.jpg"
AMEN = ROOT / "image-templates" / "auto" / "amen.jpg"
BOARD_BOX = (1, 483, 2904, 2430)  # white area: left, top, right, bottom (exclusive)
# Identify honestly as a script: Bandcamp serves a bot-check page ("Client
# Challenge") to requests that claim to be a browser but don't look like one.
HEADERS = {"User-Agent": "breakcore-bugle-scaffold/1.0"}
TIMEOUT = 30


@dataclass
class Entry:
    url: str
    artist: str = "ARTIST"
    release: str = "RELEASE"
    art_url: str | None = None
    image: str = "./something.jpg"
    ok: bool = False

    @property
    def platform(self) -> str:
        if is_soundcloud(self.url):
            return "SoundCloud"
        if is_mixcloud(self.url):
            return "Mixcloud"
        return "Bandcamp"


def is_soundcloud(url: str) -> bool:
    host = urlparse(url).hostname or ""
    return host == "soundcloud.com" or host.endswith(".soundcloud.com")


def is_mixcloud(url: str) -> bool:
    host = urlparse(url).hostname or ""
    return host == "mixcloud.com" or host.endswith(".mixcloud.com")


def is_bandcamp(url: str) -> bool:
    return (urlparse(url).hostname or "").endswith("bandcamp.com")


def fetch_bandcamp(entry: Entry) -> None:
    resp = requests.get(entry.url, headers=HEADERS, timeout=TIMEOUT)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    tralbum = soup.find("script", attrs={"data-tralbum": True})
    og_title = soup.find("meta", property="og:title")
    if not tralbum and not og_title:
        title = soup.title.get_text(strip=True) if soup.title else "no title"
        raise RuntimeError(
            f"Bandcamp returned a page without album data ({title!r}), probably a "
            "bot check. Retry later, or set artist/release/art for it in the input file"
        )
    if tralbum:
        data = json.loads(tralbum["data-tralbum"])
        entry.artist = data["artist"]
        entry.release = data["current"]["title"]
    else:
        release, _, artist = html.unescape(og_title["content"]).rpartition(", by ")
        entry.artist, entry.release = artist, release

    og_image = soup.find("meta", property="og:image")
    if og_image:
        entry.art_url = re.sub(r"_\d+\.jpg$", "_10.jpg", og_image["content"])


def fetch_soundcloud(entry: Entry) -> None:
    resp = requests.get(
        "https://soundcloud.com/oembed",
        params={"format": "json", "url": entry.url},
        headers=HEADERS,
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    data = resp.json()
    entry.artist = data["author_name"]
    entry.release = data["title"].removesuffix(f" by {data['author_name']}")
    if data.get("thumbnail_url"):
        entry.art_url = re.sub(r"-t\d+x\d+\.", "-t500x500.", data["thumbnail_url"])


def fetch_mixcloud(entry: Entry) -> None:
    resp = requests.get(
        "https://app.mixcloud.com/oembed/",
        params={"format": "json", "url": entry.url},
        headers=HEADERS,
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    data = resp.json()
    entry.artist = data["author_name"]
    entry.release = data["title"]
    entry.art_url = data.get("image") or data.get("thumbnail_url")


def fetch(item: str | dict) -> Entry:
    """Fetch metadata for a URL, or for a dict with `url` and optional manual
    `artist`, `release` and `art` (image URL) fields. If artist and release are
    both given, nothing is fetched."""
    manual = item if isinstance(item, dict) else {"url": item}
    url = manual["url"]
    entry = Entry(url=url)
    if manual.get("artist") and manual.get("release"):
        entry.artist, entry.release = manual["artist"], manual["release"]
        entry.art_url = manual.get("art")
        entry.ok = True
        return entry
    try:
        if is_soundcloud(url):
            fetch_soundcloud(entry)
        elif is_mixcloud(url):
            fetch_mixcloud(entry)
        elif is_bandcamp(url):
            fetch_bandcamp(entry)
        else:
            raise ValueError("not a Bandcamp, SoundCloud or Mixcloud URL")
        entry.ok = True
    except Exception as e:
        print(f"warning: {url}: {e}", file=sys.stderr)
    # Manual fields override (or fill in for) whatever was fetched.
    entry.artist = manual.get("artist", entry.artist)
    entry.release = manual.get("release", entry.release)
    entry.art_url = manual.get("art", entry.art_url)
    return entry


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def download_art(entry: Entry, dirname: str) -> None:
    """Download artwork into images/<dirname>/ (dirname may contain a subfolder)."""
    if not entry.art_url:
        return
    slug = slugify(f"{entry.artist}-{entry.release}")
    out_dir = POSTS / "images" / dirname
    out_dir.mkdir(parents=True, exist_ok=True)

    existing = [p for p in out_dir.glob(f"{slug}.*") if p.suffix in (".jpg", ".png", ".webp")]
    if existing:
        entry.image = f"./images/{dirname}/{existing[0].name}"
        return

    try:
        resp = requests.get(entry.art_url, headers=HEADERS, timeout=TIMEOUT)
        resp.raise_for_status()
    except Exception as e:
        print(f"warning: artwork for {entry.url}: {e}", file=sys.stderr)
        entry.ok = False
        return
    ctype = resp.headers.get("Content-Type", "")
    ext = "png" if "png" in ctype else "webp" if "webp" in ctype else "jpg"
    (out_dir / f"{slug}.{ext}").write_bytes(resp.content)
    entry.image = f"./images/{dirname}/{slug}.{ext}"


def extract_block(text: str, link_prefix: str, marker: str) -> tuple[str, str]:
    """Return (text with block replaced by marker, block)."""
    pattern = re.compile(
        r"^### (?:ARTIST - RELEASE|RELEASE - ARTIST)\n(?:(?!^### ).)*?^"
        + re.escape(link_prefix)
        + r".*?$",
        re.DOTALL | re.MULTILINE,
    )
    match = pattern.search(text)
    if not match:
        sys.exit(f"error: couldn't find the '{link_prefix}' block in {TEMPLATE}")
    return text[: match.start()] + marker + text[match.end() :], match.group(0)


def fill_block(block: str, entry: Entry) -> str:
    block = block.replace("ARTIST", entry.artist).replace("RELEASE", entry.release)
    block = block.replace("./something.jpg", entry.image)
    block = re.sub(r"\[(Bandcamp|SoundCloud|Mixcloud)\]\(url\)", f"[{entry.platform}]({entry.url})", block)
    return block


def check_board_count(n: int) -> None:
    """Exit unless n releases can be laid out on the board (0 means no board)."""
    if n == 0:
        return
    if n % 2:
        sys.exit(f"error: {n} releases; the board needs an even number")
    left, top, right, bottom = BOARD_BOX
    if 2 * ((right - left) // (n // 2)) >= bottom - top:
        sys.exit(f"error: {n} releases is too few for the board (need at least 6)")


def make_board(entries: list[Entry], out_path: Path) -> None:
    """Fill the board template: half the covers along the top of the white area,
    half along the bottom, amen.jpg stretched into the gap between."""
    left, top, right, bottom = BOARD_BOX
    box_w, box_h = right - left, bottom - top
    per_row = len(entries) // 2
    tile = box_w // per_row
    x0 = left + (box_w - per_row * tile) // 2  # centre the row in the leftover px
    gap = box_h - 2 * tile

    board = Image.open(BOARD_TEMPLATE).convert("RGB")
    for i, entry in enumerate(entries):
        art_path = POSTS / entry.image
        if entry.image.startswith("./images/") and art_path.is_file():
            with Image.open(art_path) as img:
                cover = ImageOps.fit(img.convert("RGB"), (tile, tile), Image.LANCZOS)
        else:
            print(f"warning: no artwork for {entry.url}, using a placeholder on the board",
                  file=sys.stderr)
            cover = Image.new("RGB", (tile, tile), (128, 128, 128))
        row, col = divmod(i, per_row)
        y = top if row == 0 else bottom - tile
        board.paste(cover, (x0 + col * tile, y))

    with Image.open(AMEN) as amen:
        board.paste(amen.convert("RGB").resize((box_w, gap), Image.LANCZOS), (left, top + tile))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    board.save(out_path, quality=92)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--input", type=Path, default=ROOT / "input.yaml")
    parser.add_argument("--force", action="store_true", help="overwrite output if it exists")
    args = parser.parse_args()

    data = yaml.safe_load(args.input.read_text()) or {}
    # YAML parses an unquoted 2026-11-01 as a date; accept strings too.
    published = data.get("date") or date.today()
    if isinstance(published, str):
        published = date.fromisoformat(published)
    month = str(data.get("month") or published.strftime("%B"))
    output = POSTS / f"{published.isoformat()}.md"
    if output.exists() and not args.force:
        sys.exit(f"error: {output} already exists (use --force to overwrite)")
    check_board_count(len(data.get("releases") or []))

    sections = {}
    for key, (subdir, _) in SECTIONS.items():
        urls = data.get(key) or []
        if isinstance(urls, str):  # allow `mix: <url>`
            urls = [urls]
        entries = []
        for item in urls:
            print(f"{key}: {item['url'] if isinstance(item, dict) else item}", file=sys.stderr)
            entry = fetch(item)
            download_art(entry, f"{published.isoformat()}/{subdir}")
            entries.append(entry)
        sections[key] = entries

    text = TEMPLATE.read_text()
    blocks = {}
    for key, (_, link_prefix) in SECTIONS.items():
        text, blocks[key] = extract_block(text, link_prefix, f"@@{key}@@")
    for key, block in blocks.items():
        text = text.replace(
            f"@@{key}@@", "\n\n".join(fill_block(block, e) for e in sections[key])
        )
    text = text.replace("$DATE", published.isoformat()).replace("$MONTH", month)

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(text)

    board = None
    if sections["releases"]:
        board = POSTS / "images" / published.isoformat() / "board.jpg"
        make_board(sections["releases"], board)

    failed = [e.url for es in sections.values() for e in es if not e.ok]
    print(
        f"wrote {output.relative_to(ROOT)}: {len(sections['releases'])} releases, "
        f"{len(sections['singles'])} singles, {len(sections['mix'])} mix",
        file=sys.stderr,
    )
    if board:
        print(f"wrote {board.relative_to(ROOT)}", file=sys.stderr)
    if failed:
        print("needs fixing by hand:", *failed, sep="\n  ", file=sys.stderr)


if __name__ == "__main__":
    main()
