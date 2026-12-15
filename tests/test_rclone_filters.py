#!/usr/bin/env python3
"""What guacd hands rclone: the compiled copy of a folder's rules, and bisync's md5 for it.

python3 tests/test_rclone_filters.py
"""

import asyncio
import hashlib
import os
import shutil
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from guac import config, filters, paths
from guac.compiled_filters import compile_rules

from tests.recovery_sandbox import MockedJobs, RecoverySandbox


def md5_file(path: Path) -> Path:
    return path.with_name(path.name + ".md5")


def as_bisync_stored(path: Path) -> None:
    """The md5 bisync writes next to its filters file at a resync: hex digits, no newline."""
    md5_file(path).write_text(hashlib.md5(path.read_bytes()).hexdigest())


def older(path: Path) -> None:
    """As if written an hour ago."""
    then = time.time() - 3600
    os.utime(path, (then, then))


def break_filters_txt(how: str) -> None:
    p = paths.filters_file()
    if how == "deleted":
        p.unlink()
    elif how == "a dangling symlink":
        p.unlink()
        p.symlink_to(p.parent / "nowhere.txt")
    else:
        p.chmod(0)


class HandedToRclone(MockedJobs):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.compiled = paths.rclone_filters_file("a")

    def md5_of_compiled(self) -> str:
        return md5_file(self.compiled).read_text()

    async def test_rclone_reads_the_compiled_rules(self) -> None:
        params = await self.start()
        self.assertEqual(params["filtersFile"], str(self.compiled))
        self.assertEqual(
            self.compiled.read_text(), compile_rules(self.d._global_filters)
        )
        self.assertEqual(
            paths.filters_file().read_text(),
            config.DEFAULT_FILTERS,
            "the user's file is left as it was",
        )

    async def test_a_link_in_its_place_is_replaced_not_followed(self) -> None:
        """guacd's own files in its state directory: a symlink planted there is not a way
        to write elsewhere, nor to chmod the directory it points into."""
        self.compiled.parent.mkdir(parents=True, exist_ok=True)
        outside = self.compiled.parent.parent / "outside"
        outside.mkdir(mode=0o755)
        victim = outside / "victim.txt"
        victim.write_text("mine\n")
        for path in (self.compiled, md5_file(self.compiled)):
            path.unlink(missing_ok=True)
            path.symlink_to(victim)
        as_bisync_stored(paths.filters_file())
        await self.start()
        self.assertEqual(victim.read_text(), "mine\n")
        self.assertEqual(outside.stat().st_mode & 0o777, 0o755)
        self.assertFalse(self.compiled.is_symlink())
        self.assertFalse(md5_file(self.compiled).is_symlink())

    async def test_a_folder_s_own_list_is_not_written_through_a_link(self) -> None:
        self.f.excludes = ["node_modules"]
        own = self.d._filters_of(self.f)[0]
        own.parent.mkdir(parents=True, exist_ok=True)
        victim = own.parent.parent / "victim.txt"
        victim.write_text("mine\n")
        own.unlink(missing_ok=True)
        own.symlink_to(victim)
        self.f.filters_md5 = filters.digest(self.d._filters_of(self.f)[1])
        await self.start()
        self.assertEqual(victim.read_text(), "mine\n")
        self.assertFalse(own.is_symlink())

    async def test_an_updated_folder_carries_on_without_a_resync(self) -> None:
        # What the previous version left: bisync's md5 of filters.txt itself
        as_bisync_stored(paths.filters_file())
        params = await self.start()
        self.assertNotIn("resync", params)
        self.assertEqual(
            self.md5_of_compiled(), hashlib.md5(self.compiled.read_bytes()).hexdigest()
        )

    async def test_a_filters_txt_with_windows_line_ends_carries_on_too(self) -> None:
        paths.filters_file().write_bytes(
            config.DEFAULT_FILTERS.replace("\n", "\r\n").encode()
        )
        as_bisync_stored(paths.filters_file())
        self.d._read_global_filters()
        self.f.filters_md5 = self.d._global_md5
        params = await self.start()
        self.assertNotIn("resync", params)
        self.assertEqual(
            self.md5_of_compiled(), hashlib.md5(self.compiled.read_bytes()).hexdigest()
        )

    async def test_a_folder_with_its_own_list_carries_on_too(self) -> None:
        self.f.excludes = ["*.log", "*.aux", "build/"]
        own = paths.folder_filters_file("a")
        config.write_text_atomic(own, filters.override_text(self.f.excludes))
        as_bisync_stored(own)
        self.f.filters_md5 = filters.digest(own.read_text())
        params = await self.start()
        self.assertNotIn("resync", params)
        self.assertIn("- {*.log,*.aux}\n", self.compiled.read_text())
        self.assertEqual(
            self.md5_of_compiled(), hashlib.md5(self.compiled.read_bytes()).hexdigest()
        )

    async def test_rules_bisync_never_resynced_with_keep_its_old_md5(self) -> None:
        # The previous version's filters.txt.md5 is for other rules: an edit no sync used yet
        config.write_text_atomic(paths.filters_file(), "- *.old\n")
        as_bisync_stored(paths.filters_file())
        config.write_text_atomic(paths.filters_file(), config.DEFAULT_FILTERS)
        await self.start()
        self.assertFalse(md5_file(self.compiled).exists())

    async def test_rules_put_back_after_a_failed_resync_still_need_one(self) -> None:
        # A resync with other rules stored their md5 and failed; the rules were then put back
        config.write_text_atomic(self.compiled, compile_rules("- *.new\n"))
        as_bisync_stored(self.compiled)
        stored = self.md5_of_compiled()
        await self.start()
        self.assertEqual(self.md5_of_compiled(), stored, "bisync refuses: a repair")

    async def test_the_same_rules_compiled_differently_need_no_resync(self) -> None:
        # Written by a version that merged less: the same rules digest in the header
        old = compile_rules(self.d._global_filters).replace(
            "- {.~lock.*#,~$*,", "- .~lock.*#\n- {~$*,"
        )
        config.write_text_atomic(self.compiled, old)
        as_bisync_stored(self.compiled)
        params = await self.start()
        self.assertNotIn("resync", params)
        self.assertEqual(
            self.compiled.read_text(), compile_rules(self.d._global_filters)
        )
        self.assertEqual(
            self.md5_of_compiled(), hashlib.md5(self.compiled.read_bytes()).hexdigest()
        )

    async def test_filters_txt_that_cant_be_read_stops_the_sync(self) -> None:
        for how in ("deleted", "a dangling symlink", "unreadable"):
            with self.subTest(how):
                config.write_text_atomic(paths.filters_file(), config.DEFAULT_FILTERS)
                break_filters_txt(how)
                self.d._global_filters_changed()
                with self.assertRaises(OSError) as e:
                    await self.d._start_sync(self.f)
                self.assertEqual(e.exception.filename, str(paths.filters_file()))
                self.rc_mock.assert_not_called()
                paths.filters_file().unlink(missing_ok=True)

    async def test_bytes_rclone_reads_otherwise_go_to_rclone_unchanged(self) -> None:
        for name, data in (
            ("a lone CR", b"- a.log\r- b.log\n"),
            ("a cut multi-byte character", b"- a\xe2\x82b\n- *.tmp\n"),
        ):
            with self.subTest(name):
                paths.filters_file().write_bytes(data)
                self.d._global_filters_changed()
                params = await self.start()
                self.assertEqual(params["filtersFile"], str(self.compiled))
                self.assertEqual(self.compiled.read_bytes(), data)
                self.assertEqual(paths.filters_file().read_bytes(), data)

    async def test_a_failed_start_logs_one_line_until_it_changes(self) -> None:
        break_filters_txt("deleted")
        self.d._global_filters_changed()
        self.d.engine_state = "running"
        with self.assertLogs("guac", "WARNING") as logged:
            for _ in range(3):
                self.f.next_due = self.f.retry_at = 0
                await self.d._start_due_folders()
        self.assertEqual(len(logged.records), 1)
        self.assertEqual(logged.records[0].levelname, "WARNING")
        self.assertIsNone(logged.records[0].exc_info)
        self.assertIn(str(paths.filters_file()), logged.output[0])

    async def test_a_start_that_times_out_says_so(self) -> None:
        self.d._start_sync = AsyncMock(side_effect=asyncio.TimeoutError())
        self.d.engine_state = "running"
        self.f.next_due = 0
        with self.assertLogs("guac", "WARNING") as logged:
            await self.d._start_due_folders()
        self.assertEqual(self.f.error, f"{self.f.local} did not respond")
        self.assertEqual(len(logged.records), 1)
        self.assertIn("did not respond", logged.output[0])

    async def test_the_old_version_resyncing_in_between_costs_one_repair(self) -> None:
        await self.start()
        as_bisync_stored(self.compiled)
        stored = self.md5_of_compiled()
        # The previous version ran meanwhile: an edit, and its resync with filters.txt itself
        text = config.DEFAULT_FILTERS + "- *.log\n"
        config.write_text_atomic(paths.filters_file(), text)
        as_bisync_stored(paths.filters_file())
        self.d._read_global_filters()
        self.f.filters_md5 = self.d._global_md5
        params = await self.start()
        self.assertNotIn("resync", params)
        self.assertIn("*.log}", self.compiled.read_text())
        self.assertEqual(self.md5_of_compiled(), stored, "bisync refuses: a repair")

    async def test_a_crash_between_the_two_writes_needs_no_resync(self) -> None:
        text = compile_rules(self.d._global_filters)
        as_bisync_stored(paths.filters_file())
        for crashed in ("before the md5", "before the file"):
            with self.subTest(crashed):
                self.compiled.unlink(missing_ok=True)
                md5_file(self.compiled).unlink(missing_ok=True)
                if crashed == "before the md5":
                    config.write_text_atomic(self.compiled, text)
                else:
                    md5_file(self.compiled).parent.mkdir(parents=True, exist_ok=True)
                    md5_file(self.compiled).write_text(
                        hashlib.md5(text.encode()).hexdigest()
                    )
                params = await self.start()
                self.assertNotIn("resync", params)
                self.assertEqual(self.compiled.read_text(), text)
                self.assertEqual(
                    self.md5_of_compiled(), hashlib.md5(text.encode()).hexdigest()
                )


@unittest.skipUnless(shutil.which("rclone"), "real-job coverage needs rclone")
class RealBisyncHandover(RecoverySandbox):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.compiled = paths.rclone_filters_file("a")
        self.f.initialized = False
        (self.cloud / "a.md").write_text("a\n")
        (self.cloud / "b.tmp").write_text("never synced\n")
        await self.sync()
        self.assertEqual(self.state()["state"], "synced")

    async def sync(self) -> None:
        self.assertTrue(await self.d._start_sync(self.f))
        deadline = time.monotonic() + 20
        while self.f.job_id and time.monotonic() < deadline:
            await self.d._poll_job(self.f)
            await asyncio.sleep(0.05)
        self.assertFalse(self.f.job_id, "local rclone job timed out")

    async def test_the_first_sync_after_updating_is_an_ordinary_one(self) -> None:
        # The folder as the previous version left it: bisync read filters.txt itself
        self.compiled.unlink()
        md5_file(self.compiled).unlink()
        as_bisync_stored(paths.filters_file())
        (self.local / "c.md").write_text("c\n")
        await self.sync()
        self.assertFalse(self.f.run_resync)
        self.assertEqual(self.state()["state"], "synced")
        self.assertTrue((self.cloud / "c.md").exists())
        self.assertFalse((self.local / "b.tmp").exists(), "still never synced")

    async def test_an_edit_resyncs_once_then_syncs_as_usual(self) -> None:
        text = paths.filters_file().read_text() + "- *.log\n"
        config.write_text_atomic(paths.filters_file(), text)
        self.d._global_filters_changed()
        (self.local / "c.log").write_text("c\n")
        (self.local / "c.md").write_text("c\n")
        await self.sync()
        self.assertTrue(self.f.run_resync)
        self.assertEqual(self.state()["state"], "synced")
        self.assertTrue((self.cloud / "c.md").exists())
        self.assertFalse((self.cloud / "c.log").exists(), "excluded now")
        await self.sync()
        self.assertFalse(self.f.run_resync)
        self.assertEqual(self.state()["state"], "synced")

    async def test_filters_txt_that_cant_be_read_stops_the_sync(self) -> None:
        for how in ("deleted", "a dangling symlink", "unreadable"):
            with self.subTest(how):
                config.write_text_atomic(paths.filters_file(), config.DEFAULT_FILTERS)
                break_filters_txt(how)
                self.d._global_filters_changed()
                self.f.next_due = self.f.retry_at = 0
                self.d.engine_state = "running"
                await self.d._start_due_folders()
                self.assertFalse(self.f.job_id)
                self.assertIn(f"Can't use {paths.filters_file()}", self.f.error)
                self.assertFalse((self.local / "b.tmp").exists(), "never synced")
                paths.filters_file().unlink(missing_ok=True)

    async def test_a_lone_cr_in_filters_txt_means_what_it_meant_to_rclone(self) -> None:
        (self.cloud / "a.log").write_text("v1\n")
        await self.sync()
        # rclone read `- a.log\r- b.log` as one rule, which matches neither file
        data = paths.filters_file().read_bytes() + b"- a.log\r- b.log\n"
        paths.filters_file().write_bytes(data)
        as_bisync_stored(paths.filters_file())
        self.compiled.unlink()
        md5_file(self.compiled).unlink()
        self.d._read_global_filters()
        self.f.filters_md5 = self.d._global_md5
        (self.local / "a.log").write_text("v2\n")
        await self.sync()
        self.assertFalse(self.f.run_resync)
        self.assertEqual(self.state()["state"], "synced")
        self.assertEqual((self.cloud / "a.log").read_text(), "v2\n")

    async def test_a_bad_rule_names_filters_txt(self) -> None:
        text = paths.filters_file().read_text() + "-oops\n"
        config.write_text_atomic(paths.filters_file(), text)
        self.d._global_filters_changed()
        await self.sync()
        shown = self.f.attention + self.f.error
        self.assertIn('"-oops"', shown)
        self.assertIn(str(paths.filters_file()), shown)
        self.assertNotIn(str(self.compiled), shown)

    async def test_the_old_version_resyncing_in_between_costs_one_repair(self) -> None:
        text = paths.filters_file().read_text() + "- *.log\n"
        config.write_text_atomic(paths.filters_file(), text)
        as_bisync_stored(paths.filters_file())
        self.d._read_global_filters()
        self.f.filters_md5 = self.d._global_md5
        await self.sync()
        self.assertEqual(self.f.resync_reason, "recover", "refused: a repair")
        await self.sync()
        self.assertTrue(self.f.run_resync)
        self.assertEqual(self.state()["state"], "synced")
        await self.sync()
        self.assertFalse(self.f.run_resync)
        self.assertEqual(self.state()["state"], "synced")

    async def test_a_future_dated_md5_from_the_previous_version_settles(self) -> None:
        # Left by the previous version while the clock was ahead, then corrected
        self.compiled.unlink()
        md5_file(self.compiled).unlink()
        as_bisync_stored(paths.filters_file())
        ahead = time.time() + 3600
        os.utime(md5_file(paths.filters_file()), (ahead, ahead))
        await self.sync()
        self.assertFalse(self.f.run_resync)
        text = paths.filters_file().read_text() + "- *.log\n"
        config.write_text_atomic(paths.filters_file(), text)
        self.d._global_filters_changed()
        await self.sync()
        self.assertTrue(self.f.run_resync)
        for _ in range(2):
            (self.local / "n.md").write_text(f"{time.time()}\n")
            await self.sync()
            self.assertFalse(self.f.run_resync)
            self.assertEqual(self.state()["state"], "synced")

    async def edit_then_undo_before_guacd_reads_it(self, tmp: int, md: int) -> None:
        """The previous version's md5 of filters.txt is still there; an edit is resynced, then
        undone by hand, and a sync starts before guacd reads the file again."""
        as_bisync_stored(paths.filters_file())
        older(md5_file(paths.filters_file()))
        original = paths.filters_file().read_text()
        for i in range(tmp):
            (self.local / f"x{i}.tmp").write_text(f"{i}\n")
        for i in range(md):
            (self.local / f"n{i}.md").write_text(f"{i}\n")
        config.write_text_atomic(
            paths.filters_file(), original.replace("- *.tmp\n", "")
        )
        self.d._global_filters_changed()
        await self.sync()
        self.assertTrue(self.f.run_resync)
        config.write_text_atomic(paths.filters_file(), original)
        (self.local / "c.md").write_text("c\n")
        await self.sync()

    async def test_an_edit_undone_unseen_is_never_an_ordinary_sync(self) -> None:
        await self.edit_then_undo_before_guacd_reads_it(tmp=1, md=10)
        self.assertFalse(
            not self.f.run_resync and self.state()["state"] == "synced",
            "an ordinary sync with rules other than its last resync's",
        )
        self.assertTrue((self.cloud / "x0.tmp").exists())
        self.assertTrue((self.local / "x0.tmp").exists())

    async def test_an_edit_undone_unseen_doesnt_stop_the_folder(self) -> None:
        # Most files newly excluded: an ordinary sync would count them as deleted
        await self.edit_then_undo_before_guacd_reads_it(tmp=6, md=0)
        self.assertEqual(self.f.attention, "", "a repair, by itself")

    async def test_a_lone_cr_put_back_is_refused(self) -> None:
        base = paths.filters_file().read_bytes()
        lf, cr = base + b"- a.log\n- b.log\n", base + b"- a.log\r- b.log\n"
        for data in (lf, cr, lf, cr):
            paths.filters_file().write_bytes(data)
            self.d._global_filters_changed()
            await self.sync()
            first = (self.f.run_resync, self.state()["state"])
            for _ in range(3):
                if not self.f.resync_reason:
                    break
                await self.sync()
            await self.sync()
        self.assertNotEqual(first, (False, "synced"), "CR rules taken on LF listings")


if __name__ == "__main__":
    unittest.main()
