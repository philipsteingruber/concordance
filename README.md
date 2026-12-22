# Concordance

Concordance keeps your place between an ebook and its audiobook. Read a few
chapters on your Kobo, then start the audiobook in Audiobookshelf, and it picks
up just before where you stopped reading. Listen on a walk, open the book again,
and KOReader offers to jump to the page you reached.

It's for a specific self-hosted setup:

- **Ebooks** in [Calibre-Web Automated](https://github.com/crocodilestick/Calibre-Web-Automated)
  (CWA), read in **KOReader** with CWA's KOReader sync plugin
- **Audiobooks** in [Audiobookshelf](https://www.audiobookshelf.org/) (ABS)
- A Linux host with Docker, for the forced-alignment step

It's developed and used against the
[Calibre-Web NextGen](https://github.com/new-usemame/Calibre-Web-NextGen) fork
of CWA. Upstream CWA may work but hasn't been tested.

**Status: alpha.** One person's library, one Kobo, one Audiobookshelf
instance. Writes to real books were switched on 2026-09-17. Since then it has
run unattended every night and every 15 minutes, and has written about a
thousand positions across a couple of dozen books. Everything below is
implemented and tested, but "tested" here means against one library's quirks.

Bugs found in the first few days give the flavour: the same audiobook position
written nine times in a row because a rounded value read as "still ahead"; every
chapter probe on one book silently placed at the start of its search window
because a numeric chapter heading tokenizes to nothing; one marginally-scored
chapter acceptance dragging thirty later chapters out of place; two of one
book's three alignments thrown away because the chapter list put their audio
windows ten minutes short. All four are fixed, and all four had passing unit
tests around them beforehand.

Read [Enabling writes](#enabling-writes) before letting it touch real progress,
and enable books one at a time.

## How it works

A book-wide percentage doesn't work: narration speed varies, and the error adds
up to several minutes by the end of a book. Concordance works in three layers.

1. **Chapter matching.** It matches the ebook's internal files to the
   audiobook's chapters by comparing proportions, which copes with front matter,
   bonus content, credits tracks and chapters split across tracks.
2. **Exact reading position.** KOReader reports an XPointer, a path to a
   specific character. Concordance resolves it against the actual EPUB or KEPUB,
   so it knows how far into the chapter you are.
3. **Forced alignment.** Each night, a
   [ctc-forced-aligner](https://github.com/MahmoudAshraf97/ctc-forced-aligner)
   container times every word of the chapters you're about to reach, so a
   position maps to within a word.

Positions are placed in tiers, and only the precise ones are written:

| Tier | Where the position comes from | Typical error | Written |
| --- | --- | --- | --- |
| `aligned` | Cached word timings | about a word | yes |
| `interpolated` | Proportion within the chapter | ~2% of the chapter's length | yes |
| `anchor` | Start of the chapter | up to a chapter | no |
| `percentage` | Whole-book proportion | minutes | no |
| `finished` | Either side marked finished | — | yes |

The `interpolated` figure is measured, and it scales with the chapter rather
than with the book: a 10-minute chapter lands within about 12 seconds, a
3-hour one within about 100. So a release that marks the whole of Part One as a
single chapter is far less accurate than the tier name suggests, and
[`concordance-chapters`](#fixing-chapter-marks-in-audiobookshelf) is the fix —
it shortens the segments, which is the only thing that improves this tier
without running the aligner.

When both sides have a position, the one further along wins, and writes only
ever move forward. Writes toward the audiobook land 2.5 minutes early, because
skipping forward in audio is easy and hunting backwards isn't. That head start
is also what makes interpolated writes safe: it is larger than the worst error
measured on any segment under two hours.
[docs/design.md](docs/design.md) explains these choices and the API behaviour
behind them; [docs/aligner.md](docs/aligner.md) covers alignment cost and
accuracy.

## Requirements

- Python 3.11+ with `requests`, on the host
- Docker, for the aligner image (about 3 GB, plus 1.3 GB of model weights
  downloaded on first use)
- Read access to the Calibre library directory and the audiobook files
- **Memory:** an alignment job peaks around 3 GB, and by default a job only
  starts while 5 GB is free. Long chapters are split automatically to stay
  within a memory budget.
- **CPU:** alignment takes about 22 CPU-minutes per hour of audio. Only the
  chapters just ahead of your position are aligned, so one night usually covers
  it.

## Setup

```bash
git clone <this repository> concordance && cd concordance
pip install -e .
cp .env.example .env    # then fill it in
```

In `.env`, set:

- `CWA_USER` and `CWA_APP_PASSWORD`: create an app password in CWA under your
  profile, *App passwords for OPDS / KOReader Sync*.
- `ABS_API_KEY`: *Settings → API Keys* in Audiobookshelf.
- `CALIBRE_ROOT`: the Calibre library directory.
- `ABS_AUDIO_ROOT_MAP`: ABS reports file paths as its own container sees them,
  e.g. `/audiobooks/...`. Map that prefix to the host path, e.g.
  `/audiobooks=/srv/media/audiobooks`.

Load it into your shell for manual runs:

```bash
set -a; . ./.env; set +a
```

Or don't, and let `scripts/run.sh` load it for you. It takes a module name
(`cli` for `concordance`, `chapters`, `allowlist` for `concordance-allow`, or
`orchestrate`) and passes everything after it straight through:

```bash
scripts/run.sh chapters propose 561
scripts/run.sh orchestrate --planned-only
```

Worth preferring when something other than you might read the output — an
automation, a shared terminal, a recorded session — since the password never
has to be typed or echoed to get a command to run.

### First look (read-only)

```bash
concordance --progress-only
```

This prints every matched pair with reading progress: how well the chapters
matched, both positions, which way a sync would go, and what it would write.
Nothing is sent. JSON and Markdown copies go to `~/.cache/concordance/reports/`.

### Build the aligner image

```bash
docker build -f docker/aligner.Dockerfile -t concordance-aligner:latest .
python3 -m concordance.orchestrate                  # dry run: what it would align
python3 -m concordance.orchestrate --planned-only   # ...without the skipped and already-aligned books
python3 -m concordance.orchestrate --run --book-id 123
```

Each job logs one JSON line with its word count, mean score and peak memory. A
mean score near zero is good. Below −1 the job is logged as `aligned-low-score`.
The entry is still kept: sync judges each position by the score of the words
within 30 seconds of it, so the good stretches of a low-scoring entry are still
used and only the bad ones fall back to the `interpolated` tier.

A low score usually means the text was matched to the wrong audio, but not
always. One other cause is a chapter group whose audio window ended before the
narration did: most of the entry aligns perfectly and the last stretch gets
crammed against the end, which drags the average down. Another is front matter
the narrator never reads, crammed into the opening seconds of the first
chapter. That happens when the chapter list gives a group boundary that's minutes
off, and `CONCORDANCE_ALIGN_END_SLACK` is what lets the aligner reach past the
boundary to find the rest. So if a job scores badly, it's worth seeing *where*
in the entry the score collapses before concluding the mapping is wrong. An
entry that's fine for 85% of its length and terrible at the tail is a short
window, and one that's terrible only for its first few minutes is usually
unread front matter.

### Schedule it

```cron
5 0 * * *    /path/to/concordance/scripts/cron-align.sh
*/15 * * * * /path/to/concordance/scripts/cron-sync.sh
```

Both wrappers load `.env` from the repository root, hold a lock so runs don't
overlap, and log to `~/.cache/concordance/runs/`. They run `python3`; if you
installed into a virtualenv, set `CONCORDANCE_PYTHON` to its interpreter.

Alignment starts a job only while at least 5 GB of memory is free
(`CONCORDANCE_ALIGN_MIN_FREE_MB`), waiting up to an hour for it. To keep
alignment inside a quiet window, set `CONCORDANCE_ALIGN_DEADLINE` (e.g.
`06:00`): no job starts after it, and none starts that the measured pace says
would still be running at it, so a three-hour group can't begin ten minutes
before. A job already under way is never interrupted. A manual
`orchestrate --run` obeys the deadline too, so to align by hand after it has
passed, add `--deadline ""`.

## Enabling writes

Nothing is written for a book until its Calibre id is in the write allowlist;
until then the sync only reports. Manage it with `concordance-allow`:

```bash
concordance-allow add 561 581   # one or more Calibre ids
concordance-allow remove 561
```

Without `pip install`, run `python3 -m concordance.allowlist` from the
repository instead. Each change prints the resulting list.

The allowlist is a plain, git-ignored file, `allowlist` in the repository root
(`CONCORDANCE_WRITE_ALLOWLIST_FILE` moves it), with one id per line. With
`.env` loaded, `add` looks the book up in Calibre and writes its title as a
comment (`561  # First Book`), and warns if no book has that id. Ids in the
`CONCORDANCE_WRITE_ALLOWLIST` variable are allowed as well, and `remove` warns
when an id is still allowed there.

Enable books one at a time:

1. Pick a test book you aren't reading. Set progress on one side, allowlist it,
   run `concordance --book-id <id> --apply`, and check where you land on the
   other side.
2. Add one real book. Read the next sync's output, then listen or read and check
   the position.
3. Add more.

Values in `.env` can't contain unquoted spaces, because the file is loaded by the
shell. `CONCORDANCE_WRITE_ALLOWLIST=12, 34` makes the shell run `34` as a
command and leaves the variable empty; write `12,34`.

**What you'll see in KOReader.** When you open a book, the CWA plugin fetches the
latest position and asks something like *"Sync to latest location 36% from
device 'concordance'?"*. The percentage is 2 points below the real one on
purpose, so your Kobo's own saves aren't rejected as being behind. Accepting
jumps to the exact spot.

## Starting a new book

The steps below are worth doing in this order. Most of the accuracy a book will
ever have is decided before the first sync runs.

1. **Get the ebook onto the reader the way KOReader can see it.** Download it
   from CWA through KOReader's own OPDS browser. Books delivered by CWA's native
   Kobo sync don't appear in KOReader at all, and the OPDS route is what hands
   you the KEPUB that position resolution expects.
2. **Check the pair:** `concordance --book-id <id>`. Nothing is sent. You're
   looking at the chapter match: `high` or `medium` is fine, `low` is written
   but worth reading the report for first, and `unusable` means the two
   structures couldn't be reconciled and only a whole-book percentage is
   available, which is never written. Leave `--progress-only` off here — it
   hides every pair that doesn't already have a position on one side, which is
   exactly the state a book you haven't started is in. If the book really has
   no counterpart, it shows up under "audiobooks with no ebook counterpart"
   instead.
3. **Look at the audiobook's chapter marks:**
   [`concordance-chapters check <id>`](#fixing-chapter-marks-in-audiobookshelf).
   It takes a few minutes and it's the largest single improvement available for a
   book that isn't aligned yet: a position inside a 70-minute slice is placed
   proportionally, so it lands a minute or two out, where a real 10-minute
   chapter lands within about 12 seconds. If `check` says the book qualifies,
   run `propose`, read what it found, then `apply`. `check` also says whether
   the chapter names are generic (`001`, `<title> - 001`), in which case the
   same three commands rename them from the ebook, and whether the marks run
   late (see [Late chapter marks](#late-chapter-marks)).
4. **Read past the front matter.** Opening the book isn't enough. A position on
   the title page, the table of contents or the dedication is in part of the
   ebook that has no audio to match it, so it belongs to no chapter group, and
   a book whose only position is there is skipped with a `front matter` note
   telling you to read on into the first chapter. Page forward until you're in
   the first real chapter and let the reader save that position.
5. **Get an alignment in before you need it.** The nightly run only plans the
   chapter group you're in and enough groups after it to cover the next two
   hours of audio (`CONCORDANCE_ALIGN_LOOKAHEAD_MINUTES`), so it does nothing at
   all for a book you haven't started. Read a chapter and let the next night cover it, or
   run it yourself with
   `python3 -m concordance.orchestrate --run --book-id <id>`. Either way, check
   the mean score in `~/.cache/concordance/runs/align-YYYYMMDD.jsonl` before
   relying on it.
6. **Allowlist it last:** `concordance-allow add <id>`. Then let one sync run
   and check the result by ear. A write toward the audiobook should start about
   two and a half minutes before where you stopped reading; that's the rewind,
   not an error.

Steps 3 and 5 can go either way round. `apply` renames the alignment cache
entries it affects rather than discarding them, and `propose` is faster on a
book that's already aligned, so if the aligner has run there's no reason to
avoid fixing the chapters afterwards. Only the allowlist has to come last.

## Fixing chapter marks in Audiobookshelf

Some audiobook releases mark arbitrary slices of the recording as chapters: ten
70-minute "Chapter N" tracks for a book that has 120 chapters. The obvious cost
is a useless chapter list in the player. The larger one is accuracy: every
position that isn't word-aligned is placed proportionally inside its chapter,
and that error grows with the chapter, so a 70-minute slice is roughly seven
times worse than a real 10-minute chapter.

`concordance-chapters` rebuilds those slices from the ebook's real chapters, one
book at a time. It also renames chapters that are named after their files
(`001`, `<title> - 001`) using the ebook's own chapter titles, without moving
any boundary. A file number is often not the chapter number, because credits
and interludes get files of their own, so each name comes from the ebook
chapter actually heard at that chapter's start. Doing it once permanently improves every later sync of that
book, and it reuses chapter times the nightly alignment already found:

```bash
concordance-chapters check 561      # ABS chapters vs real chapters, and whether the marks run late
concordance-chapters propose 561    # locate each real chapter in the audio; writes nothing
concordance-chapters apply 561      # back up ABS's chapter list, then write the proposal
concordance-chapters restore 561    # put the latest backup back
```

Without `pip install`, run `python3 -m concordance.chapters <action> <book>` from
the repository. `check` listens for up to six chapter openings, a few minutes in
all; `propose` is the slow step — measured at
36 seconds to 7 minutes of CPU per chapter it has to locate, median about two
and a half minutes. A chapter close behind a known one is quick; one the
estimate has to reach a long way for is not.

The probe container runs at `--cpu-shares 1024`, Docker's default, whatever
`CONCORDANCE_ALIGNER_CPU_SHARES` says, because you usually run `propose` while
other things are in use. Pass `--cpu-shares` to give it more weight, for example
at night.

A book is only touched when it has at least 1.5 times as many real chapters as
ABS chapters, and only the ABS chapters that contain two or more real chapters
are rebuilt, together with any short run of slices between them. Detected starts
less than `CONCORDANCE_MIN_CHAPTER_SECONDS` apart are dropped, because a mark a
few seconds after the last one is not something you can navigate by.

**This is the least proven part of Concordance.** It has been applied to about a
dozen books, splits and renames together. On the hardest of them (107 chapters,
a 12-hour recording, a novel that quotes another novel in a different typeface)
roughly half the chapters it had to locate were confirmed, and the rest were
refused rather than guessed. It is worth running `check`, then `propose`, then
reading the proposal before `apply`, which is why they are three separate
commands. `restore` puts the old chapter
list back if a proposal turns out wrong.

- **Finding chapters in the ebook:** table-of-contents entries that point inside
  files, numbered headings that count upwards (it tells a book's chapters apart
  from, say, a novel-within-the-novel's "CHAPTER 3"), or one chapter per file.
  When numbering restarts in each part, titles become "Part Two, Chapter 4".
- **Finding them in the audio:** times come from the alignment cache where a
  chapter is already aligned. Otherwise each chapter's opening words are aligned
  in a window around an estimate, one chapter after another, each estimate
  anchored on the last chapter found. Confirmed times are remembered, so a second
  `propose` only looks for what's missing. Chapters that can't be confirmed are
  left out, not guessed.
- **Why a located chapter is held to a stricter score than a write
  (`CONCORDANCE_CHAPTER_MIN_SCORE`):** each confirmation becomes an anchor for
  every estimate after it, so accepting a wrong one is far more expensive than
  refusing a right one. Measured on one book, correct confirmations scored −0.01
  to −0.23 and the wrong ones −0.92, which cleared the −1.0 write gate and put
  thirty later chapters out of reach. A confirmed chapter must also be later than
  the one before it, which no amount of scoring can substitute for.
- **Keeping alignments:** a cache entry's name carries the ABS chapters it covered,
  so `apply` renames affected entries to the new numbering. Without that, the next
  nightly run would align the same audio again.
- **Writing:** `apply` refuses if ABS's chapters changed since the proposal, or if
  the book was listened to in the last 24 hours (`--force` overrides). It uses
  ABS's `POST /api/items/<id>/chapters`, so no restart is needed. ABS stores the
  list in the item's metadata file, which a library rescan applies last, so the
  new chapters survive rescans. Backups go to `~/.cache/concordance/chapters/`.

### Late chapter marks

Some releases carry a chapter table that was made before the recording was last
edited, so from some chapter on every mark sits a minute or more after the words
it should precede. One release ran 55 to 292 seconds late, growing in steps. The
aligner's window for a chapter starts at its mark, so the opening of each
affected chapter falls into the previous window, matches nothing there, and is
crammed into the first seconds of its own window. Sync then has nothing usable
for the first minutes of those chapters.

`check` catches this by listening for up to six chapter openings spread across
the book, in a window reaching six minutes before each mark, and reports how far
each mark sits from its opening. An opening more than 20 seconds before its mark
counts as late. Slices that `check` would split are left out, because their
marks fall mid-chapter and the nearest opening would look like a late mark;
split first, then run `check` again. So are chapters with no ebook chapter start
estimated near their mark, such as a release slice that continues a long chapter.
With fewer than three openings found and none late, `check` calls the result
inconclusive rather than clean. `check` only reports: there is no command that retimes marks
yet. To fix a late book, measure every affected chapter's opening and write a
proposal by hand in `~/.cache/concordance/chapters/<item>-proposal.json`, with
each mark half a second before its opening, then `apply` it. Do this before the
chapters are aligned, or align them again afterwards.

## Monitoring

Under `~/.cache/concordance/runs/`:

| File | Contents |
| --- | --- |
| `align-YYYYMMDD.jsonl` | One line per planned, skipped or finished alignment job |
| `sync-YYYYMMDD.log` | Each sync's table, with start and end markers and the exit code |
| `last-sync.json` | The latest sync's full report: positions, decisions, block reasons |
| `writes.jsonl` | Every write applied, with its HTTP status |

Two things are worth alerting on: a book written in both directions within a
day, which means the two sides disagree about which is further, and repeated
`aligned-low-score` jobs.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `CWA_URL` | `http://localhost:8083` | CWA base URL |
| `CWA_USER`, `CWA_APP_PASSWORD` | — | KOSync credentials |
| `ABS_URL` | `http://localhost:13378` | Audiobookshelf base URL |
| `ABS_API_KEY` | — | Audiobookshelf API key |
| `CALIBRE_ROOT` | — | Calibre library directory |
| `CALIBRE_DB` | `$CALIBRE_ROOT/metadata.db` | Calibre database |
| `ABS_AUDIO_ROOT_MAP` | — | `<path in ABS>=<path on host>`; required for alignment |
| `CONCORDANCE_WRITE_ALLOWLIST_FILE` | `allowlist` in the repository root | Allowlist file edited by `concordance-allow` |
| `CONCORDANCE_WRITE_ALLOWLIST` | empty | More Calibre ids that may be written, comma-separated |
| `CONCORDANCE_WRITE_TIERS` | `aligned,interpolated,finished` | Tiers that may be written |
| `CONCORDANCE_REWIND_SECONDS` | `150` | How early audiobook writes land |
| `CONCORDANCE_CWA_PERCENT_MARGIN` | `2.0` | Points subtracted from written ebook percentages |
| `CONCORDANCE_MIN_ALIGN_SCORE` | `-1.0` | Alignments scoring below this are ignored |
| `CONCORDANCE_ALIGNER_IMAGE` | `concordance-aligner:latest` | Aligner image |
| `CONCORDANCE_ALIGNER_MEMORY` | `4g` | Container memory limit |
| `CONCORDANCE_ALIGN_MIN_FREE_MB` | `5000` | Start a job only while this much memory is available |
| `CONCORDANCE_ALIGN_LOOKAHEAD_MINUTES` | `120` | Audio minutes past your current chapter group to keep aligned |
| `CONCORDANCE_MIN_CHAPTER_SECONDS` | `60` | Shortest chapter `concordance-chapters` will mark |
| `CONCORDANCE_CHAPTER_MIN_SCORE` | `-0.5` | Score a located chapter must beat to be trusted as an anchor |
| `CONCORDANCE_ALIGN_BUDGET_MB` | `3600` | Groups whose estimated peak exceeds this are aligned in chunks |
| `CONCORDANCE_ALIGN_CHUNK_SECONDS` | `1500` | Narration per chunk |
| `CONCORDANCE_ALIGN_END_MARGIN` | `300` | Extra audio after each chunk's estimated end, in seconds |
| `CONCORDANCE_ALIGN_END_SLACK` | `2400` | How far past a group's end the last words may be sought, in seconds, when the chapter list puts that end early. `0` restores a hard boundary |
| `CONCORDANCE_ALIGN_BATCH_SIZE` | `1` | Emission batch size; higher is a little faster and uses much more memory |
| `CONCORDANCE_ALIGN_QUANT` | `none` | `int8` quantizes the model: about 20% faster, word timings within a frame of full precision, about 500 MB more peak memory (held back from the chunking budget) |
| `CONCORDANCE_ALIGNER_THREADS` | torch default | CPU threads per job |
| `CONCORDANCE_ALIGNER_CPU_SHARES` | `1024` | Raise (e.g. `26192`) to outrank other containers |
| `CONCORDANCE_ALIGN_DEADLINE` | none | `HH:MM`; no alignment job starts after this time, or if it wouldn't finish by it |
| `CONCORDANCE_ALIGN_MEMORY_WAIT` | `60` | Minutes to wait for free memory before stopping the run |
| `CONCORDANCE_STATE_DIR` | `~/.cache/concordance` | Cache, run logs and reports |
| `CONCORDANCE_CACHE_DIR` | `$CONCORDANCE_STATE_DIR/alignments` | Alignment cache; set separately because the aligner container mounts it at its own path |
| `CONCORDANCE_PYTHON` | `python3` | Interpreter the cron wrappers use |
| `CONCORDANCE_TEST_CASES` | empty | Calibre ids for `concordance --test-cases` |

## Development

```bash
python3 -m unittest discover -s tests -t .
```

The unit tests need nothing but Python. For live tests against your own server,
[contrib/sandbox](contrib/sandbox/README.md) sets progress on a dedicated test
book through the real APIs, checks the decisions and writes, and resets
afterwards. [contrib/experiments](contrib/experiments/README.md) holds the
research scripts behind the numbers in `docs/`.

## Limitations

- KOReader only. The native Kobo reader's sync path isn't supported.
- Chapter matching can be wrong. A book whose structures can't be matched at all
  (`unusable` in the report) falls back to a whole-book percentage, which is
  never written. A weak match (`low`) is still written, so check those books'
  reports before allowlisting them.
- One CWA user and one ABS user per configuration.
- Alignment runs on the CPU only, which is slow for long chapters.
- An alignment can be good overall and wrong in one stretch. One measured entry
  was excellent for 95% of its length and degenerate for the first 440 seconds,
  where the audiobook's chapter began with the previous section's narration.
  Positions in a stretch like that are refused rather than trusted, so coverage
  is patchier in practice than "this book is aligned" suggests.
- `concordance-chapters` has been applied to about a dozen books. Treat a
  proposal as something to read, not to rubber-stamp.
- It has never run against a library other than the author's. Expect the first
  thing a different library does to be something this hasn't seen.

## Licence

MIT, see [LICENSE](LICENSE). The default alignment model,
[MMS-300m](https://huggingface.co/MahmoudAshraf/mms-300m-1130-forced-aligner),
is licensed CC-BY-NC 4.0: fine for personal use, not for commercial use. It
isn't included in this repository or the image; it downloads on first run.
