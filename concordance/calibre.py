"""Read book locations from Calibre's metadata.db and extract EPUB spine structure.

Read-only throughout. metadata.db is in WAL mode and is written by a live CWA
process, so we open it with `mode=ro` and never hold a transaction open.
"""

from __future__ import annotations

import html
import posixpath
import re
import sqlite3
import zipfile
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree as ET

from .chapterdetect import chapter_number, toc_targets

_TAG = re.compile(r"(?s)<[^>]+>")
_SCRIPT = re.compile(r"(?s)<(script|style).*?</\1>")
_WS = re.compile(r"\s+")

# Spine items below this length are structural (cover, title page, blank
# separators). They have no audio counterpart and must be excluded before
# chapters are aligned by ordinal position.
MIN_CONTENT_CHARS = 1500

# Roles a narrator never reads aloud. Deliberately excludes the "sometimes
# narrated" set (dedication, epigraph, foreword, preface, acknowledgements,
# afterword): those do appear in recordings, and dropping a narrated item is
# what made the 2026-09-16 classifier experiment produce false positives.
# A table of contents is the important one here. It clears MIN_CONTENT_CHARS
# comfortably (one book's is 2,091 chars of chapter titles), so length alone
# cannot tell it apart from a short chapter, and aligning it against the
# opening minutes of the audio wrecks that group's score.
NEVER_NARRATED_TYPES = frozenset({
    "cover", "titlepage", "title-page", "toc", "copyright-page", "copyright",
    "colophon", "landmarks", "loi", "lot", "index", "backmatter-toc",
})
_EPUB_TYPE = re.compile(rb'epub:type\s*=\s*["\']([^"\']+)["\']')
_HEADING = re.compile(rb"(?is)<h[1-6][^>]*>(.*?)</h[1-6]>")
# Some publishers style headings as paragraphs instead: one book's back matter is
# `<p class="head">INDEX</p>` and so on, with no <hN> and no epub:type, so none
# of it was recognised. Only a paragraph whose class names itself a heading
# counts, so ordinary first paragraphs never do.
_HEAD_PARAGRAPH = re.compile(
    rb"""(?is)<p\b[^>]*\bclass\s*=\s*["'][^"']*\bhead(?:er|ing)?\b[^"']*["'][^>]*>(.*?)</p>""")
# Headings that name a structural page. Kept deliberately small: every entry
# has to be a title no novel would give a real chapter. Publishers mislabel the
# machine-readable role (one book's copyright page declares
# `epub:type="bodymatter chapter"`), so this is the only signal left for it.
NEVER_NARRATED_HEADINGS = frozenset({
    "copyright", "contents", "table of contents", "cover", "title page",
    "also by this author", "about the publisher",
    # Non-fiction back matter. One book declares no role for either,
    # and together they are ~18% of its text (see anchor.build_alignment).
    "bibliography", "image credits",
    # One history book's index has no role either, and it runs
    # on over six more files with no heading at all (see read_spine).
    "index",
    # Another book's back matter (2026-11-25): ~120k chars with no role, which pulled the
    # boundary match off. Acknowledgements are on the list even though a narrator
    # occasionally reads them: they sit among the back matter, and one left
    # narrated keeps everything before it inside the match, because
    # trim_unnarrated_edges trims only the edges.
    "further reading", "list of illustrations", "timeline",
    "acknowledgements", "acknowledgments",
})


def _never_narrated(doc: bytes) -> bool:
    """Whether the document declares a role no narrator reads.

    Only the first few declarations are considered: `epub:type` also appears on
    inline elements deep in real chapters (`noteref`, `pagebreak`), and a
    chapter that happens to cite a footnote must not be mistaken for structure.
    """
    tokens: set[str] = set()
    for match in _EPUB_TYPE.findall(doc[:4096]):
        tokens.update(match.decode("utf-8", "replace").lower().split())
    if tokens & NEVER_NARRATED_TYPES:
        return True
    return _heading(doc) in NEVER_NARRATED_HEADINGS


def _heading(doc: bytes) -> str | None:
    """The document's first heading, whitespace-collapsed and lower-cased.

    An <hN> wins; a heading-styled paragraph is the fallback for books that have none.
    """
    heading = _HEADING.search(doc) or _HEAD_PARAGRAPH.search(doc)
    if heading is None:
        return None
    text = _WS.sub(" ", html.unescape(_TAG.sub("", heading.group(1).decode("utf-8", "replace"))))
    return text.strip().lower()


# A glossary is only skipped before the story starts. Narrators don't read one
# placed there (one series' 1,100-word "<Series> – Glossary" is
# absent from its recording), but fantasy audiobooks do sometimes read a glossary
# at the end, so a trailing one stays narrated. Matched as a word anywhere in the
# heading because series prefix it with their own name.
_GLOSSARY = re.compile(r"\bglossary\b")
# A praise page ("Praise for …", "Advance praise for …") is skipped the same way,
# before the story only. Narrators don't read blurbs, and one book's
# 2,618-char page declares no role. Left narrated, it was the group's first
# narrated item, so its copyright page and table of contents became interior
# items that trim_unnarrated_edges keeps, and ~4,800 chars of front matter were
# crammed into the first three minutes of chapter 1's audio (mean -1.09).
# Anchored to the start of the heading: an opening chapter called "A Hymn of
# Praise" must stay narrated.
_PRAISE = re.compile(r"^(?:advance |early )?praise\b")


def _skip_leading_glossaries(items: list[SpineItem], glossaries: set[int]) -> list[SpineItem]:
    """Mark glossaries and praise pages that come before the first narrated content item as never narrated."""
    out = list(items)
    for pos, item in enumerate(out):
        if item.index in glossaries:
            out[pos] = replace(item, narrated=False)
        elif item.narrated and item.is_content:
            break
    return out


# A cast list before the story marks the end of the front matter. Narrators
# don't read a Dramatis Personae, and the pages ahead of one are front matter
# too. One publisher's books open with a backlist, a contents page, a title page
# and a series blurb, none of them narrated and none with a role or a heading
# this module recognises (headings are `<p class="chapter_prelims">`). The
# blurb is long enough to count as content, so marking only the cast list would
# leave it narrated, and trim_unnarrated_edges would then keep the cast list as
# an interior item: ~1,200 words were crammed into chapter 1's first 200 s
# (mean -3.78). So the cast list and everything before it are never narrated,
# but only when no chapter or prologue comes first, and no item long enough to
# be story: an anthology placed a cast list in front of its last story, after
# seven stories of 14k-59k chars each with headingless files.
MAX_FRONT_MATTER_CHARS = 10_000
_CAST_LIST = re.compile(r"^(?:dramatis personae|cast of characters)\b")
_STORY_START = re.compile(r"^(?:prologue|prolog)\b")


def _skip_before_cast_list(items: list[SpineItem], labels: dict[int, list[str]]) -> list[SpineItem]:
    """Mark a leading cast list, and every item before it, as never narrated.

    `labels` holds each item's heading and table-of-contents labels, lower-cased.
    The search stops at the first item labelled as a chapter or prologue, or
    too long to be front matter, so a cast list placed inside the story is left alone.
    """
    for pos, item in enumerate(items):
        if item.chars >= MAX_FRONT_MATTER_CHARS:
            return items
        texts = labels.get(item.index, [])
        if any(_CAST_LIST.match(t) for t in texts):
            return [replace(it, narrated=False) if p <= pos else it for p, it in enumerate(items)]
        if any(_STORY_START.match(t) or chapter_number(t) is not None for t in texts):
            return items
    return items


def _toc_labels(epub_path: Path) -> dict[str, list[str]]:
    """Table-of-contents labels by target zip path, lower-cased.

    A missing or unreadable table of contents gives no labels rather than an
    error: the labels only ever add a signal.
    """
    out: dict[str, list[str]] = {}
    try:
        targets = toc_targets(epub_path)
    except (zipfile.BadZipFile, ET.ParseError, KeyError, OSError):
        return out
    for path, _fragment, label in targets:
        if label:
            out.setdefault(path, []).append(" ".join(label.split()).lower())
    return out


@dataclass(frozen=True)
class SpineItem:
    index: int          # 1-based position in the spine, matching DocFragment[N]
    href: str
    chars: int
    narrated: bool = True   # False only when the EPUB says the role is never read aloud

    @property
    def is_content(self) -> bool:
        return self.chars >= MIN_CONTENT_CHARS


@dataclass(frozen=True)
class CalibreBook:
    book_id: int
    title: str
    path: Path
    authors: tuple[str, ...] = ()


def load_books(db_path: str, root: str) -> dict[int, CalibreBook]:
    """Map Calibre book id -> book, for every book in the library."""
    uri = f"file:{db_path}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise RuntimeError(f"cannot open Calibre metadata.db at {db_path}: {exc}") from exc
    try:
        rows = conn.execute("SELECT id, title, path FROM books").fetchall()
        author_rows = conn.execute(
            "SELECT l.book, a.name FROM authors a JOIN books_authors_link l ON l.author = a.id"
        ).fetchall()
    finally:
        conn.close()

    authors: dict[int, list[str]] = {}
    for book_id, name in author_rows:
        authors.setdefault(int(book_id), []).append(name or "")

    return {
        int(bid): CalibreBook(
            book_id=int(bid),
            title=title or "",
            path=Path(root) / rel,
            authors=tuple(authors.get(int(bid), ())),
        )
        for bid, title, rel in rows
    }


def koreader_checksum(db_path: str, book_id: int, fmt: str | None) -> str | None:
    """A KOReader partial-MD5 checksum CWA has stored for this book, or None.

    CWA keeps them in `book_format_checksums` (version `koreader` is the content
    hash; `koreader_filename` is a filename-based variant). A KOSync write keyed
    by one resolves to the Calibre book, so CWA mirrors it onto the Kobo bookmark
    and read status; a numeric key doesn't. Every checksum of the book resolves
    to the same book; the open format's newest is preferred.
    """
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        row = conn.execute(
            "SELECT checksum FROM book_format_checksums WHERE book = ? AND version = 'koreader' "
            "ORDER BY upper(format) = upper(?) DESC, created DESC LIMIT 1",
            (book_id, fmt or "kepub"),
        ).fetchone()
    except sqlite3.Error:
        return None  # no checksum table (older CWA): fall back to the numeric key
    finally:
        conn.close()
    return row[0] if row else None


def spine_file(book: CalibreBook, fmt: str | None) -> tuple[str, Path] | None:
    """The (format, file) whose spine positions should be used for this book.

    `fmt` is the format the Kobo has open (from its XPointer); without one,
    KEPUB is assumed (the OPDS download KOReader uses), then EPUB. Spine indices
    are NOT shared between the two: kepubify inserts a title-page dummy at
    spine 1 in some KEPUBs, so an EPUB index is one short of the KEPUB's.
    """
    if not book.path.is_dir():
        return None
    order = [fmt] if fmt else []
    order += [f for f in ("kepub", "epub") if f not in order]
    for ext in order:
        found = sorted(book.path.glob(f"*.{ext}"))
        if found:
            return ext, found[0]
    return None


def find_epub(book: CalibreBook) -> Path | None:
    """Locate the book's EPUB.

    Prefers `.epub` over `.kepub`. Don't use its spine indices for positions the
    Kobo reports: they can differ from the KEPUB's (see `spine_file`).
    """
    if not book.path.is_dir():
        return None
    epubs = sorted(book.path.glob("*.epub"))
    if epubs:
        return epubs[0]
    kepubs = sorted(book.path.glob("*.kepub"))
    return kepubs[0] if kepubs else None


def _visible_chars(raw: bytes) -> int:
    text = raw.decode("utf-8", errors="ignore")
    text = _SCRIPT.sub(" ", text)
    text = html.unescape(_TAG.sub(" ", text))
    return len(_WS.sub(" ", text).strip())


def read_spine(epub_path: Path) -> list[SpineItem]:
    """Return the EPUB spine in reading order, with the visible text length of each item.

    The index is 1-based so it lines up directly with KOReader's `DocFragment[N]`.
    """
    try:
        with zipfile.ZipFile(epub_path) as zf:
            container = ET.fromstring(zf.read("META-INF/container.xml"))
            rootfile = container.find(".//{*}rootfile")
            if rootfile is None:
                raise RuntimeError("container.xml has no rootfile")
            opf_path = rootfile.get("full-path") or ""
            opf = ET.fromstring(zf.read(opf_path))
            base = "/".join(opf_path.split("/")[:-1])

            manifest = {
                item.get("id"): item.get("href")
                for item in opf.findall(".//{*}manifest/{*}item")
            }
            # The EPUB 3 navigation document is structure, never narration, and
            # it is the one item that reliably carries a machine-readable role.
            nav_ids = {
                item.get("id")
                for item in opf.findall(".//{*}manifest/{*}item")
                if "nav" in (item.get("properties") or "").split()
            }
            # EPUB 2 books have no epub:type; the OPF guide is the equivalent.
            guide_hrefs = {
                (ref.get("href") or "").split("#")[0]
                for ref in opf.findall(".//{*}guide/{*}reference")
                if (ref.get("type") or "").lower() in NEVER_NARRATED_TYPES
            }
            items: list[SpineItem] = []
            glossaries: set[int] = set()
            toc = _toc_labels(epub_path)
            labels: dict[int, list[str]] = {}
            # An index split across files names itself only in the first one; the
            # rest have no heading. Without carrying the role over, the last of them
            # stays narrated, trim_unnarrated_edges stops there, and the whole index
            # enters the match (one history book: seven files,
            # ~156k chars, confidence `unusable`). Only an index is carried: a
            # heading-less file after a table of contents is usually chapter 1.
            in_index = False
            for i, ref in enumerate(opf.findall(".//{*}spine/{*}itemref"), start=1):
                href = manifest.get(ref.get("idref"))
                if not href:
                    continue
                name = f"{base}/{href}" if base else href
                try:
                    doc = zf.read(name)
                except KeyError:
                    doc, chars = b"", 0
                else:
                    chars = _visible_chars(doc)
                heading = _heading(doc)
                if heading is not None:
                    in_index = heading == "index"
                labels[i] = ([heading] if heading else []) + toc.get(
                    posixpath.normpath(posixpath.join(base, unquote(href))), [])
                narrated = not (
                    ref.get("linear") == "no"
                    or ref.get("idref") in nav_ids
                    or href.split("#")[0] in guide_hrefs
                    or _never_narrated(doc)
                    or in_index
                )
                if _GLOSSARY.search(heading or "") or _PRAISE.match(heading or ""):
                    glossaries.add(i)
                items.append(SpineItem(index=i, href=href, chars=chars, narrated=narrated))
            return _skip_before_cast_list(_skip_leading_glossaries(items, glossaries), labels)
    except (zipfile.BadZipFile, ET.ParseError, KeyError, OSError) as exc:
        raise RuntimeError(f"cannot read EPUB {epub_path.name}: {exc}") from exc
