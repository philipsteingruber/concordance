import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path

from concordance.calibre import SpineItem, _skip_leading_glossaries, koreader_checksum, read_spine

ROWS = [
    (597, "EPUB", "epub-content", "koreader", "2026-10-01T15:00:00"),
    (597, "EPUB", "epub-name", "koreader_filename", "2026-10-01T15:00:01"),
    (597, "KEPUB", "kepub-old", "koreader", "2026-10-01T09:00:00"),
    (597, "KEPUB", "kepub-new", "koreader", "2026-10-01T10:00:00"),
]


class KoreaderChecksumTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "metadata.db")
        conn = sqlite3.connect(self.db)
        conn.execute("CREATE TABLE book_format_checksums "
                     "(id INTEGER PRIMARY KEY, book INTEGER, format TEXT, checksum TEXT, "
                     "version TEXT, created TEXT)")
        conn.executemany("INSERT INTO book_format_checksums (book, format, checksum, version, "
                         "created) VALUES (?, ?, ?, ?, ?)", ROWS)
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_prefers_the_newest_content_checksum_of_the_open_format(self):
        self.assertEqual(koreader_checksum(self.db, 597, "kepub"), "kepub-new")

    def test_ignores_filename_based_checksums(self):
        self.assertEqual(koreader_checksum(self.db, 597, "epub"), "epub-content")

    def test_falls_back_to_the_newest_checksum_when_the_open_format_has_none(self):
        self.assertEqual(koreader_checksum(self.db, 597, "pdf"), "epub-content")

    def test_returns_none_for_a_book_without_checksums(self):
        self.assertIsNone(koreader_checksum(self.db, 1, "kepub"))

    def test_returns_none_when_the_checksum_table_is_missing(self):
        empty = str(Path(self.tmp.name) / "empty.db")
        sqlite3.connect(empty).close()
        self.assertIsNone(koreader_checksum(empty, 597, "kepub"))


if __name__ == "__main__":
    unittest.main()


def spine_item(index, chars=20_000, narrated=True):
    return SpineItem(index=index, href=f"c{index}.xhtml", chars=chars, narrated=narrated)


def narrated_flags(items):
    return [item.narrated for item in items]


class LeadingGlossaryTest(unittest.TestCase):
    def test_marks_a_glossary_before_the_first_chapter_as_never_narrated(self):
        items = [spine_item(1, chars=6_800), spine_item(2), spine_item(3)]
        self.assertEqual(narrated_flags(_skip_leading_glossaries(items, {1})), [False, True, True])

    def test_looks_past_short_front_matter_to_find_the_glossary(self):
        items = [spine_item(1, chars=600), spine_item(2, chars=40), spine_item(3, chars=6_800),
                 spine_item(4)]
        self.assertEqual(narrated_flags(_skip_leading_glossaries(items, {3})),
                         [True, True, False, True])

    def test_keeps_a_glossary_after_the_first_chapter_narrated(self):
        items = [spine_item(1), spine_item(2, chars=6_800)]
        self.assertEqual(narrated_flags(_skip_leading_glossaries(items, {2})), [True, True])


CHAPTER = b"<html><body><h1>Chapter 1</h1><p>" + b"word " * 400 + b"</p></body></html>"


def write_epub(path, docs, toc=None):
    """`toc` is an optional list of (doc index, label) written as an NCX."""
    manifest = "".join(f'<item id="i{n}" href="c{n}.xhtml" media-type="application/xhtml+xml"/>'
                       for n in range(len(docs)))
    spine = "".join(f'<itemref idref="i{n}"/>' for n in range(len(docs)))
    spine_attrs = ""
    if toc is not None:
        manifest += '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
        spine_attrs = ' toc="ncx"'
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("META-INF/container.xml",
                    '<container><rootfiles><rootfile full-path="content.opf"/></rootfiles></container>')
        zf.writestr("content.opf", f"<package><manifest>{manifest}</manifest>"
                                   f"<spine{spine_attrs}>{spine}</spine></package>")
        for n, doc in enumerate(docs):
            zf.writestr(f"c{n}.xhtml", doc)
        if toc is not None:
            points = "".join(f'<navPoint><navLabel><text>{label}</text></navLabel>'
                             f'<content src="c{n}.xhtml"/></navPoint>' for n, label in toc)
            zf.writestr("toc.ncx", f'<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/">'
                                   f"<navMap>{points}</navMap></ncx>")


class ReadSpineGlossaryTest(unittest.TestCase):
    def test_recognises_a_glossary_heading_prefixed_with_the_series_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            epub = Path(tmp) / "book.epub"
            glossary = ('<html><body><h2><span class="koboSpan">Northern Realm \u2013 Glossary'
                        "</span></h2></body></html>").encode()
            write_epub(epub, [glossary, CHAPTER])
            self.assertEqual(narrated_flags(read_spine(epub)), [False, True])


HEADINGLESS = b"<html><body><p>" + b"entry, 12, 48 " * 300 + b"</p></body></html>"
INDEX = b'<html><body><h1 class="chapter">INDEX</h1><p>' + b"entry, 12 " * 300 + b"</p></body></html>"
CONTENTS = b"<html><body><h1>Contents</h1><p>" + b"Chapter " * 300 + b"</p></body></html>"


class ReadSpineIndexTest(unittest.TestCase):
    def flags(self, docs):
        with tempfile.TemporaryDirectory() as tmp:
            epub = Path(tmp) / "book.epub"
            write_epub(epub, docs)
            return narrated_flags(read_spine(epub))

    def test_marks_heading_less_files_that_continue_an_index_as_never_narrated(self):
        self.assertEqual(self.flags([CHAPTER, INDEX, HEADINGLESS, HEADINGLESS]),
                         [True, False, False, False])

    def test_narrates_a_headed_file_that_follows_an_index(self):
        self.assertEqual(self.flags([INDEX, HEADINGLESS, CHAPTER]), [False, False, True])

    def test_narrates_a_heading_less_file_that_follows_a_table_of_contents(self):
        self.assertEqual(self.flags([CONTENTS, HEADINGLESS]), [False, True])


PRAISE = ('<html><body><h1 class="para-fst-fs-pg"><span class="koboSpan">Advance praise for'
          "<br/>The Silver Key</span></h1><p>" + "A triumph. " * 300 + "</p></body></html>").encode()
HYMN = b"<html><body><h1>A Hymn of Praise</h1><p>" + b"word " * 400 + b"</p></body></html>"


class ReadSpinePraiseTest(unittest.TestCase):
    def flags(self, docs):
        with tempfile.TemporaryDirectory() as tmp:
            epub = Path(tmp) / "book.epub"
            write_epub(epub, docs)
            return narrated_flags(read_spine(epub))

    def test_marks_a_praise_page_before_the_first_chapter_as_never_narrated(self):
        self.assertEqual(self.flags([PRAISE, CHAPTER]), [False, True])

    def test_leaves_front_matter_behind_a_praise_page_at_the_trimmable_edge(self):
        self.assertEqual(self.flags([PRAISE, CONTENTS, CHAPTER]), [False, False, True])

    def test_keeps_a_praise_page_after_the_first_chapter_narrated(self):
        self.assertEqual(self.flags([CHAPTER, PRAISE]), [True, True])

    def test_narrates_an_opening_chapter_that_mentions_praise_mid_heading(self):
        self.assertEqual(self.flags([HYMN, CHAPTER]), [True, True])


# One book styles its back-matter headings as paragraphs, with no <hN> and no epub:type.
HEAD_PARAGRAPH_INDEX = (b'<html><body><p class="head"><a id="page_585"></a>INDEX</p><p>'
                        + b"entry, 12 " * 300 + b"</p></body></html>")
FURTHER_READING = (b'<html><body><p class="head">FURTHER READING</p><p>'
                   + b"A study of Rome. " * 200 + b"</p></body></html>")
ACKNOWLEDGEMENTS = (b"<html><body><h1>Acknowledgements</h1><p>"
                    + b"Thanks to everyone. " * 150 + b"</p></body></html>")
PLAIN_FIRST_PARAGRAPH = (b'<html><body><p class="first">Index</p><p>'
                         + b"word " * 400 + b"</p></body></html>")


class ReadSpineHeadingParagraphTest(unittest.TestCase):
    def flags(self, docs):
        with tempfile.TemporaryDirectory() as tmp:
            epub = Path(tmp) / "book.epub"
            write_epub(epub, docs)
            return narrated_flags(read_spine(epub))

    def test_recognises_an_index_headed_by_a_heading_styled_paragraph(self):
        self.assertEqual(self.flags([CHAPTER, HEAD_PARAGRAPH_INDEX]), [True, False])

    def test_marks_further_reading_as_never_narrated(self):
        self.assertEqual(self.flags([CHAPTER, FURTHER_READING]), [True, False])

    def test_marks_acknowledgements_as_never_narrated(self):
        self.assertEqual(self.flags([CHAPTER, ACKNOWLEDGEMENTS]), [True, False])

    def test_ignores_a_first_paragraph_whose_class_is_not_a_heading(self):
        self.assertEqual(self.flags([CHAPTER, PLAIN_FIRST_PARAGRAPH]), [True, True])


# One publisher's front matter: no roles, and headings styled as `<p class="chapter_prelims">`,
# which nothing recognises, so only the table of contents names these pages.
BACKLIST = b'<html><body><p class="backlist_body">' + b"Book 1 - The Copper Tide " * 100 + b"</p></body></html>"
SERIES_BLURB = (b'<html><body><p class="centred_text">'
                + b"The old empire is falling. The stars are going dark. " * 35 + b"</p></body></html>")
PRELIMS_CAST = (b'<html><body><p class="chapter_prelims">Dramatis Personae</p><p class="dp_body">'
                + b"Ilsa Varn, Captain of the Ninth Watch. " * 70 + b"</p></body></html>")
CAST_HEADING = (b"<html><body><h1>Dramatis Personae</h1><p>"
                + b"Ilsa Varn, Captain. " * 150 + b"</p></body></html>")
PROLOGUE = b"<html><body><h1>Prologue</h1><p>" + b"word " * 400 + b"</p></body></html>"


class ReadSpineCastListTest(unittest.TestCase):
    def flags(self, docs, toc=None):
        with tempfile.TemporaryDirectory() as tmp:
            epub = Path(tmp) / "book.epub"
            write_epub(epub, docs, toc)
            return narrated_flags(read_spine(epub))

    def test_marks_a_leading_cast_list_and_everything_before_it_as_never_narrated(self):
        self.assertEqual(self.flags([BACKLIST, SERIES_BLURB, CAST_HEADING, CHAPTER]),
                         [False, False, False, True])

    def test_finds_the_cast_list_by_its_table_of_contents_label(self):
        toc = [(0, "Backlist"), (1, "The Long Fall: Book Two"),
               (2, "Dramatis Personae"), (3, "One")]
        self.assertEqual(self.flags([BACKLIST, SERIES_BLURB, PRELIMS_CAST, CHAPTER], toc),
                         [False, False, False, True])

    def test_keeps_a_cast_list_after_the_first_chapter_narrated(self):
        self.assertEqual(self.flags([CHAPTER, CAST_HEADING, CHAPTER]), [True, True, True])

    def test_keeps_a_prologue_before_the_cast_list_narrated(self):
        self.assertEqual(self.flags([PROLOGUE, CAST_HEADING, CHAPTER]), [True, True, True])

    def test_keeps_a_long_headingless_story_before_the_cast_list_narrated(self):
        story = b"<html><body><p>" + b"word " * 3_000 + b"</p></body></html>"
        self.assertEqual(self.flags([story, CAST_HEADING, CHAPTER]), [True, True, True])

    def test_leaves_front_matter_narrated_when_the_book_has_no_cast_list(self):
        self.assertEqual(self.flags([BACKLIST, SERIES_BLURB, CHAPTER]), [True, True, True])
