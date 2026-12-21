import dataclasses
from datetime import datetime
import unittest
import unittest.mock
from pathlib import Path

from concordance.absclient import AbsProgress, Chapter
from concordance.anchor import build_alignment
from concordance.calibre import SpineItem
from concordance.cwa import CwaProgress
from concordance.cache import GroupKey
from concordance.config import Config, ConfigError
from concordance.orchestrate import (LOCK_BUSY, acquire_run_lock, main, run_lock_held, Job, aligner_stats, alignment_status, stderr_tail, current_group_index, docker_command,
                                     fits_before_deadline, group_span, in_progress, memory_wait_until,
                                     no_group_reason, order_jobs, parse_deadline, select_groups,
                                     with_cpu_shares)

# Four equal 1000 s chapters, four equal spine items (5-8): a clean 1:1 book.
SPINE = [SpineItem(index=i, href=f"c{i}.xhtml", chars=20_000) for i in (5, 6, 7, 8)]
CHAPTERS = [Chapter(index=i, title=str(i), start=(i - 1) * 1000.0, end=i * 1000.0) for i in (1, 2, 3, 4)]
ALIGNMENT = build_alignment(SPINE, CHAPTERS)


class GroupSelectionTest(unittest.TestCase):
    def test_spans_a_group_from_its_first_to_last_audio_second(self):
        self.assertEqual(group_span(ALIGNMENT, 1), (1000.0, 2000.0))

    def test_picks_the_group_of_the_ebook_position(self):
        self.assertEqual(current_group_index(ALIGNMENT, ebook_spine=7, audio_time=None), 2)

    def test_picks_the_further_group_when_audio_is_ahead_of_the_ebook(self):
        self.assertEqual(current_group_index(ALIGNMENT, ebook_spine=5, audio_time=3500.0), 3)

    def test_adds_following_groups_until_their_audio_covers_the_lookahead(self):
        # 1000 s groups against a 1200 s target: one group falls short, two cover it.
        self.assertEqual(select_groups(ALIGNMENT, 5, None, lookahead_minutes=20), [0, 1, 2])

    def test_stops_at_the_group_that_reaches_the_lookahead_exactly(self):
        chapters = [Chapter(index=i, title=str(i), start=(i - 1) * 600.0, end=i * 600.0) for i in (1, 2, 3, 4)]
        alignment = build_alignment(SPINE, chapters)
        self.assertEqual(select_groups(alignment, 5, None, lookahead_minutes=10), [0, 1])

    def test_takes_one_long_group_that_alone_exceeds_the_lookahead(self):
        # Text and audio in the same 1:19:1 proportion, so each chapter is its own group.
        spine = [SpineItem(index=i, href=f"c{i}.xhtml", chars=c) for i, c in ((5, 2_000), (6, 38_000), (7, 2_000))]
        long_chapters = [Chapter(index=1, title="1", start=0.0, end=1000.0),
                         Chapter(index=2, title="2", start=1000.0, end=20_000.0),
                         Chapter(index=3, title="3", start=20_000.0, end=21_000.0)]
        alignment = build_alignment(spine, long_chapters)
        self.assertEqual(len(alignment.groups), 3)
        self.assertEqual(select_groups(alignment, 5, None, lookahead_minutes=20), [0, 1])

    def test_queues_only_the_current_group_with_no_lookahead(self):
        self.assertEqual(select_groups(ALIGNMENT, 6, None, lookahead_minutes=0), [1])

    def test_stops_the_lookahead_at_the_last_group(self):
        self.assertEqual(select_groups(ALIGNMENT, 7, None, lookahead_minutes=600), [2, 3])

    def test_counts_the_lookahead_from_the_further_of_the_two_positions(self):
        self.assertEqual(select_groups(ALIGNMENT, 5, 2500.0, lookahead_minutes=10), [2, 3])

    def test_queues_nothing_when_no_position_falls_in_a_group(self):
        self.assertEqual(select_groups(ALIGNMENT, None, None, lookahead_minutes=120), [])


class JobOrderTest(unittest.TestCase):
    def job(self, title, reason):
        return Job(title, GroupKey(1, "item", "kepub", 1, 1, 1, 1), "", 0.0, 1.0, [], reason)

    def test_runs_every_books_current_group_before_any_lookahead(self):
        jobs = [self.job("A", "current"), self.job("A", "lookahead"), self.job("B", "current")]
        self.assertEqual([j.reason for j in order_jobs(jobs)], ["current", "current", "lookahead"])

    def test_keeps_planning_order_within_the_lookahead(self):
        jobs = [self.job("A", "current"), self.job("A", "lookahead"), self.job("B", "current"),
                self.job("B", "lookahead"), self.job("A2", "lookahead")]
        lookahead = [j.title for j in order_jobs(jobs) if j.reason == "lookahead"]
        self.assertEqual(lookahead, ["A", "B", "A2"])


class NoGroupReasonTest(unittest.TestCase):
    def test_names_front_matter_when_the_ebook_sits_before_the_first_matched_item(self):
        reason = no_group_reason(ALIGNMENT, ebook_spine=2, audio_time=None)
        self.assertIn("front matter", reason)

    def test_reports_the_spine_item_the_ebook_is_actually_on(self):
        reason = no_group_reason(ALIGNMENT, ebook_spine=2, audio_time=None)
        self.assertIn("spine item 2", reason)

    def test_tells_the_reader_to_read_on_when_the_position_is_in_front_matter(self):
        reason = no_group_reason(ALIGNMENT, ebook_spine=2, audio_time=None)
        self.assertIn("read on into the first chapter", reason)

    def test_calls_a_position_past_the_last_matched_item_end_matter(self):
        reason = no_group_reason(ALIGNMENT, ebook_spine=99, audio_time=None)
        self.assertIn("end matter", reason)

    def test_reports_audio_running_past_the_last_matched_chapter(self):
        reason = no_group_reason(ALIGNMENT, ebook_spine=None, audio_time=9000.0)
        self.assertIn("past the last matched chapter", reason)

    def test_describes_both_sides_when_neither_falls_in_a_group(self):
        reason = no_group_reason(ALIGNMENT, ebook_spine=2, audio_time=9000.0)
        self.assertIn("ebook is at", reason)
        self.assertIn("audio is at", reason)

    def test_falls_back_to_the_bare_message_when_the_book_has_no_groups(self):
        empty = dataclasses.replace(ALIGNMENT, groups=[])
        self.assertEqual(no_group_reason(empty, 2, None), "position not in any group (no groups to match against)")


class InProgressTest(unittest.TestCase):
    def ebook(self, pct):
        return CwaProgress(calibre_book_id=1, title="", authors=[], percentage=pct, xpointer=None,
                           last_modified=None)

    def audio(self, t, finished=False):
        return AbsProgress("x", t, 4000.0, t / 4000.0, finished, None)

    def test_counts_a_partly_read_ebook_as_in_progress(self):
        self.assertTrue(in_progress(self.ebook(40.0), None))

    def test_ignores_a_book_finished_on_both_sides(self):
        self.assertFalse(in_progress(self.ebook(100.0), self.audio(4000.0, finished=True)))

    def test_counts_a_started_unfinished_audiobook_as_in_progress(self):
        self.assertTrue(in_progress(None, self.audio(10.0)))


class AlignmentStatusTest(unittest.TestCase):
    def test_reads_the_stats_line_after_other_output(self):
        out = 'loading model\n{"words": 800, "mean_score": -0.07}\n'
        self.assertEqual(aligner_stats(out)["words"], 800)

    def test_returns_no_stats_when_the_worker_printed_none(self):
        self.assertEqual(aligner_stats("Traceback ...\n"), {})

    def test_flags_a_clean_run_whose_score_suggests_the_wrong_audio(self):
        self.assertEqual(alignment_status(0, {"mean_score": -5.9}, -1.0), "aligned-low-score")

    def test_accepts_a_clean_run_with_a_good_score(self):
        self.assertEqual(alignment_status(0, {"mean_score": -0.07}, -1.0), "aligned")

    def test_labels_exit_137_as_out_of_memory(self):
        self.assertEqual(alignment_status(137, {}, -1.0), "killed-oom")


class StderrTailTest(unittest.TestCase):
    def test_keeps_only_the_last_lines_of_a_long_traceback(self):
        err = "\n".join(f"line {i}" for i in range(50)) + "\n"
        self.assertEqual(stderr_tail(err, lines=3), "line 47\nline 48\nline 49")

    def test_returns_an_empty_string_when_the_worker_wrote_nothing(self):
        self.assertEqual(stderr_tail(""), "")


class DockerCommandTest(unittest.TestCase):
    cfg = Config(cwa_url="", cwa_user="", cwa_password="", abs_url="", abs_api_key="",
                 calibre_db="/srv/calibre/metadata.db", calibre_root="/srv/calibre", rewind_seconds=150,
                 abs_audio_root=("/audiobooks", "/srv/media/audiobooks"))
    job = Job("Book", GroupKey(7, "item", "kepub", 3, 3, 2, 2), "/srv/calibre/Author/Book (7)/Book.kepub",
              10.0, 20.0, [("/audiobooks/Book/book.m4b", 30.0)], "current")

    def command(self, cfg=None):
        return docker_command(self.job, cfg or self.cfg, Path("/state"), "item.json")

    def test_mounts_audio_at_the_path_audiobookshelf_reports(self):
        cmd = self.command()
        self.assertIn("/srv/media/audiobooks:/audiobooks:ro", cmd)

    def test_passes_the_book_path_as_seen_inside_the_container(self):
        cmd = self.command()
        self.assertEqual(cmd[cmd.index("--book-file") + 1], "/library/Author/Book (7)/Book.kepub")

    def test_forwards_worker_tuning_set_in_the_environment(self):
        with unittest.mock.patch.dict("os.environ", {"CONCORDANCE_ALIGN_CHUNK_SECONDS": "900"}):
            self.assertIn("CONCORDANCE_ALIGN_CHUNK_SECONDS=900", self.command())

    def test_forwards_the_quantization_setting_to_the_worker(self):
        with unittest.mock.patch.dict("os.environ", {"CONCORDANCE_ALIGN_QUANT": "int8"}):
            self.assertIn("CONCORDANCE_ALIGN_QUANT=int8", self.command())

    def test_forwards_no_worker_tuning_that_is_unset(self):
        with unittest.mock.patch.dict("os.environ", {"CONCORDANCE_ALIGN_CHUNK_SECONDS": ""}):
            self.assertFalse(any(arg.startswith("CONCORDANCE_ALIGN_CHUNK_SECONDS") for arg in self.command()))

    def test_runs_the_container_at_the_cpu_shares_given_for_this_run(self):
        cmd = self.command(with_cpu_shares(dataclasses.replace(self.cfg, aligner_cpu_shares=26192), 1024))
        self.assertEqual(cmd[cmd.index("--cpu-shares") + 1], "1024")

    def test_keeps_the_configured_cpu_shares_when_the_run_gives_none(self):
        cmd = self.command(with_cpu_shares(dataclasses.replace(self.cfg, aligner_cpu_shares=26192), None))
        self.assertEqual(cmd[cmd.index("--cpu-shares") + 1], "26192")

    def test_refuses_to_build_a_command_without_an_audio_path_map(self):
        with self.assertRaises(ConfigError):
            self.command(dataclasses.replace(self.cfg, abs_audio_root=None))


class DeadlineTest(unittest.TestCase):
    now = datetime(2026, 9, 17, 0, 5)

    def test_runs_without_a_deadline_when_none_is_set(self):
        self.assertIsNone(parse_deadline("", self.now))

    def test_places_a_deadline_later_the_same_night(self):
        self.assertEqual(parse_deadline("02:00", self.now), datetime(2026, 9, 17, 2, 0))

    def test_rolls_a_deadline_already_past_over_to_the_next_day(self):
        self.assertEqual(parse_deadline("00:00", self.now), datetime(2026, 9, 18, 0, 0))

    def test_rejects_a_deadline_that_is_not_hours_and_minutes(self):
        with self.assertRaises(ConfigError):
            parse_deadline("2am", self.now)

    def test_starts_a_group_that_fits_before_the_deadline(self):
        deadline = datetime(2026, 9, 17, 2, 0)
        self.assertTrue(fits_before_deadline(60 * 60, self.now, deadline))

    def test_skips_a_group_that_would_still_be_running_at_the_deadline(self):
        deadline = datetime(2026, 9, 17, 1, 0)
        self.assertFalse(fits_before_deadline(4 * 60 * 60, self.now, deadline))

    def test_starts_any_group_when_no_deadline_is_set(self):
        self.assertTrue(fits_before_deadline(40 * 60 * 60, self.now, None))

    def test_waits_for_memory_up_to_the_wait_limit_without_a_deadline(self):
        self.assertEqual(memory_wait_until(self.now, 60, None), datetime(2026, 9, 17, 1, 5))

    def test_stops_waiting_for_memory_at_an_earlier_deadline(self):
        deadline = datetime(2026, 9, 17, 0, 30)
        self.assertEqual(memory_wait_until(self.now, 60, deadline), deadline)


class RunLockTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.runs = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def hold_lock(self):
        import fcntl
        handle = (self.runs / "align.lock").open("a")
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(handle.close)

    def test_takes_the_lock_when_no_other_run_holds_it(self):
        handle = acquire_run_lock(self.runs)
        self.assertIsNotNone(handle)
        handle.close()

    def test_refuses_the_lock_while_another_run_holds_it(self):
        self.hold_lock()
        self.assertIsNone(acquire_run_lock(self.runs))

    def test_reports_the_lock_held_while_another_run_holds_it(self):
        self.hold_lock()
        self.assertTrue(run_lock_held(self.runs))

    def test_reports_the_lock_free_when_nobody_holds_it(self):
        (self.runs / "align.lock").touch()
        self.assertFalse(run_lock_held(self.runs))

    def test_reports_the_lock_free_before_any_run_created_it(self):
        self.assertFalse(run_lock_held(self.runs))

    def test_a_run_exits_with_the_busy_status_while_another_run_holds_the_lock(self):
        import os
        from unittest import mock
        (self.runs / "runs").mkdir()
        self.runs = self.runs / "runs"
        self.hold_lock()
        with mock.patch.dict(os.environ, {"CONCORDANCE_STATE_DIR": str(self.runs.parent)}):
            self.assertEqual(main(["--run"]), LOCK_BUSY)


if __name__ == "__main__":
    unittest.main()
