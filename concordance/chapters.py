"""Split Audiobookshelf "chapters" that really contain several of the book's chapters,
and rename chapters that are named after the release's files.

Some audiobook releases mark 70-minute slices of the recording as chapters
("Chapter 1" … "Chapter 10") while the book has dozens. This finds the real
chapter starts in the ebook, locates them in the audio, and replaces only the
ABS chapters that contain two or more of them. When every ABS title is the
same apart from a number ("001" … "041"), chapters it leaves alone are renamed
after the ebook chapter whose opening is found at their start, without moving any
boundary (see `chaptertitles`). Meant for ad hoc use, one book at a time:

    concordance-chapters check   <calibre id | title>   # is this book affected? are its marks late?
    concordance-chapters propose <book>                 # find the times; writes nothing
    concordance-chapters apply   <book>                 # back up ABS's list, write the proposal
    concordance-chapters restore <book>                 # put the latest backup back

Times come from the alignment cache where Concordance has already aligned the
chapter (exact, free), otherwise from short alignments of each chapter's opening
words in the aligner container (about a minute of CPU per chapter).
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

from .absclient import AbsClient, Chapter
from .cache import AlignmentCache, manifest_fingerprint
from .anchor import trim_unnarrated_edges
from .calibre import SpineItem, load_books, read_spine, spine_file
from .chapterdetect import (_PART, MIN_CONTENT_CHARS, MIN_GAP_CHARS, ChapterStart, _file_start, book_positions,
                            chapter_number, detect, fragment_offset, load_documents, spine_paths, toc_targets)
from .chapterprobe import estimate, observed_rate
from .chaptertitles import (NAMED_HEADS, candidates, display_title, fill_gaps, is_generic, match_starts,
                            merge_repeats, probe_window, renamed_titles)
from .config import Config, ConfigError, ServiceUnavailable, env_number
from .matching import load_calibre_isbns, match_pairs, normalise_title
from .orchestrate import docker_options, state_dir, with_cpu_shares

MIN_STARTS = 2               # an ABS chapter is split only if it holds at least this many real starts
MIN_RATIO = 1.5              # ...and the book has at least this many real chapters per ABS chapter
MAX_GAP = 3                  # unsplit ABS chapters between split ones are rebuilt too, up to this many
# A chapter this many times the book's median length is a slice whatever the
# book-level ratio says, so it stays eligible after a book has already been split.
LONG_CHAPTER_FACTOR = 3.0
# A chapter mark shorter than this is not worth having: one novel's Part Three
# alternates between the narrator's story and a manuscript inside it and numbers
# each switch, so starts land as little as four seconds apart. This is a
# usability floor, not a correctness guard - `chapterprobe` rejects a start at or
# before the previous one whatever this is set to. Measured in audio seconds
# rather than characters because characters per second varies by book, and it is
# the duration that decides whether a listener can navigate by the mark.
MIN_CHAPTER_SECONDS = env_number("CONCORDANCE_MIN_CHAPTER_SECONDS", 60.0, float)
SNAP_SECONDS = 20.0          # a real start this close to a region's start replaces it
LEAD_SECONDS = 0.5           # chapter marks sit this far before the first spoken word
# Last-ditch collapse of confirmed marks landing almost on top of each other, applied
# when the new chapter list is built. Distinct from MIN_CHAPTER_SECONDS above, which
# decides which detected starts are worth locating in the first place.
MIN_MARK_GAP_SECONDS = 5.0
# A confirmed chapter is not just an answer, it is an anchor: the probe inserts it
# into the known points and every later estimate interpolates from it. One wrong
# accept therefore costs the rest of the run, so confirmations are held to a
# stricter score than CONCORDANCE_MIN_ALIGN_SCORE, which gates writes and can
# afford to be lenient. Measured on one novel: 22 correct confirmations scored -0.01
# to -0.23, while a wrong one scored -0.93, slipped past the -1.0 write gate,
# placed its chapter 85 s early and took about thirty later chapters down with it.
CHAPTER_MIN_SCORE = env_number("CONCORDANCE_CHAPTER_MIN_SCORE", -0.5, float)
OPENING_WORDS = 30
# Rename rounds: each probes one candidate per unmatched ABS chapter, then
# re-estimates from everything confirmed so far.
RENAME_ROUNDS = 3
RECENT_LISTENING = timedelta(hours=24)
# `check` measures this many chapter openings to tell whether the release's marks
# are late. A late mark costs alignment the opening of its chapter; one release's
# marks ran 55-292 s late from its fourth chapter on.
TIMING_SAMPLE = 6
TIMING_MIN_CHAPTER_SECONDS = 180.0   # shorter ABS chapters are credits, not story
# A chapter opening this far before its mark means the marks are late.
LATE_MARK_SECONDS = 20.0
# The measuring window reaches this far before a mark (and a minute past it). It has
# to clear the largest drift seen so far, because the probe rejects a match pinned
# to the window's edge.
TIMING_LOOKBACK_SECONDS = 360.0
TIMING_LOOKAHEAD_SECONDS = 60.0
# Fewer openings heard than this, and none late, says nothing either way.
TIMING_MIN_FOUND = 3


@dataclass
class Book:
    calibre_id: int
    title: str
    item_id: str
    fmt: str
    book_file: Path
    docs: dict
    starts: list[ChapterStart]
    positions: dict[int, int]
    chapters: list[Chapter]
    manifest: list[tuple[str, float]]

    @property
    def duration(self) -> float:
        return sum(d for _, d in self.manifest)

    def pos(self, start: ChapterStart) -> int:
        return self.positions[start.spine] + start.offset


# --- pure planning -------------------------------------------------------------------


def estimate_times(book: Book) -> list[float]:
    """Proportional first guess at each start's time (good to a few minutes)."""
    total = book.positions[-1] or 1
    return [book.pos(s) / total * book.duration for s in book.starts]


def regions(chapters: list[Chapter], times: list[float]) -> list[tuple[int, int]]:
    """Runs of consecutive ABS chapter indexes (0-based, inclusive) that each hold MIN_STARTS+ starts.

    Normally only for books with clearly more real chapters than ABS chapters: a
    start near a boundary can land in the neighbouring chapter, and in a book whose
    chapters already match that would look like a split.

    A chapter far longer than the book's median is exempt from that test. Once a
    book has been split once the ratio falls close to 1, and any chapter whose own
    contents could not be located stays a slice for good - one novel came out of its
    first split with one 21-minute chapter among a 5-minute median, holding five
    real chapters that a later fix could have found. Being several times the median
    is not boundary noise, so the book-level ratio has nothing to say about it.
    """
    if not chapters:
        return []
    lengths = [c.end - c.start for c in chapters]
    median = statistics.median(lengths) if lengths else 0.0
    ratio_ok = len(times) >= MIN_RATIO * len(chapters)
    counts = [sum(c.start <= t < c.end for t in times) for c in chapters]
    out: list[tuple[int, int]] = []
    for i, n in enumerate(counts):
        if n < MIN_STARTS:
            continue
        if not ratio_ok and not (median > 0 and lengths[i] > LONG_CHAPTER_FACTOR * median):
            continue
        # A short run of unsplit chapters between split ones is just as arbitrary
        # (release slices that happened to hold one chapter start); rebuild it too,
        # or its boundaries would cut the real chapters on either side.
        if out and i - out[-1][1] - 1 <= MAX_GAP:
            out[-1] = (out[-1][0], i)
        else:
            out.append((i, i))
    return out


def timing_sample(chapters: list[Chapter], times: list[float], skip: set[int] | None = None,
                  limit: int = TIMING_SAMPLE) -> list[tuple[int, int]]:
    """(ABS chapter index, ebook start index) pairs whose openings `check` measures.

    Each ABS chapter is paired with the ebook start estimated nearest its mark,
    keeping the pairs strictly increasing in the ebook. At most `limit` pairs are
    kept, spread evenly over the book and always including the last: a release
    edited after its chapter table was made drifts further with every edit, so
    the end of the book is where late marks show most.

    Passed over: credits-length chapters; a mark too early in the audio to be late
    (it would also put the opening against the window's start, where the probe
    refuses it); and `skip`, the slices due for splitting. A slice's mark falls
    mid-chapter, so the nearest ebook opening is some minutes before it and would
    read as a late mark. Also passed over: a chapter whose nearest ebook start is
    estimated outside the audio searched for it, such as a release slice that
    continues a long chapter and has no opening of its own.
    """
    if not times:
        return []
    pairs: list[tuple[int, int]] = []
    for i, c in enumerate(chapters):
        if (c.duration < TIMING_MIN_CHAPTER_SECONDS or c.start <= LATE_MARK_SECONDS
                or (skip and i in skip)):
            continue
        k = min(range(len(times)), key=lambda j: abs(times[j] - c.start))
        if not -TIMING_LOOKBACK_SECONDS <= times[k] - c.start <= TIMING_LOOKAHEAD_SECONDS:
            continue
        if pairs and k <= pairs[-1][1]:
            continue
        pairs.append((i, k))
    if len(pairs) <= limit:
        return pairs
    return [pairs[round(j * (len(pairs) - 1) / (limit - 1))] for j in range(limit)]


def timing_window(chapter: Chapter, total: float) -> tuple[float, float]:
    """The audio searched for a chapter's opening when measuring its mark."""
    return (max(0.0, chapter.start - TIMING_LOOKBACK_SECONDS),
            min(total, chapter.start + TIMING_LOOKAHEAD_SECONDS))


@dataclass
class MarkTiming:
    """How a release's chapter marks sit against the narration, from measured openings."""
    offsets: dict[int, float]      # ABS chapter index -> mark minus opening; positive is late
    first_late: int | None         # first chapter whose mark is late, if any
    late_by: float                 # the largest lateness found, 0 when none is late


def mark_timing(chapters: list[Chapter], openings: dict[int, float | None]) -> MarkTiming:
    """Judge the marks from where chapters were heard to open (None: not found)."""
    offsets = {i: chapters[i].start - t for i, t in sorted(openings.items()) if t is not None}
    late = [i for i, offset in offsets.items() if offset > LATE_MARK_SECONDS]
    return MarkTiming(offsets, late[0] if late else None, max((offsets[i] for i in late), default=0.0))


def timing_verdict(chapters: list[Chapter], timing: MarkTiming, sampled: int) -> str:
    """The closing line of `check`'s timing report, for `sampled` chapters listened to."""
    found = len(timing.offsets)
    if timing.first_late is not None:
        return (f"Marks run late, by up to {timing.late_by:.0f} s from {chapters[timing.first_late].title} "
                f"on. Alignment loses the opening of every affected chapter until the marks are "
                f"retimed (a proposal, then `apply`).")
    if not found:
        return "Mark timing couldn't be checked: no chapter opening was found."
    if found < TIMING_MIN_FOUND:
        return (f"Mark timing inconclusive: only {found} of {sampled} openings found, "
                f"too few to tell whether the marks run late.")
    return f"Marks match the narration ({found} of {sampled} openings found)."


def was_note(old: list[Chapter], new: dict) -> str:
    """"   (was <old title>)" for a renamed chapter, "" when nothing changed or it was split.

    A chapter that covers several old ones exactly, as `merge_repeats` makes,
    names the first and last of them: "(was Chapter 1–3)".
    """
    start, end = round(new["start"], 3), round(new["end"], 3)
    covered = [c for c in old if round(c.start, 3) >= start and round(c.end, 3) <= end]
    if not covered or round(covered[0].start, 3) != start or round(covered[-1].end, 3) != end:
        return ""
    if len(covered) == 1:
        return f"   (was {covered[0].title})" if covered[0].title != new["title"] else ""
    first, last = covered[0].title, covered[-1].title
    head, _, tail = last.rpartition(" ")
    shorter = tail if head and first.startswith(head + " ") else last  # "Chapter 1–3", not "Chapter 1–Chapter 3"
    return f"   (was {first}–{shorter})"


def build_chapters(chapters: list[Chapter], spans: list[tuple[int, int]],
                   found: list[tuple[float, str]], carried: dict[int, str] | None = None,
                   renames: dict[int, str] | None = None) -> list[dict]:
    """The new ABS chapter list: untouched chapters as they are, split regions rebuilt.

    `renames` gives new titles for chapters outside the split regions (by index);
    their times are never changed.

    `found` is (time, title) for confirmed real starts. Inside a region, the stretch
    before its first real start keeps the title of the chapter already in progress
    (`carried[region index]`), or the original ABS title.
    """
    out: list[dict] = []
    span_at = {first: (first, last) for first, last in spans}
    i = 0
    while i < len(chapters):
        if i not in span_at:
            c = chapters[i]
            out.append({"title": (renames or {}).get(i, c.title), "start": c.start, "end": c.end})
            i += 1
            continue
        first, last = span_at[i]
        start, end = chapters[first].start, chapters[last].end
        inside = sorted((t, title) for t, title in found if start <= t < end)
        marks: list[tuple[float, str]] = []
        for t, title in inside:
            t = max(start, t - LEAD_SECONDS)
            if marks and t - marks[-1][0] < MIN_MARK_GAP_SECONDS:
                continue
            marks.append((t, title))
        if not marks:
            out.extend({"title": c.title, "start": c.start, "end": c.end} for c in chapters[first:last + 1])
        else:
            if marks[0][0] - start <= SNAP_SECONDS:
                marks[0] = (start, marks[0][1])
            else:
                lead = (carried or {}).get(first) or chapters[first].title
                marks.insert(0, (start, lead))
            for k, (t, title) in enumerate(marks):
                out.append({"title": title, "start": round(t, 3),
                            "end": round(marks[k + 1][0], 3) if k + 1 < len(marks) else end})
        i = last + 1
    return out


# --- loading -------------------------------------------------------------------------


def find_book(cfg: Config, abs_client: AbsClient, query: str) -> Book:
    books = load_books(cfg.calibre_db, cfg.calibre_root)
    pairs, _ = match_pairs(books, abs_client.books(), load_calibre_isbns(cfg.calibre_db))
    if query.isdigit():
        hits = [p for p in pairs if p.calibre.book_id == int(query)]
    else:
        key = normalise_title(query)
        hits = [p for p in pairs if key and key in normalise_title(p.calibre.title)]
    if not hits:
        raise ConfigError(f"no ebook+audiobook pair matches {query!r}")
    if len(hits) > 1:
        names = ", ".join(f"{p.calibre.title} ({p.calibre.book_id})" for p in hits[:8])
        raise ConfigError(f"{query!r} matches several books: {names}. Use the Calibre id.")
    pair = hits[0]
    chosen = spine_file(pair.calibre, None)
    if chosen is None:
        raise ConfigError(f"{pair.calibre.title} has no EPUB or KEPUB")
    fmt, book_file = chosen
    docs = load_documents(book_file)
    item = pair.audiobook.library_item_id
    positions = book_positions(docs)
    manifest = abs_client.audio_manifest(item)
    duration = sum(d for _, d in manifest)
    starts = narrated_starts(detect(book_file, docs), read_spine(book_file))
    return Book(pair.calibre.book_id, pair.calibre.title, item, fmt, book_file, docs,
                drop_crowded(starts, positions, positions[-1], duration),
                positions, abs_client.chapters(item), manifest)


def narrated_starts(starts: list[ChapterStart], spine: list[SpineItem]) -> list[ChapterStart]:
    """Drop starts in spine items the audiobook doesn't narrate.

    Uses the same notion of narrated as the boundary matcher: an item flagged never
    narrated, or anything outside the narrated span `trim_unnarrated_edges` keeps.
    Without this the probe hunted for one book's Further Reading, notes and index
    (11 of 16 targets, ~15 minutes each) in audio that doesn't contain them.
    """
    kept = trim_unnarrated_edges([item for item in spine if item.is_content])
    if not any(item.narrated for item in kept):
        # Same fallback as the matcher: with nothing flagged narrated, keep everything.
        return list(starts)
    first, last = kept[0].index, kept[-1].index
    unnarrated = {item.index for item in spine if not item.narrated}
    return [s for s in starts if first <= s.spine <= last and s.spine not in unnarrated]


def drop_crowded(starts: list[ChapterStart], positions: dict[int, int],
                 total_chars: int, duration: float) -> list[ChapterStart]:
    """Keep the first of any run of starts less than MIN_CHAPTER_SECONDS apart.

    The book's own average characters per second converts the floor, so a densely
    set book and an airy one get the same treatment in the units a listener cares
    about.
    """
    if total_chars <= 0 or duration <= 0:
        return list(starts)
    floor = MIN_CHAPTER_SECONDS * total_chars / duration
    kept: list[ChapterStart] = []
    last: int | None = None
    for start in starts:
        if start.spine not in positions:
            continue
        here = positions[start.spine] + start.offset
        if last is None or here - last >= floor:
            kept.append(start)
            last = here
    return kept


def _fresh_entries(cfg: Config, book: Book) -> list:
    """This book's cache entries that still match the files on disk."""
    abs_root, host_root = cfg.abs_audio_root or ("", "")
    try:
        audio_print = manifest_fingerprint([Path(p.replace(abs_root, host_root, 1)) for p, _ in book.manifest])
    except OSError:
        return []
    out = []
    for entry in AlignmentCache().entries_for(book.calibre_id):
        if entry.key.fmt != book.fmt or entry.key.library_item_id != book.item_id:
            continue
        if entry.is_fresh(book.book_file, audio_print, entry.aligner):
            out.append(entry)
    return out


def cached_times(cfg: Config, book: Book) -> dict[int, float]:
    """Start index -> time, for starts inside a fresh, trusted alignment cache entry."""
    out: dict[int, float] = {}
    for entry in _fresh_entries(cfg, book):
        # The score is checked at the looked-up position, not across the entry.
        # Briefly changed to an entry-wide mean on the theory that a one-sided
        # window at an item's first word was rejecting good answers; measured, it
        # admitted exactly one extra chapter start out of 55 and that one was
        # wrong - it sat in the 150 s at the start of one novel's spine 14 where the
        # text is crammed at four times narration speed. A position gate belongs
        # at the position.
        spines = {item[0]: item[2] for item in entry.items}
        for k, start in enumerate(book.starts):
            if start.spine in spines and start.offset < spines[start.spine]:
                seconds, _ = entry.time_for(start.spine, start.offset)
                score = entry.mean_score(seconds)
                # Same bar as a probe confirmation: a cached time is an anchor too.
                if score is not None and score >= max(cfg.min_align_score, CHAPTER_MIN_SCORE):
                    out[k] = seconds
    return out


def entry_anchors(cfg: Config, book: Book) -> list[tuple[int, float]]:
    """Both ends of every aligned spine item, as (book character, seconds).

    Estimates interpolate the character-to-time rate between anchors, which is
    only valid where the narration runs continuously. Between two spine items it
    often does not: one novel has 416 seconds of part announcement between spine 13
    and spine 14 that carry no book text, and interpolating across it put the
    estimate for the chapter at the start of spine 14 392 seconds early - far
    enough that the search window never contained the answer. Pinning both ends
    of each aligned item keeps every interpolation inside continuous narration.

    An end is offered as an anchor only where the alignment there is trustworthy,
    by the same positional score that decides whether a time may be read out of
    the cache at all. An entry can align well overall and badly in one stretch,
    and its ends are exactly where that happens: one novel's spine 14 opens with 150
    seconds of text crammed at four times narration speed, and its first character
    scores -8.99. `cached_times` refuses to report that position, so offering the
    same position as a measured anchor was the tool disagreeing with itself, and
    it sent the probe hunting for the chapter that starts there in the wrong place.
    """
    floor = max(cfg.min_align_score, CHAPTER_MIN_SCORE)
    out: list[tuple[int, float]] = []
    for entry in _fresh_entries(cfg, book):
        for spine, first, first_t, last, last_t in entry.item_bounds():
            if spine not in book.positions:
                continue
            for offset, seconds in ((first, first_t), (last, last_t)):
                score = entry.mean_score(seconds)
                if score is not None and score >= floor:
                    out.append((book.positions[spine] + offset, seconds))
    return out


def _found_file(book: Book) -> Path:
    return chapter_dir() / f"{book.item_id}-found.json"


def remembered_times(book: Book) -> dict[int, float]:
    """Start index -> time confirmed by an earlier `propose` of the same ebook file."""
    path = _found_file(book)
    if not path.exists():
        return {}
    saved = json.loads(path.read_text())
    stat = book.book_file.stat()
    if saved.get("book_size") != stat.st_size or saved.get("book_mtime") != int(stat.st_mtime):
        return {}
    times = {int(pos): t for pos, t in saved.get("times", {}).items()}
    return {k: times[book.pos(s)] for k, s in enumerate(book.starts) if book.pos(s) in times}


def remember_times(book: Book, found: dict[int, float]) -> None:
    stat = book.book_file.stat()
    path = _found_file(book)
    old = json.loads(path.read_text()).get("times", {}) if path.exists() else {}
    old.update({str(book.pos(book.starts[k])): t for k, t in found.items()})
    path.write_text(json.dumps({"book_size": stat.st_size, "book_mtime": int(stat.st_mtime), "times": old}))


def opening_text(book: Book, start: ChapterStart) -> str:
    return " ".join(book.docs[start.spine].text[start.offset:].split()[:OPENING_WORDS])


def chapter_dir() -> Path:
    path = state_dir() / "chapters"
    path.mkdir(parents=True, exist_ok=True)
    return path


# --- commands ------------------------------------------------------------------------


def _fmt(seconds: float) -> str:
    s = int(round(seconds))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def check(cfg: Config, abs_client: AbsClient, query: str) -> int:
    book = find_book(cfg, abs_client, query)
    times = estimate_times(book)
    sources = {s.source for s in book.starts}
    print(f"{book.title} (Calibre {book.calibre_id}, ABS {book.item_id})")
    print(f"ABS: {len(book.chapters)} chapters over {_fmt(book.duration)}; "
          f"ebook: {len(book.starts)} chapter starts (from {', '.join(sorted(sources))})")
    spans = regions(book.chapters, times)
    split = {i for first, last in spans for i in range(first, last + 1)}
    for i, c in enumerate(book.chapters):
        n = sum(c.start <= t < c.end for t in times)
        flag = "  <- split" if i in split else ""
        print(f"  {c.title[:40]:40} {_fmt(c.start)}–{_fmt(c.end)}  ~{n} real chapter starts{flag}")
    if not spans:
        print(f"Nothing to split: the book needs at least {MIN_RATIO:g}x as many real chapters as ABS "
              f"chapters, with two or more inside one ABS chapter.")
    else:
        print(f"{len(split)} ABS chapters would be split. Estimates are proportional; "
              f"`propose` finds the exact times.")
    ebook_titles = start_titles(book)
    if is_generic([c.title for c in book.chapters], ebook_titles):
        named = sum(1 for t in ebook_titles if t)
        print(f"ABS names are generic: `propose` will try to rename the {len(book.chapters) - len(split)} "
              f"unsplit chapters from the ebook's {named} titled chapters, without moving any boundary.")
    check_timing(cfg, book, times, split)
    return 0


def _lateness(offset: float) -> str:
    if round(offset) == 0:
        return "mark on time"
    return f"mark {abs(offset):.0f} s {'late' if offset > 0 else 'early'}"


def check_timing(cfg: Config, book: Book, times: list[float], split: set[int]) -> None:
    """Listen for a few chapter openings and say whether the marks run late.

    A late mark puts its chapter's opening in the previous alignment window, where
    it matches nothing, so every affected chapter loses its first minutes of sync.
    The fix is to retime the marks before aligning, which this only reports.
    """
    pairs = timing_sample(book.chapters, times, skip=split)
    if not pairs:
        print("Mark timing not checked: no ABS chapter could be paired with an ebook chapter.")
        return
    print(f"\nMark timing: listening for {len(pairs)} chapter openings.", flush=True)
    targets = [{"id": i, "pos": book.pos(book.starts[k]), "text": opening_text(book, book.starts[k]),
                "windows": [list(timing_window(book.chapters[i], book.duration))]}
               for i, k in pairs]
    openings: dict[int, float | None] = {i: None for i, _ in pairs}
    for r in _run_probe(cfg, book, [start_anchor(book)], targets):
        if r.get("status") == "confirmed" and r.get("time") is not None:
            openings[int(r["id"])] = float(r["time"])
    timing = mark_timing(book.chapters, openings)
    for i, t in openings.items():
        c = book.chapters[i]
        heard = (f"opens {_fmt(t):>8}, {_lateness(timing.offsets[i])}" if t is not None
                 else "opening not found")
        print(f"  {c.title[:40]:40} mark {_fmt(c.start):>8}  {heard}")
    print(timing_verdict(book.chapters, timing, len(pairs)))


def _run_probe(cfg: Config, book: Book, anchors: list[tuple[int, float]],
               targets: list[dict]) -> "Iterator[dict]":
    """Run `chapterprobe` in the aligner container; yields one result per target."""
    job = {"manifest": book.manifest, "anchors": sorted(anchors),
           "total_chars": book.positions[-1],
           "min_score": max(cfg.min_align_score, CHAPTER_MIN_SCORE),
           "threads": int(os.environ.get("CONCORDANCE_ALIGNER_THREADS", "0") or 0),
           "targets": targets}
    work = state_dir() / "work" / "chapters"
    work.mkdir(parents=True, exist_ok=True)
    job_file = work / f"{book.item_id}.json"
    job_file.write_text(json.dumps(job))
    cmd = ["docker", *docker_options(cfg, state_dir()), "--entrypoint", "python", cfg.aligner_image,
           "-m", "concordance.chapterprobe", f"/cache/work/chapters/{job_file.name}"]
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
        for line in proc.stdout:
            if line.startswith("{"):
                yield json.loads(line)
        err = proc.stderr.read()
    if proc.returncode != 0:
        raise RuntimeError(f"chapter probe failed (exit {proc.returncode}): {err.strip()[-500:]}")


def _looks_like_heading(text: str) -> str | None:
    """A file's opening block as a title only if it reads like one.

    `_file_start` takes any short first block, which for a file with no heading is
    the opening sentence ("It was a dark and stormy night"). Splitting tolerates
    that, since the mark's time is what matters there; a rename is all title.
    """
    text = " ".join(text.split())
    if not text:
        return None
    if chapter_number(text) is not None or text.isupper():
        return text
    if text.split()[0].lower().strip(".:") in NAMED_HEADS:
        return text
    return None


def start_titles(book: Book) -> list[str | None]:
    """Each start's own title in display style, or None when the ebook gives it none.

    For a start at the top of a file, the TOC label wins over the opening heading:
    some books open each chapter file with "CHAPTER ONE", "·" and a subtitle as
    three separate blocks, so the heading alone is "Chapter One" while the TOC says
    "Chapter One • The Subtitle". Starts found from numbered headings keep
    the heading, since a TOC may only list the parts those chapters sit in. A file
    with neither gets None, never the positional "Chapter N" `detect` invents:
    a position is exactly the kind of number renaming exists to avoid.
    """
    labels: dict[int, str] = {}
    parts: dict[int, str] = {}
    try:
        paths = spine_paths(book.book_file)
        entries: list[tuple[int, str]] = []
        targeted: set[int] = set()
        for path, fragment, label in toc_targets(book.book_file):
            index = paths.get(path)
            if index is None or not label:
                continue
            targeted.add(index)
            if index in labels:
                continue
            # A label counts only for a target at the top of its file. Many exports
            # (InDesign's `#_idParaDest-N`) anchor even those, so resolve the anchor.
            if fragment is None:
                labels[index] = label
            elif index in book.docs:
                offset = fragment_offset(book.docs[index], fragment)
                if offset is not None and offset < MIN_GAP_CHARS:
                    labels[index] = label
            if labels.get(index) == label:
                entries.append((index, label))
        labels, parts = _toc_structure(book, entries, targeted, labels)
    except Exception:  # a malformed TOC only costs the better titles
        labels, parts = {}, {}
    out: list[str | None] = []
    for s in book.starts:
        title: str | None
        if s.source == "heading":
            title = s.title
        elif s.offset < MIN_GAP_CHARS and s.spine in labels:
            title = labels[s.spine]
        elif s.source == "file":
            title = _looks_like_heading(_file_start(s.spine, book.docs[s.spine]).title)
        else:
            title = s.title
        out.append(display_title(title) if title else None)
    # Numbering that restarts in each part ("One" under Part One and again under
    # Part Two) gives the same title twice; the part tells them apart. Named
    # chapters are unique already and keep their names.
    named = [t for t in out if t]
    if len(named) != len(set(named)):
        out = [f"{parts[s.spine]}, {t}"
               if t and s.source != "heading" and s.spine in parts and chapter_number(t) is not None else t
               for s, t in zip(book.starts, out)]
    return out


def _toc_structure(book: Book, entries: list[tuple[int, str]], targeted: set[int],
                   labels: dict[int, str]) -> tuple[dict[int, str], dict[int, str]]:
    """(labels with divider titles carried forward, the TOC part each labelled spine sits in).

    Some books put a chapter's TOC entry on a near-empty divider page (the title
    set as an image) and the narrated text a page or two later, so the start
    found in the text has no label of its own. Carry the divider's label to the
    next start, but never across another TOC entry, never from a part divider
    (the part's first chapter has its own entry), and never before the first
    chapter label, so a cover or title page doesn't name chapter one.
    """
    starts = sorted({s.spine for s in book.starts})
    carried = dict(labels)
    parts: dict[int, str] = {}
    part: str | None = None
    seen_chapter = False
    for index, label in entries:
        if _PART.match(label):
            part = label
            continue
        if part:
            parts[index] = part
        if index in starts:
            seen_chapter = True
            continue
        doc = book.docs.get(index)
        if not seen_chapter or doc is None or len(doc.text.strip()) >= MIN_CONTENT_CHARS:
            continue
        following = next((s for s in starts if s > index), None)
        if following is None or following in carried:
            continue
        if any(index < t <= following for t in targeted):
            continue
        carried[following] = label
        if part:
            parts[following] = part
    return carried, parts


def rename(cfg: Config, book: Book, spans: list[tuple[int, int]], known: dict[int, float],
           anchors: list[tuple[int, float]], rate: float, titles: list[str | None]) -> dict[int, str]:
    """New titles for ABS chapters outside the split regions, by locating ebook
    openings at their starts. Confirmed times are remembered for later runs."""
    in_span = {i for first, last in spans for i in range(first, last + 1)}
    eligible = [i for i in range(len(book.chapters)) if i not in in_span]
    titled = {k for k, t in enumerate(titles) if t}
    known = {k: t for k, t in known.items() if k in titled}
    matched = match_starts(book.chapters, known, set(eligible))
    print(f"Renaming: {len(matched)} of {len(eligible)} ABS chapters matched from known times.", flush=True)
    tried: set[tuple[int, int]] = set()
    attempts: dict[tuple[int, int], tuple[float, float]] = {}
    anchors = sorted(set(anchors))
    for round_no in range(1, RENAME_ROUNDS + 1):
        estimates = [known[k] if k in known
                     else estimate(anchors, book.pos(s), rate=rate, limit=book.duration)[0]
                     for k, s in enumerate(book.starts)]
        pairs = candidates(book.chapters, eligible, estimates, titled, matched, tried)
        if not pairs:
            break
        tried.update(pairs)
        print(f"  round {round_no}: probing {len(pairs)} chapter openings", flush=True)
        targets = []
        for i, k in pairs:
            lo, hi = probe_window(book.chapters[i], book.duration)
            targets.append({"id": f"{i}:{k}", "pos": book.pos(book.starts[k]), "window": [lo, hi],
                            "text": opening_text(book, book.starts[k])})
        confirmed: dict[int, float] = {}
        for r in _run_probe(cfg, book, anchors, targets):
            i, k = (int(x) for x in str(r["id"]).split(":"))
            ok = r.get("status") == "confirmed" and r.get("time") is not None
            if r.get("landed") is not None:
                attempts[(i, k)] = (float(r.get("score", -99.0)), float(r["landed"]))
            if ok:
                confirmed[k] = r["time"]
            print(f"    {book.chapters[i].title[:24]:24} {'=' if ok else '?'} {titles[k][:40]:40} "
                  f"score {r.get('score', 0):6.2f}  ({r.get('seconds', 0)} s)", flush=True)
        if not confirmed:
            continue
        known.update(confirmed)
        anchors = sorted(set(anchors) | {(book.pos(book.starts[k]), t) for k, t in confirmed.items()})
        matched = match_starts(book.chapters, known, set(eligible))
        # Only times that ended up matched are trusted enough to keep as anchors
        # for later runs; a confirmation that matched nothing stays out.
        remember_times(book, {k: known[k] for k in matched.values() if k in confirmed})
    named = {i: titles[k] for i, k in matched.items() if titles[k]}
    filled = fill_gaps(book.chapters, set(eligible), matched, titles, attempts)
    for i, title in sorted(filled.items()):
        print(f"  {book.chapters[i].title[:24]:24} named from its neighbours: {title}", flush=True)
    return renamed_titles(book.chapters, {**named, **filled})


def start_anchor(book: Book) -> tuple[int, float]:
    """Second 0 of the audio, pinned to the first chapter start rather than the first character.

    The narration opens on the first chapter; the cover, title page and contents
    before it are never read. Pinning second 0 to character 0 made a book with
    10,000 characters of front matter look as if it had been read at ten times
    its real speed, and every estimate built on that rate landed chapters late.
    """
    return (book.pos(book.starts[0]), 0.0) if book.starts else (0, 0.0)


def propose(cfg: Config, abs_client: AbsClient, query: str) -> int:
    book = find_book(cfg, abs_client, query)
    remembered = remembered_times(book)
    cached = {**remembered, **cached_times(cfg, book)}
    # Only measured points. The end of the audio is deliberately not an anchor:
    # an ebook routinely carries matter the audiobook never reads, so the last
    # character is not the last second. It stays a bound, applied in the probe.
    anchors = [start_anchor(book)]
    anchors += [(book.pos(book.starts[k]), t) for k, t in cached.items()]
    anchors += entry_anchors(cfg, book)
    anchors = sorted(set(anchors))

    # Which ABS chapters to rebuild is decided from the same interpolation the
    # probe uses, not from a whole-book proportion. The proportion divides by
    # every character in the ebook, so anything the audiobook doesn't narrate
    # squeezes all of them: one novel carries 23,000 characters of previews for
    # other books, which pulled its last part 1,700 s early - far enough that the
    # ABS chapter actually holding those chapters no longer looked like it held
    # anything, and a second pass found nothing to do.
    rate = observed_rate(anchors, (book.positions[-1] / book.duration) if book.duration else 0.0)
    times = [cached[k] if k in cached
             else estimate(anchors, book.pos(s), rate=rate, limit=book.duration)[0]
             for k, s in enumerate(book.starts)]
    spans = regions(book.chapters, times)
    titles = start_titles(book)
    generic = is_generic([c.title for c in book.chapters], titles)
    if not spans and not generic:
        print(f"{book.title}: no ABS chapter holds several real chapters and the names aren't generic; "
              f"nothing to propose.")
        return 0

    results: dict[int, dict] = {}
    if spans:
        in_scope = [k for k, t in enumerate(times)
                    if any(book.chapters[f].start - 300 <= t < book.chapters[l].end + 300 for f, l in spans)]
        probe = [k for k in in_scope if k not in cached]
        print(f"{book.title}: {len(in_scope)} chapter starts in {len(spans)} region(s); "
              f"{len(in_scope) - len(probe)} already known (alignment cache or an earlier propose), "
              f"{len(probe)} to locate.", flush=True)
        results = {k: {"status": "cached", "time": cached[k]} for k in in_scope if k in cached}
        if probe:
            started = time.time()
            targets = [{"id": k, "pos": book.pos(book.starts[k]), "text": opening_text(book, book.starts[k])}
                       for k in probe]
            for r in _run_probe(cfg, book, anchors, targets):
                results[r["id"]] = r
                s = book.starts[r["id"]]
                where = _fmt(r["time"]) if r.get("time") is not None else "-"
                print(f"  {len(results):3}/{len(in_scope)}  {s.title[:36]:36} {r['status']:11} {where}  "
                      f"score {r.get('score', 0):6.2f}  ({r.get('seconds', 0)} s)", flush=True)
            print(f"Located in {_fmt(time.time() - started)}.")
            remember_times(book, {k: r["time"] for k, r in results.items()
                                  if r.get("status") == "confirmed" and r.get("time") is not None})
    else:
        print(f"{book.title}: nothing to split; ABS chapter names are generic, looking for names.", flush=True)

    def title_of(k: int) -> str:
        return titles[k] or book.starts[k].title

    found = [(r["time"], title_of(k)) for k, r in results.items() if r.get("time") is not None]
    carried = {}
    for first, _ in spans:
        before = [title_of(k) for k, t in enumerate(times) if t < book.chapters[first].start]
        carried[first] = f"{before[-1]} (continued)" if before else None
    renames: dict[int, str] = {}
    if generic:
        known = {**cached, **{k: r["time"] for k, r in results.items()
                              if r.get("status") == "confirmed" and r.get("time") is not None}}
        renames = rename(cfg, book, spans, known, anchors, rate, titles)
    after = build_chapters(book.chapters, spans, found, carried, renames)
    if generic:
        after = merge_repeats(after)
    before_list = [dataclasses.asdict(c) for c in book.chapters]
    if [(c["title"], c["start"], c["end"]) for c in after] == \
            [(c.title, c.start, c.end) for c in book.chapters]:
        print(f"{book.title}: no change found; nothing to propose.")
        return 0
    unconfirmed = [title_of(k) for k, r in results.items() if r["status"] == "unconfirmed"]
    proposal = {"created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "calibre_id": book.calibre_id, "title": book.title, "item_id": book.item_id,
                "before": before_list, "after": after, "unconfirmed": unconfirmed}
    path = chapter_dir() / f"{book.item_id}-proposal.json"
    path.write_text(json.dumps(proposal, indent=1))

    print(f"\nProposed: {len(book.chapters)} -> {len(after)} chapters")
    for c in after:
        print(f"  {_fmt(c['start'])}  {c['title']}{was_note(book.chapters, c)}")
    if unconfirmed:
        print(f"Not found, left out ({len(unconfirmed)}): {', '.join(unconfirmed[:10])}")
    if generic:
        kept = [c.title for i, c in enumerate(book.chapters)
                if i not in renames and not any(f <= i <= l for f, l in spans)]
        if kept:
            print(f"Kept their old names ({len(kept)}): {', '.join(kept[:10])}")
    print(f"Saved to {path}. Review, then `concordance-chapters apply {book.calibre_id}`.")
    return 0


def renumber_cache(cfg: Config, book: Book, new_chapters: list[dict]) -> list[str]:
    """Rename alignment cache entries to the new ABS chapter numbers.

    A cache entry's filename carries the ABS chapters its audio span covered
    (`kepub-sp10-10-ch1-3.json.gz`). Splitting a book's chapters renumbers them, so
    the nightly planner would look for a name that no longer exists and align the
    same audio again. The audio span and spine range are unchanged, so the entry is
    still valid: only its name needs to follow. Returns the renamed files.

    The new numbers come from where the entry's words were actually spoken, not from
    its audio window. A retime that moves a mark earlier leaves an old window running
    past the new mark, and labelling by the window gave the entry the next chapter's
    number too, so the planner no longer found it. The window is the fallback for an
    entry without words.
    """
    numbered = [(i, float(c["start"]), float(c["end"]))
                for i, c in enumerate(new_chapters, start=1)
                if float(c["end"]) - float(c["start"]) >= 60.0]

    def chapter_at(t: float) -> int | None:
        return next((i for i, start, end in numbered if start <= t < end), None)

    cache = AlignmentCache()
    renamed = []
    for entry in cache.entries_for(book.calibre_id):
        if entry.key.library_item_id != book.item_id:
            continue
        # Word records are (char_start, char_end, t_start, t_end, score).
        if entry.words:
            spoken_start, spoken_end = entry.words[0][2], entry.words[-1][3]
        else:
            spoken_start, spoken_end = entry.audio_start, entry.audio_end
        # Half a second of slack on each side, so a word touching a mark keeps its chapter.
        first = chapter_at(spoken_start + 0.5)
        last = chapter_at(max(spoken_start + 0.5, spoken_end - 0.5))
        if first is None or last is None:
            continue
        new_key = dataclasses.replace(entry.key, first_chapter=first, last_chapter=last)
        if new_key.filename() == entry.key.filename():
            continue
        old_path = cache.path(entry.key)
        cache.save(dataclasses.replace(entry, key=new_key))
        old_path.unlink(missing_ok=True)
        renamed.append(f"{entry.key.filename()} -> {new_key.filename()}")
    return renamed


def _same(chapters: list[Chapter], saved: list[dict]) -> bool:
    return len(chapters) == len(saved) and all(
        c.title == s["title"] and abs(c.start - s["start"]) < 0.01 and abs(c.end - s["end"]) < 0.01
        for c, s in zip(chapters, saved))


def _refuse_if_listening(abs_client: AbsClient, item_id: str, force: bool) -> bool:
    progress = abs_client.progress().get(item_id)
    if progress and progress.last_update and not force:
        if datetime.now(timezone.utc) - progress.last_update < RECENT_LISTENING:
            print("error: this book was listened to in the last 24 hours; changing its chapters under an "
                  "open player is avoidable risk. Try later, or pass --force.", file=sys.stderr)
            return True
    return False


def _write(abs_client: AbsClient, item_id: str, current: list[Chapter], new: list[dict], label: str,
           renamed: list[str] | None = None) -> int:
    backup = chapter_dir() / f"{item_id}-backup-{datetime.now():%Y%m%dT%H%M%S}.json"
    backup.write_text(json.dumps([dataclasses.asdict(c) for c in current], indent=1))
    reply = abs_client.update_chapters(item_id, new)
    written = abs_client.chapters(item_id)
    for line in renamed or []:
        print(f"  cache entry renamed: {line}")
    if len(written) != len(new):
        print(f"error: ABS now reports {len(written)} chapters, expected {len(new)}. "
              f"Backup: {backup}", file=sys.stderr)
        return 1
    print(f"{label}: {len(current)} -> {len(written)} chapters (ABS updated={reply.get('updated')}). "
          f"Previous list backed up to {backup}")
    return 0


def apply(cfg: Config, abs_client: AbsClient, query: str, force: bool) -> int:
    book = find_book(cfg, abs_client, query)
    path = chapter_dir() / f"{book.item_id}-proposal.json"
    if not path.exists():
        print(f"error: no proposal for {book.title}; run `propose` first", file=sys.stderr)
        return 1
    proposal = json.loads(path.read_text())
    if not _same(book.chapters, proposal["before"]):
        print("error: ABS's chapters changed since the proposal was made; run `propose` again", file=sys.stderr)
        return 1
    if _refuse_if_listening(abs_client, book.item_id, force):
        return 1
    renamed = renumber_cache(cfg, book, proposal["after"])
    return _write(abs_client, book.item_id, book.chapters, proposal["after"], book.title, renamed)


def restore(cfg: Config, abs_client: AbsClient, query: str, force: bool) -> int:
    book = find_book(cfg, abs_client, query)
    backups = sorted(chapter_dir().glob(f"{book.item_id}-backup-*.json"))
    if not backups:
        print(f"error: no backup for {book.title}", file=sys.stderr)
        return 1
    if _refuse_if_listening(abs_client, book.item_id, force):
        return 1
    saved = json.loads(backups[-1].read_text())
    print(f"Restoring {backups[-1].name}")
    renamed = renumber_cache(cfg, book, saved)
    return _write(abs_client, book.item_id, book.chapters, saved, f"{book.title} restored", renamed)


# Docker's own default weight. The probe runs while you wait on it, often in the daytime.
DEFAULT_CPU_SHARES = 1024


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="concordance-chapters",
                                 description="Split ABS chapters that contain several of the book's chapters, "
                                             "and rename chapters named after the release's files.")
    ap.add_argument("action", choices=("check", "propose", "apply", "restore"))
    ap.add_argument("book", help="Calibre id or part of the title")
    ap.add_argument("--force", action="store_true", help="apply/restore even if listened to in the last 24 h")
    ap.add_argument("--cpu-shares", type=int, default=DEFAULT_CPU_SHARES,
                    help=f"Docker CPU shares for the probe container (default: {DEFAULT_CPU_SHARES}, Docker's "
                         "default, so an interactive probe never inherits a boosted "
                         "CONCORDANCE_ALIGNER_CPU_SHARES meant for unattended overnight alignment)")
    args = ap.parse_args(argv)
    if args.cpu_shares < 2:
        ap.error("--cpu-shares must be at least 2 (Docker's minimum)")
    try:
        cfg = with_cpu_shares(Config.from_env(), args.cpu_shares)
        client = AbsClient(cfg.abs_url, cfg.abs_api_key)
        if args.action == "check":
            return check(cfg, client, args.book)
        if args.action == "propose":
            return propose(cfg, client, args.book)
        if args.action == "apply":
            return apply(cfg, client, args.book, args.force)
        return restore(cfg, client, args.book, args.force)
    except ServiceUnavailable as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3
    except (ConfigError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
