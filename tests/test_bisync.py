#!/usr/bin/env python3
"""Unit tests for what guacd reads from rclone bisync (no rclone needed)."""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

from guac.bisync import (
    Entry,
    changed_under_sync,
    drop_retried,
    other_sync_error,
    read_listing,
    record_copies,
    restore_listings,
)

HEADER = "# bisync listing v1 from 2026-12-13T12:00:00.000000000+0100\n"


def line(name: str, size: int, when: str = "2026-12-13T12:00:00.000000000+0100") -> str:
    quoted = '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'
    quoted = quoted.replace("\n", "\\n").replace("\r", "\\r")  # as Go's %q does
    return f"- {size:8d} - - {when} {quoted}\n"


def write(path: Path, *lines: str, age: float = 0) -> None:
    path.write_text(HEADER + "".join(lines))
    if age:
        t = time.time() - age
        os.utime(path, (t, t))


class SyncErrors(unittest.TestCase):
    def test_file_changed_under_a_sync(self) -> None:
        # Google Drive, through rc: the cause only in the lines before the critical one
        masked = (
            "2026/12/13 13:23:33 ERROR : .obsidian/plugins/typewriter-mode/data.json: corrupted on "
            'transfer: md5 hashes differ src(Local file system at /l/x) "a516ec65433e98bd1d63b31e39fbd173" '
            "vs dst(Google drive root 'Notes') \"77868bf96c204f4e73cb188bc8612bd9\"\n"
            "2026/12/13 13:23:33 INFO  : .obsidian/plugins/typewriter-mode/data.json: Removing failed copy\n"
            "2026/12/13 13:23:33 NOTICE: copy2to1: Received error: corrupted on transfer: md5 hashes "
            "differ - retrying as --resilient is set. Retry 1/3\n"
            "2026/12/13 13:23:40 ERROR : Bisync critical error: not deleting files as there were IO errors\n"
            "2026/12/13 13:23:40 ERROR : Bisync aborted. Must run --resync to recover."
        )
        self.assertEqual(
            changed_under_sync(masked), ".obsidian/plugins/typewriter-mode/data.json"
        )
        # The critical line alone names no file; a name may hold ": " itself
        self.assertEqual(
            changed_under_sync(
                "ERROR : Bisync critical error: corrupted on transfer: md5 hashes differ"
            ),
            "",
        )
        self.assertEqual(
            changed_under_sync(
                "ERROR : Credit Shocks: Draft/main.tex: corrupted on transfer: sizes differ"
            ),
            "Credit Shocks: Draft/main.tex",
        )
        # Local destinations write a partial file first; caught while still being read
        self.assertEqual(
            changed_under_sync(
                "ERROR : big.bin.1a7404cb.partial: corrupted on transfer: md5 hashes differ"
            ),
            "big.bin",
        )
        self.assertEqual(
            changed_under_sync(
                "ERROR : log.txt: Failed to copy: can't copy - source file is being updated "
                "(size changed from 10 to 20)"
            ),
            "log.txt",
        )
        for other in (
            "ERROR : Bisync critical error: not deleting files as there were IO errors",
            "ERROR : a.md: Failed to copy: permission denied",
            "ERROR : Bisync critical error: cannot find prior Path1 or Path2 listings",
        ):
            self.assertIsNone(changed_under_sync(other), other)
        # Only what the errors say: other lines list file names, which can say anything
        self.assertIsNone(
            changed_under_sync(
                "INFO  : notes/why corrupted on transfer.md: Copied (new)\n"
                "ERROR : a.md: Failed to copy: permission denied\n"
                "ERROR : Bisync aborted. Must run --resync to recover."
            )
        )
        # Nor in an ERROR line's file name
        named = "ERROR : notes/why corrupted on transfer.md: Failed to copy: permission denied"
        self.assertIsNone(changed_under_sync(named))
        self.assertEqual(
            other_sync_error(named),
            "notes/why corrupted on transfer.md: Failed to copy: permission denied",
        )
        # Wrapped in the error of the call that failed, in any case
        self.assertEqual(
            changed_under_sync(
                'ERROR : a.md: Failed to copy: Post "https://x/": Can\'t copy - source '
                "file is being updated (size changed from 1 to 2)"
            ),
            "a.md",
        )
        wrapped = (
            'ERROR : Bisync critical error: Post "https://x/": corrupted on transfer'
        )
        self.assertEqual(changed_under_sync(wrapped), "")
        self.assertEqual(other_sync_error(wrapped), "")
        # Google Drive's, as it came
        self.assertEqual(
            changed_under_sync(
                'ERROR : 02 Areas/a - b.md: Failed to copy: Post "https://x/?a=1&b=2": '
                "googleapi: Copy failed: can't copy - source file is being updated (size "
                "changed from 58057 to 58067)"
            ),
            "02 Areas/a - b.md",
        )
        # Wrapped twice, in words with punctuation (multi-thread uploads)
        self.assertEqual(
            changed_under_sync(
                "ERROR : big.bin: Failed to copy: multi-thread copy: failed to write chunk: "
                "can't copy - source file is being updated (size changed from 1 to 2)"
            ),
            "big.bin",
        )
        # Here a name holds the words, and goes on after them
        for quoted in (
            (
                "ERROR : Bisync critical error: failed to rename Inbox: corrupted on "
                "transfer.md: permission denied"
            ),
            "ERROR : a.md: Failed to copy: rename b: corrupted on transfer.md: denied",
        ):
            self.assertIsNone(changed_under_sync(quoted), quoted)
            self.assertTrue(other_sync_error(quoted), quoted)
        # A name may start like bisync's own lines, in any case but theirs
        self.assertEqual(
            changed_under_sync(
                "ERROR : bisync notes.md: corrupted on transfer: md5 hashes differ"
            ),
            "bisync notes.md",
        )
        # The job's own error counts as one, prefix or not        # The job's own error counts as one, prefix or not
        self.assertEqual(
            changed_under_sync("", "Bisync critical error: corrupted on transfer: x"),
            "",
        )

    def test_drop_retried(self) -> None:
        fixed = (
            "ERROR : g.md: Failed to copy: googleapi: Error 503\n"
            "ERROR : f.md: corrupted on transfer: md5 hashes differ\n"
            "NOTICE: copy2to1: Received error: googleapi: Error 503 - retrying as "
            "--resilient is set. Retry 1/3\n"
            "INFO  : g.md: Copied (new)\n"
            "ERROR : f.md: corrupted on transfer: md5 hashes differ\n"
            "ERROR : Bisync critical error: corrupted on transfer: md5 hashes differ\n"
            "ERROR : Bisync aborted. Must run --resync to recover."
        )
        last = drop_retried(fixed)
        self.assertTrue(last.startswith("INFO  : g.md: Copied"))
        self.assertEqual(other_sync_error(last), "", "the retry fixed g.md")
        self.assertEqual(changed_under_sync(last), "f.md")
        self.assertEqual(drop_retried("no retries"), "no retries")

    def test_a_retry_notice_over_several_lines(self) -> None:
        # The error it quotes may be a page of HTML, as Google's 502 is
        out = (
            "ERROR : g.md: Failed to copy: googleapi: got HTTP response code 502 with body: <html>\n"
            "<body>Bad Gateway</body>\n"
            "</html>\n"
            "ERROR : f.md: corrupted on transfer: md5 hashes differ\n"
            "NOTICE: copy2to1: Received error: googleapi: got HTTP response code 502 with "
            "body: <html>\n"
            "<body>Bad Gateway</body>\n"
            "</html> - retrying as --resilient is set. Retry 1/3\n"
            "INFO  : g.md: Copied (new)\n"
            "ERROR : f.md: corrupted on transfer: md5 hashes differ\n"
            "ERROR : Bisync critical error: corrupted on transfer: md5 hashes differ\n"
        )
        last = drop_retried(out)
        self.assertTrue(last.startswith("INFO  : g.md: Copied"), last)
        self.assertEqual(other_sync_error(last), "")
        self.assertEqual(changed_under_sync(last), "f.md")
        # A notice that never ends as bisync's does isn't one: nothing goes
        unended = "NOTICE: copy2to1: Received error: x\nINFO  : y: Copied (new)\n"
        self.assertEqual(drop_retried(unended), unended)

    def test_only_the_tries_bisync_made_again_are_dropped(self) -> None:
        # As rclone prints them: listing isn't retried, and each queue starts with its line
        out = (
            "2026/12/13 13:14:05 ERROR : sub: error reading source directory: permission denied\n"
            "2026/12/13 13:14:07 INFO  : - Path2             Do queued copies to"
            "                         - Path1\n"
            "2026/12/13 13:14:08 ERROR : g.md: Failed to copy: googleapi: Error 503\n"
            "2026/12/13 13:14:08 NOTICE: copy2to1: Received error: googleapi: Error 503 - "
            "retrying as --resilient is set. Retry 1/3\n"
            "2026/12/13 13:14:13 INFO  : g.md: Copied (new)\n"
            "2026/12/13 13:14:13 INFO  : - Path1             Do queued copies to"
            "                         - Path2\n"
            "2026/12/13 13:14:14 ERROR : f.md: corrupted on transfer: md5 hashes differ\n"
            "2026/12/13 13:14:14 NOTICE: copy1to2: Received error: corrupted on transfer: "
            "md5 hashes differ - retrying as --resilient is set. Retry 1/3\n"
            "2026/12/13 13:14:19 ERROR : f.md: corrupted on transfer: md5 hashes differ\n"
            "2026/12/13 13:14:19 ERROR : Bisync critical error: corrupted on transfer\n"
        )
        last = drop_retried(out)
        self.assertEqual(
            other_sync_error(last),
            "sub: error reading source directory: permission denied",
        )
        self.assertNotIn("g.md: Failed", last)
        self.assertIn("g.md: Copied", last)
        self.assertEqual(changed_under_sync(last), "f.md")
        # Only bisync's own line marks a retry: a file name can say anything
        named = (
            "ERROR : a.md: Failed to copy: permission denied\n"
            "INFO  : why retrying as --resilient is set.md: Copied (new)\n"
            "ERROR : f.md: corrupted on transfer: md5 hashes differ\n"
        )
        self.assertEqual(drop_retried(named), named)
        self.assertEqual(
            other_sync_error(drop_retried(named)),
            "a.md: Failed to copy: permission denied",
        )

    def test_other_error_beside_a_changed_file(self) -> None:
        changed = (
            "2026/12/13 13:23:33 ERROR : data.json: corrupted on transfer: md5 hashes differ\n"
            "2026/12/13 13:23:33 INFO  : data.json: Removing failed copy\n"
            "2026/12/13 13:23:40 ERROR : Drive root 'Notes': not deleting files as there were IO errors\n"
            "2026/12/13 13:23:40 ERROR : Bisync critical error: corrupted on transfer: md5 hashes differ\n"
            "2026/12/13 13:23:40 ERROR : Bisync aborted. Must run --resync to recover."
        )
        self.assertEqual(other_sync_error(changed, "bisync aborted"), "")
        self.assertEqual(
            other_sync_error(
                "ERROR : a.md: Failed to copy: permission denied\n" + changed
            ),
            "a.md: Failed to copy: permission denied",
        )
        self.assertEqual(
            other_sync_error(changed, "Bisync critical error: context canceled"),
            "Bisync critical error: context canceled",
        )


class Listings(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="gb-")
        self.work = Path(self.tmp.name)

    def record(self, output: str) -> list[str]:
        return record_copies(self.work, output)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_read_listing(self) -> None:
        path = self.work / "x.path1.lst"
        path.write_text(
            HEADER
            + 'd        0 - - 2026-12-13T12:00:00.000000000+0100 "notes"\n'
            + '-       12 md5:0a1b - 2026-12-13T12:00:00.123456789+0100 "notes/a \\"b\\".md"\n'
            + '-        5 - - 2026-12-13T11:00:00.000000000+0000 "caf\u00e9/\\t\\x80.md"\n'
            + "garbage that bisync never writes\n"
        )
        files = read_listing(path)
        self.assertEqual(sorted(files), ["café/\t\udc80.md", 'notes/a "b".md'])
        self.assertEqual(files['notes/a "b".md'], Entry(12, 1797159600123456789))
        # The same instant, written from another time zone
        self.assertEqual(files["café/\t\udc80.md"].mtime_ns, 1797159600 * 10**9)

    def stopped(
        self,
        *,
        cloud: list[str],
        local: list[str],
        cloud_then: list[str],
        local_then: list[str],
    ) -> None:
        """Listings as a sync that stopped leaves them: those it began with, put back, and
        the newer ones it made of both sides."""
        write(self.work / "x.path1.lst", *cloud, age=60)
        write(self.work / "x.path2.lst", *local, age=60)
        write(self.work / "x.path1.lst-new", *cloud_then)
        write(self.work / "x.path2.lst-new", *local_then)

    def test_record_copies(self) -> None:
        later = "2026-12-13T12:05:00.123456789+0100"
        self.stopped(
            cloud=[
                line("same", 1),
                line("up", 1),
                line("down", 1),
                line("down, not here", 1),
                line("down, other disk", 1),
                line("both", 1),
                line("not yet", 1),
                line("gone", 1),
            ],
            local=[
                line("same", 1),
                line("up", 1),
                line("down", 1),
                line("down, not here", 1),
                line("down, other disk", 1),
                line("both", 1),
                line("not yet", 1),
                line("gone", 1),
            ],
            cloud_then=[
                line("same", 1),
                line("up", 1),
                line("down", 2, later),
                line("down, not here", 2, later),
                line("down, other disk", 2, later),
                line("both", 2, later),
                line("not yet", 1),
                line("gone", 1),
            ],
            local_then=[
                line("same", 1),
                line("up", 2, later),
                line("down", 1),
                line("down, not here", 1),
                line("down, other disk", 1),
                line("both", 3, later),
                line("not yet", 5, later),
                line("new: a", 4, later),
            ],
        )
        before = (self.work / "x.path1.lst").stat().st_mtime_ns
        # As rclone prints them. Moving the local file a download replaces into the backups:
        # "Moved", or "Copied" then "Deleted" across filesystems, the download's "Copied" after
        output = (
            "2026/12/13 12:05:01 INFO  : up: Copied (replaced existing)\n"
            "2026/12/13 12:05:01 INFO  : new: a: Copied (new)\n"
            "2026/12/13 12:05:01 INFO  : down: Moved (server-side)\n"
            "2026/12/13 12:05:01 INFO  : down: Copied (new)\n"
            "2026/12/13 12:05:01 INFO  : down, other disk: Copied (new)\n"
            "2026/12/13 12:05:01 INFO  : down, other disk: Deleted\n"
            "2026/12/13 12:05:01 INFO  : down, other disk: Copied (new)\n"
            "2026/12/13 12:05:01 INFO  : down, not here: Copied (new)\n"
            "2026/12/13 12:05:01 INFO  : down, not here: Deleted\n"
            "2026/12/13 12:05:01 INFO  : both: Copied (new)\n"
            "2026/12/13 12:05:02 ERROR : big: corrupted on transfer: md5 hashes differ\n"
        )
        self.assertEqual(
            self.record(output), ["down", "down, other disk", "new: a", "up"]
        )
        for side in ("path1", "path2"):
            files = read_listing(self.work / f"x.{side}.lst")
            self.assertEqual(files["up"], Entry(2, 1797159900123456789), side)
            self.assertEqual(files["down"], Entry(2, 1797159900123456789), side)
            self.assertEqual(files["new: a"].size, 4, side)
            self.assertEqual(files["not yet"].size, 1, f"{side}: never copied")
            self.assertEqual(
                files["both"].size, 1, f"{side}: a conflict, left to bisync"
            )
            self.assertIn("gone", files, f"{side}: deletions are left to bisync")
            self.assertEqual(files["down, other disk"].size, 2, side)
            self.assertEqual(
                files["down, not here"].size, 1, f"{side}: only moved to the backups"
            )
        self.assertEqual((self.work / "x.path1.lst").stat().st_mtime_ns, before)
        self.assertEqual(self.record(output), [], "recorded once only")
        for side in ("path1", "path2"):
            self.assertEqual(read_listing(self.work / f"x.{side}.lst")["up"].size, 2)

    def test_a_name_held_in_another_unicode_form_is_not_recorded(self) -> None:
        later = "2026-12-13T12:05:00.123456789+0100"
        nfc, nfd = "caf\u00e9.md", "cafe\u0301.md"
        self.stopped(
            cloud=[line(nfc, 1)],
            local=[line(nfd, 1)],
            cloud_then=[line(nfc, 1)],
            local_then=[line(nfd, 2, later)],
        )
        cloud = (self.work / "x.path1.lst").read_text()
        out = f"INFO  : {nfd}: Copied (replaced existing)\n"
        self.assertEqual(self.record(out), [], "it would add a file that isn't")
        self.assertEqual((self.work / "x.path1.lst").read_text(), cloud)

    def test_a_name_in_another_case_is_not_recorded(self) -> None:
        # A cloud that ignores case keeps the file under its own spelling
        later = "2026-12-13T12:05:00.123456789+0100"
        self.stopped(
            cloud=[line("notes.md", 1)],
            local=[line("Notes.md", 1)],
            cloud_then=[line("notes.md", 1)],
            local_then=[line("Notes.md", 2, later)],
        )
        out = "INFO  : Notes.md: Copied (replaced existing)\n"
        self.assertEqual(self.record(out), [])

    def test_two_forms_copied_in_one_sync_are_not_both_recorded(self) -> None:
        later = "2026-12-13T12:05:00.123456789+0100"
        nfc, nfd = "caf\u00e9.md", "cafe\u0301.md"
        self.stopped(
            cloud=[line("x", 1)],
            local=[line("x", 1)],
            cloud_then=[line("x", 1)],
            local_then=[line("x", 1), line(nfc, 1, later), line(nfd, 2, later)],
        )
        out = f"INFO  : {nfc}: Copied (new)\nINFO  : {nfd}: Copied (new)\n"
        self.assertEqual(len(self.record(out)), 1)

    def test_names_are_read_exactly(self) -> None:
        later = "2026-12-13T12:05:00.123456789+0100"
        self.stopped(
            cloud=[line("a.md", 1)],
            local=[line("a.md", 1), line("a.md ", 1)],
            cloud_then=[line("a.md", 1)],
            local_then=[line("a.md", 2, later), line("a.md ", 2, later)],
        )
        self.assertEqual(self.record("INFO  : a.md : Copied (new)\n"), ["a.md "])

    def test_a_download_counts_once_the_file_it_replaced_is_backed_up(self) -> None:
        # As rclone 1.76 prints them, the backups in a folder for the day
        later = "2026-12-13T12:05:00.123456789+0100"
        names = ["undeleted", "again here", "again there", "new", "failed up"]
        self.stopped(
            cloud=[line(n, 1) for n in names if n != "new"],
            local=[line(n, 1) for n in names if n != "new"],
            cloud_then=[
                line(n, 1) if n == "failed up" else line(n, 2, later) for n in names
            ],
            local_then=[
                line(n, 2, later) if n == "failed up" else line(n, 1)
                for n in names
                if n != "new"
            ],
        )
        out = (
            # Across filesystems, its original never deleted: no download after it
            "INFO  : undeleted: Copied (new)\n"
            "ERROR : undeleted: Couldn't delete: permission denied\n"
            # The day's older backup of it removed first, on the same filesystem or not
            "INFO  : again here: Deleted\n"
            "INFO  : again here: Moved (server-side)\n"
            "INFO  : again here: Copied (new)\n"
            "INFO  : again there: Deleted\n"
            "INFO  : again there: Copied (replaced existing)\n"
            "INFO  : again there: Deleted\n"
            "INFO  : again there: Copied (new)\n"
            # Nothing of this device's to replace
            "INFO  : new: Copied (new)\n"
            # Up once, then copied again and that copy failed and was removed
            "INFO  : failed up: Copied (replaced existing)\n"
            "INFO  : failed up: Removing failed copy\n"
        )
        self.assertEqual(self.record(out), ["again here", "again there", "new"])

    def test_a_backslash_is_not_a_line_break(self) -> None:
        later = "2026-12-13T12:05:00.123456789+0100"
        self.stopped(
            cloud=[line("C:\\new.txt", 1), line("up", 1)],
            local=[line("C:\\new.txt", 1), line("up", 1)],
            cloud_then=[line("C:\\new.txt", 1), line("up", 1)],
            local_then=[line("C:\\new.txt", 1), line("up", 2, later)],
        )
        self.assertEqual(self.record("INFO  : up: Copied (new)\n"), ["up"])

    def test_names_differing_only_in_case_both_there(self) -> None:
        # Linux and Google Drive keep both: either one is recorded, in any order
        later = "2026-12-13T12:05:00.123456789+0100"
        names = ["README.md", "readme.md"]
        for up in names:
            with self.subTest(copied=up):
                self.stopped(
                    cloud=[line(n, 1) for n in names],
                    local=[line(n, 1) for n in names],
                    cloud_then=[line(n, 1) for n in names],
                    local_then=[line(n, 2 if n == up else 1, later) for n in names],
                )
                out = f"INFO  : {up}: Copied (replaced existing)\n"
                self.assertEqual(self.record(out), [up])

    def test_nothing_is_recorded_when_a_name_could_pass_for_a_line(self) -> None:
        later = "2026-12-13T12:05:00.123456789+0100"
        evil = "x\n2026/01/01 00:00:00 INFO  : notes.md: Copied (new)"
        self.stopped(
            cloud=[line("notes.md", 1)],
            local=[line("notes.md", 1)],
            cloud_then=[line("notes.md", 1), line(evil, 1, later)],
            local_then=[line("notes.md", 2, later)],
        )
        out = f"INFO  : {evil}: Copied (new)\n"
        self.assertEqual(self.record(out), [])

    def test_nothing_is_recorded_when_a_name_could_pass_for_an_event(self) -> None:
        """A folder another user named to end like rclone's notice: rclone prints
        `notes.md: Copied (x: Made directory ...)`, which reads as notes.md copied."""
        later = "2026-12-13T12:05:00.123456789+0100"
        evil = "notes.md: Copied (x"
        self.stopped(
            cloud=[line("notes.md", 1)],
            local=[line("notes.md", 1)],
            cloud_then=[line("notes.md", 1), line(evil, 0, later)],
            local_then=[line("notes.md", 2, later)],
        )
        out = f"INFO  : {evil}: Made directory with metadata (mtime=2026-12-13)\n"
        self.assertEqual(self.record(out), [])
        self.assertEqual(
            self.record("INFO  : notes.md: Copied (new)\n"),
            [],
            "nor when the output is right: a name like that makes it unreadable",
        )

    def test_a_planted_temp_link_is_not_followed(self) -> None:
        later = "2026-12-13T12:05:00.123456789+0100"
        self.stopped(
            cloud=[line("up", 1)],
            local=[line("up", 1)],
            cloud_then=[line("up", 1)],
            local_then=[line("up", 2, later)],
        )
        victim = self.work / "victim"
        victim.write_text("mine\n")
        for p in self.work.glob("*.lst*"):
            p.with_name(p.name + ".tmp").symlink_to(victim)
        self.assertEqual(self.record("INFO  : up: Copied (new)\n"), ["up"])
        self.assertEqual(victim.read_text(), "mine\n")

    def test_lines_it_cannot_read_are_kept(self) -> None:
        later = "2026-12-13T12:05:00.123456789+0100"
        self.stopped(
            cloud=[line("up", 1), "an odd line\n"],
            local=[line("up", 1)],
            cloud_then=[line("up", 1)],
            local_then=[line("up", 2, later)],
        )
        self.assertEqual(self.record("INFO  : up: Copied (new)\n"), ["up"])
        self.assertIn("an odd line\n", (self.work / "x.path1.lst").read_text())

    def test_nothing_to_record(self) -> None:
        self.stopped(
            cloud=[line("up", 1)],
            local=[line("up", 1)],
            cloud_then=[line("up", 1)],
            local_then=[line("up", 2)],
        )
        copied = "INFO  : up: Copied (new)\n"
        self.assertEqual(self.record("ERROR : up: corrupted on transfer"), [])
        for p in self.work.glob("*.lst-new"):
            t = time.time() - 120
            os.utime(p, (t, t))
        self.assertEqual(self.record(copied), [], "older than the listings")
        for p in self.work.glob("*.lst-new"):
            p.unlink()
        self.assertEqual(self.record(copied), [])


class ListingRestore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="gb-")
        self.work = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_set_aside_listings_come_back(self) -> None:
        for n in (1, 2):
            write(self.work / f"s.path{n}.lst-err", line(f"listing {n}", n), age=60)
            write(self.work / f"s.path{n}.lst-new", line("newer", 9))
        self.assertTrue(restore_listings(self.work))
        for n in (1, 2):
            self.assertIn(f"listing {n}", (self.work / f"s.path{n}.lst").read_text())
        self.assertEqual(list(self.work.glob("*.lst-err")), [])
        self.assertFalse(restore_listings(self.work), "nothing set aside any more")

    def test_not_without_new_listings(self) -> None:
        # bisync removes them once it has rewritten the listings, before checking those agree
        for n in (1, 2):
            write(self.work / f"s.path{n}.lst-err", line("x", 1))
        self.assertFalse(restore_listings(self.work))
        self.assertEqual(len(list(self.work.glob("*.lst-err"))), 2)

    def test_listings_rewritten_before_the_abort_stay_aside(self) -> None:
        for n in (1, 2):
            write(self.work / f"s.path{n}.lst-new", line("x", 1), age=60)
            write(self.work / f"s.path{n}.lst-err", line("x", 2))
        self.assertFalse(restore_listings(self.work))
        self.assertEqual(len(list(self.work.glob("*.lst-err"))), 2)

    def test_listings_still_there_or_not_one_pair(self) -> None:
        for n in (1, 2):
            write(self.work / f"s.path{n}.lst-err", line("long ago", 1), age=60)
            write(self.work / f"s.path{n}.lst", line("current", 1))
        self.assertFalse(restore_listings(self.work), "this sync kept its listings")
        for n in (1, 2):
            (self.work / f"s.path{n}.lst").unlink()
        (self.work / "s.path2.lst-err").rename(self.work / "t.path2.lst-err")
        self.assertFalse(restore_listings(self.work), "not one pair")
        self.assertFalse(restore_listings(self.work / "missing"))


if __name__ == "__main__":
    unittest.main()
