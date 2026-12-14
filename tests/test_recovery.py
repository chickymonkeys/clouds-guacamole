#!/usr/bin/env python3
"""Bisync recovery regressions: how a failed sync is read, and what the folder does next.

python3 tests/test_recovery.py
"""

import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from guac import paths
from guac.daemon import (
    CHANGED_MAX_BACKOFF,
    CHANGED_RETRY,
    Folder,
    UserError,
)

from tests.recovery_sandbox import (
    BROKEN,
    CHANGED_MID_COPY,
    CONFLICT,
    UNREACHABLE,
    UNREADABLE_TOO,
    MockedJobs,
)


class FailureTransitions(MockedJobs):
    async def test_safety_stop_resync_and_force_are_distinct(self) -> None:
        for message, code in (
            ("Safety abort: too many deletes. Run with --force", "safety"),
            ("Cannot sync to an empty directory", "empty"),
        ):
            for action in ("resync", "force"):
                with self.subTest(code=code, action=action):
                    self.f.resync_reason = ""
                    self.f.initialized = True
                    await self.start()
                    await self.finish(self.failed_job(message, BROKEN))
                    self.assertEqual(self.state()["attentionCode"], code)
                    self.assertFalse(self.d._folder_due(self.f, time.time() + 3600))
                    self.d._persist_all_folders()
                    restored = self.new_daemon().folders["a"]
                    self.assertEqual(restored.attention_code, code)
                    await self.d.cmd_resolve({"id": "a", "action": action})
                    params = await self.start()
                    self.assertEqual(bool(params.get("resync")), action == "resync")
                    self.assertEqual(bool(params.get("force")), action == "force")
                    if action == "resync":
                        self.assertEqual(params["resyncMode"], "newer")
                    await self.finish({"success": True})
                    self.assertEqual(self.state()["state"], "synced")
                    params = await self.start()
                    self.assertNotIn("force", params, "force applies to one job only")
                    await self.finish({"success": True})

    async def test_one_automatic_repair_then_actionable_failure(self) -> None:
        await self.start()
        await self.finish(self.failed_job(BROKEN))
        self.assertEqual(self.state()["state"], "pending")
        self.assertTrue(self.state()["resync"])
        self.assertGreater(self.f.retry_at, time.time())
        self.assertFalse(self.d._folder_due(self.f, time.time()))
        self.assertEqual(self.f.resync_reason, "recover")
        restored = self.new_daemon().folders["a"]
        self.assertEqual(restored.resync_reason, "recover")
        await self.start()
        await self.finish(self.failed_job(BROKEN))
        self.assertEqual(self.state()["attentionCode"], "resync_failed")
        self.assertIn("Resync", self.f.attention)
        self.assertFalse(self.d._folder_due(self.f, time.time() + 3600))
        restored = self.new_daemon().folders["a"]
        self.assertEqual(restored.attention_code, "resync_failed")
        await self.d.cmd_resolve({"id": "a", "action": "resync"})
        params = await self.start()
        self.assertTrue(params["resync"])
        self.assertNotIn("force", params)
        await self.finish({"success": True})
        self.assertEqual(self.state()["state"], "synced")

    async def test_repair_success_followed_by_broken_listings_does_not_loop(
        self,
    ) -> None:
        await self.start()
        await self.finish(self.failed_job(BROKEN))
        await self.start()
        await self.finish({"success": True})
        self.assertTrue(self.f.recovery_attempted)
        # A restart must not buy another automatic repair before normal sync succeeds.
        self.d._persist_all_folders()
        restored = self.new_daemon()
        self.assertTrue(restored.folders["a"].recovery_attempted)
        await restored._finish_sync(restored.folders["a"], self.failed_job(BROKEN))
        self.assertEqual(restored.folders["a"].attention_code, "resync_failed")

    async def test_ordinary_success_rearms_automatic_recovery(self) -> None:
        self.f.recovery_attempted = True
        await self.start()
        await self.finish({"success": True})
        self.assertFalse(self.f.recovery_attempted)
        await self.start()
        await self.finish(self.failed_job(BROKEN))
        self.assertEqual(self.f.resync_reason, "recover")
        self.assertFalse(self.f.attention)

    async def test_missing_listings_override_resilient_retryable_footer(self) -> None:
        await self.start()
        await self.finish(
            self.failed_job(
                "bisync aborted",
                "Bisync critical error: cannot find prior Path1 or Path2 listings\n"
                "Bisync aborted. Error is retryable without --resync due to --resilient mode.",
            )
        )
        self.assertEqual(self.f.resync_reason, "recover")
        self.assertFalse(self.f.attention)

    async def test_unusable_listing_backups_repair_once_instead_of_looping(
        self,
    ) -> None:
        # What --recover prints when the backups it falls back to disagree, for instance on a
        # name stored NFC in the cloud and NFD on disk. Every retry would read them again.
        unusable = (
            "NOTICE: Listings not found. Reverting to prior backup as --recover is set.\n"
            "ERROR : -   Path1 file not found in Path2   - Data/données.dta\n"
            "ERROR : -   Path2 file not found in Path1   - Data/données.dta\n"
            "ERROR : Bisync critical error: path1 and path2 are out of sync, "
            "run --resync to recover\n"
            "ERROR : Bisync aborted. Error is retryable without --resync due to --resilient mode."
        )
        await self.start()
        await self.finish(self.failed_job("bisync aborted", unusable))
        self.assertEqual(self.f.resync_reason, "recover")
        self.assertFalse(self.f.attention)
        self.assertFalse(self.f.error)
        params = await self.start()
        self.assertTrue(params["resync"])
        self.assertEqual(params["resyncMode"], "newer")
        await self.finish(self.failed_job("bisync aborted", unusable))
        self.assertEqual(self.f.attention_code, "resync_failed")
        self.assertIn("out of sync", self.f.attention)
        self.assertFalse(self.d._folder_due(self.f, time.time() + 3600))

    async def test_repair_cause_is_preserved_in_long_output(self) -> None:
        await self.start()
        await self.finish(
            self.failed_job(
                "bisync aborted",
                "Bisync critical error: cannot find prior Path1 or Path2 listings\n"
                + "listing diagnostic\n" * 500
                + "Bisync aborted. Error is retryable without --resync due to --resilient mode.",
            )
        )
        self.assertEqual(self.f.resync_reason, "recover")
        await self.start()
        await self.finish(self.failed_job(BROKEN))
        self.assertEqual(self.f.attention_code, "resync_failed")
        self.assertIn("cannot find prior", self.f.attention)

    async def test_network_error_outside_critical_line_during_repair_is_retried(
        self,
    ) -> None:
        self.f.resync_reason = "recover"
        await self.start()
        await self.finish(
            self.failed_job(
                "dial tcp: connection reset by peer",
                "Bisync critical error: failed to sync directories\nMust run --resync to recover.",
            )
        )
        self.assertFalse(self.f.attention)
        self.assertEqual(self.f.error_kind, "network")
        self.assertGreater(self.f.retry_at, time.time())

    async def test_permanent_error_during_resync_stops_retries(self) -> None:
        await self.d.cmd_resolve({"id": "a", "action": "resync"})
        await self.start()
        await self.finish(self.failed_job("Failed to copy: permission denied"))
        self.assertEqual(self.state()["attentionCode"], "resync_failed")
        self.assertIn("permission denied", self.f.attention)
        self.assertFalse(self.d._folder_due(self.f, time.time() + 3600))

    async def test_filter_edit_during_normal_job_does_not_count_as_failed_repair(
        self,
    ) -> None:
        await self.start()
        self.f.excludes = ["*.tmp"]
        self.d._check_filters(self.f)
        self.assertEqual(self.f.resync_reason, "filters")
        self.assertFalse(self.state()["resync"], "report the running job's actual mode")
        await self.finish(self.failed_job(BROKEN))
        self.assertFalse(self.f.attention)
        self.assertEqual(self.f.resync_reason, "recover")
        self.assertTrue((await self.start())["resync"])

    async def test_transient_repair_failures_back_off_without_attention(self) -> None:
        for cause, kind, delay in (
            ("dial tcp: lookup example.invalid: no such host", "network", 30),
            ("googleapi: Error 403: Quota exceeded (rateLimitExceeded)", "rate", 120),
        ):
            with self.subTest(kind=kind):
                self.d.online = True
                self.f.resync_reason = "recover"
                self.f.backoff = 0
                await self.start()
                message = (
                    "Bisync critical error: "
                    + cause
                    + "\nMust run --resync to recover."
                )
                await self.finish(self.failed_job(message))
                self.assertFalse(self.f.attention)
                self.assertEqual(self.f.error_kind, kind)
                self.assertEqual(self.f.backoff, delay)
                self.assertFalse(self.d._folder_due(self.f, time.time()))
                self.assertTrue((await self.start())["resync"])
                await self.finish(self.failed_job(message))
                self.assertEqual(self.f.backoff, delay * 2)
                self.assertFalse(self.f.attention)

    async def test_file_saved_mid_copy_is_retried_with_an_ordinary_sync(self) -> None:
        # An editor's autosave landing during an upload. A resync would meet the same edits
        # mid-copy, fail as a repair and stop the folder
        for error, output in (
            ("bisync aborted", CHANGED_MID_COPY),
            (
                (
                    "Bisync critical error: corrupted on transfer: md5 hashes differ\n"
                    "Bisync aborted. Must run --resync to recover."
                ),
                "",
            ),
        ):
            with self.subTest(error=error[:30]):
                self.f.backoff = 0
                await self.start()
                await self.finish(self.failed_job(error, output))
                self.assertEqual(self.f.resync_reason, "")
                self.assertFalse(self.f.attention)
                self.assertEqual(self.f.error, "", "once is not worth showing")
                self.assertEqual(self.f.backoff, CHANGED_RETRY)
                self.assertFalse(self.d._folder_due(self.f, time.time()))
                self.assertTrue(self.d._folder_due(self.f, self.f.retry_at + 1))
                self.assertNotIn("resync", await self.start())
                await self.finish({"success": True})
                self.assertEqual(self.state()["state"], "synced")

    async def test_file_saved_mid_resync_keeps_the_resync_waiting(self) -> None:
        for reason in ("recover", "manual"):
            with self.subTest(reason=reason):
                self.f.backoff = 0
                if reason == "recover":
                    await self.start()
                    await self.finish(self.failed_job(BROKEN))
                else:
                    await self.d.cmd_resolve({"id": "a", "action": "resync"})
                self.assertEqual(self.f.resync_reason, reason)
                self.assertTrue((await self.start())["resync"])
                await self.finish(self.failed_job("bisync aborted", CHANGED_MID_COPY))
                self.assertFalse(self.f.attention, "not a failed repair")
                self.assertEqual(self.f.resync_reason, reason)
                self.assertFalse(self.d._folder_due(self.f, time.time()))
                self.assertTrue((await self.start())["resync"])
                await self.finish({"success": True})
                self.assertEqual(self.state()["state"], "synced")
                await self.start()
                await self.finish({"success": True})

    async def test_io_errors_without_a_changed_file_still_repair(self) -> None:
        await self.start()
        await self.finish(
            self.failed_job(
                "bisync aborted",
                "ERROR : a.md: Failed to copy: permission denied\n"
                "ERROR : Bisync critical error: not deleting files as there were IO errors\n"
                "ERROR : Bisync aborted. Must run --resync to recover.",
            )
        )
        self.assertEqual(self.f.resync_reason, "recover")
        self.assertEqual(self.f.error_kind, "")

    async def test_a_stopped_sync_carries_on_from_where_it_began(self) -> None:
        work = paths.ensure_private_dir(paths.bisync_dir("a"))
        long_ago = time.time() - 60
        for n in (1, 2):
            (work / f"s.path{n}.lst-err").write_text(f"listing {n}")
            os.utime(work / f"s.path{n}.lst-err", (long_ago, long_ago))
            (work / f"s.path{n}.lst-new").write_text("as the sync began")
        await self.start()
        # Recorded before anything else runs: a sync started meanwhile would read them
        with patch.object(self.d, "fs", AsyncMock()) as fs:
            await self.finish(self.failed_job("bisync aborted", CHANGED_MID_COPY))
        fs.assert_not_awaited()
        self.assertEqual(
            sorted(p.name for p in work.glob("*.lst*")),
            ["s.path1.lst", "s.path1.lst-new", "s.path2.lst", "s.path2.lst-new"],
        )
        # And after a connection lost mid-sync
        for n in (1, 2):
            (work / f"s.path{n}.lst").rename(work / f"s.path{n}.lst-err")
        self.f.retry_at = 0
        await self.start()
        await self.finish(self.failed_job(UNREACHABLE))
        self.assertEqual(len(list(work.glob("*.lst"))), 2)

    async def test_an_error_a_retry_fixed_is_not_why_the_sync_stopped(self) -> None:
        await self.start()
        await self.finish(
            self.failed_job(
                "bisync aborted",
                "ERROR : g.md: Failed to copy: googleapi: Error 503\n"
                "ERROR : notes/today.md: corrupted on transfer: md5 hashes differ\n"
                "NOTICE: copy2to1: Received error: googleapi: Error 503 - retrying as "
                "--resilient is set. Retry 1/3\n"
                "INFO  : g.md: Copied (new)\n"
                "ERROR : notes/today.md: corrupted on transfer: md5 hashes differ\n"
                "ERROR : Bisync critical error: corrupted on transfer: md5 hashes differ\n"
                "ERROR : Bisync aborted. Must run --resync to recover.",
            )
        )
        self.assertEqual(self.f.resync_reason, "", "no resync")
        self.assertEqual((self.f.error, self.f.error_kind), ("", "busy"))

    async def test_another_error_beside_a_changed_file_is_handled_as_before(
        self,
    ) -> None:
        # The file that kept changing isn't what stopped this sync: one that can't be read is,
        # still failing on bisync's last try
        await self.start()
        await self.finish(
            self.failed_job(
                "bisync aborted",
                UNREADABLE_TOO,
            )
        )
        self.assertEqual(self.f.resync_reason, "recover")
        self.assertNotEqual(self.f.error_kind, "busy")
        self.assertTrue((await self.start())["resync"])
        await self.finish(
            self.failed_job(
                "bisync aborted",
                UNREADABLE_TOO,
            )
        )
        self.assertEqual(self.state()["attentionCode"], "resync_failed")

    async def test_an_error_before_a_retry_that_only_repeats_the_consequence(
        self,
    ) -> None:
        # Through rc before the stats group fix, every retry says only "not deleting files":
        # then the earlier tries are all there is to go by, the unreadable file included
        await self.start()
        await self.finish(
            self.failed_job(
                "bisync aborted",
                "ERROR : a.md: Failed to copy: permission denied\n" + CHANGED_MID_COPY,
            )
        )
        self.assertEqual(self.f.resync_reason, "recover")
        self.assertNotEqual(self.f.error_kind, "busy")

    async def test_a_forced_sync_meeting_a_changed_file_is_retried_forced(self) -> None:
        self.f.initialized = True
        self.d._folder_attention(self.f, "safety", "Check both copies")
        await self.d.cmd_resolve({"id": "a", "action": "force"})
        self.assertTrue((await self.start())["force"])
        self.d._mark_folder_dirty(self.f, time.time())
        await self.finish(self.failed_job("bisync aborted", CHANGED_MID_COPY))
        self.assertTrue(self.f.force_next, "Sync anyway still applies")
        due = self.f.retry_at
        self.assertTrue(self.d._folder_due(self.f, due + 1))
        self.d._mark_folder_dirty(self.f, due)
        self.assertFalse(self.d._folder_due(self.f, due + 1), "once edits settle")
        self.assertTrue((await self.start())["force"])
        await self.finish({"success": True})
        self.assertNotIn("force", await self.start(), "and only until it succeeds")
        # Nor for a second retry: by then what it would apply may have changed
        self.f.force_next = True
        self.assertTrue((await self.start())["force"])
        self.d._mark_folder_dirty(self.f, time.time())
        await self.finish(self.failed_job("bisync aborted", CHANGED_MID_COPY))
        self.assertTrue(self.f.force_next)
        self.f.retry_at = 0
        self.assertTrue((await self.start())["force"])
        await self.finish(self.failed_job("bisync aborted", CHANGED_MID_COPY))
        self.assertFalse(self.f.force_next)

    async def test_a_changing_file_after_a_restart_still_waits(self) -> None:
        # A restart or a resume forgets the backoff, not the kind of error
        self.f.error_kind, self.f.backoff = "busy", 0
        await self.start()
        before = time.time()
        await self.finish(self.failed_job("bisync aborted", CHANGED_MID_COPY))
        self.assertEqual(self.f.backoff, CHANGED_RETRY)
        self.assertGreaterEqual(self.f.retry_at, before + CHANGED_RETRY)

    async def test_other_errors_after_a_changing_file_wait_their_own_time(self) -> None:
        for error, kind, delay in (
            (UNREACHABLE, "network", 30),
            (
                "Bisync critical error: googleapi: Error 403: rateLimitExceeded",
                "rate",
                120,
            ),
            ("Bisync critical error: something odd", "other", 60),
        ):
            with self.subTest(kind=kind):
                self.f.error_kind, self.f.backoff = "changing", CHANGED_MAX_BACKOFF
                await self.start()
                await self.finish(self.failed_job(error))
                self.assertEqual(self.f.error_kind, kind)
                self.assertEqual(self.f.backoff, delay)

    async def test_auth_and_lock_errors_are_not_hidden_by_resync_footer(self) -> None:
        await self.start()
        await self.finish(
            self.failed_job('oauth2: "invalid_grant"\nMust run --resync to recover.')
        )
        self.assertEqual(self.state()["attentionCode"], "auth")
        self.assertEqual(self.f.resync_reason, "recover")
        await self.d.cmd_resolve({"id": "a", "action": "resync"})
        await self.start()
        await self.finish(
            self.failed_job("Prior lock file found\nMust run --resync to recover.")
        )
        self.assertFalse(self.f.attention)
        self.assertEqual(self.f.error_kind, "lock")

    async def test_conflicts_survive_failed_sync_and_clear_keeps_files(self) -> None:
        copy = self.local / "one.conflict1.md"
        copy.write_text("other version")
        self.f.conflicts = ["older.conflict1.md"]
        other = Folder("b", "Cloud", "other", str(self.root / "other"))
        self.d.folders[other.id] = other
        await self.start()
        await self.finish(self.failed_job(BROKEN, CONFLICT + CONFLICT))
        self.assertEqual(self.state()["conflicts"], [copy.name, "older.conflict1.md"])
        self.assertEqual(self.state()["conflictCount"], 2)
        self.assertEqual(other.conflicts, [])
        self.assertEqual(self.d.build_state()["summary"]["attention"], 1)
        self.assertEqual(self.new_daemon().folders["a"].conflicts, self.f.conflicts)
        await self.start()
        await self.finish({"success": True})
        self.assertEqual(self.d.build_state()["summary"]["attention"], 1)
        await self.d.cmd_clear_conflicts({"id": "a"})
        self.assertTrue(copy.exists())
        self.assertEqual(self.new_daemon().folders["a"].conflicts, [])
        self.assertEqual(self.d.build_state()["summary"]["attention"], 0)

    async def test_notifications_keep_labels_paths_and_filenames_private(self) -> None:
        # notify-send's argv is readable by other local users; details stay in the panel
        self.f.label = "Private label"
        await self.start()
        await self.finish(self.failed_job(BROKEN, CONFLICT))
        self.local.rmdir()
        await self.d._start_sync(self.f)
        self.assertEqual(self.f.attention_code, "missing_local")
        self.assertIn(str(self.local), self.f.attention)
        self.assertEqual(self.f.conflicts, ["one.conflict1.md"])
        sent = [" ".join(map(str, c.args[1:])) for c in self.d.notify.call_args_list]
        self.assertEqual(len(sent), 2)
        for private in ("Private label", "one.conflict1", str(self.local), "local"):
            for text in sent:
                self.assertNotIn(private, text)

    async def test_paused_attention_remains_in_widget_summary(self) -> None:
        self.d._folder_attention(self.f, "safety", "Check both copies")
        self.f.paused = True
        self.assertEqual(self.state()["state"], "paused")
        self.assertTrue(self.state()["attention"])
        self.assertEqual(self.d.build_state()["summary"]["attention"], 1)

    async def test_force_cannot_silently_turn_into_a_pending_resync(self) -> None:
        self.f.resync_reason = "recover"
        self.d._folder_attention(self.f, "safety", "Check both copies")
        with self.assertRaisesRegex(UserError, "Resync first"):
            await self.d.cmd_resolve({"id": "a", "action": "force"})
        self.assertFalse(self.f.force_next)
        self.assertEqual(self.f.attention_code, "safety")
        await self.d.cmd_resolve({"id": "a", "action": "resync"})
        params = await self.start()
        self.assertTrue(params["resync"])
        self.assertNotIn("force", params)

    async def test_resync_clears_unconsumed_force_and_network_wait(self) -> None:
        self.f.force_next = True
        self.f.error = "dial tcp: connection refused"
        self.f.error_kind = "network"
        await self.d.cmd_resolve({"id": "a", "action": "resync"})
        self.assertFalse(self.f.error)
        self.assertFalse(self.f.error_kind)
        params = await self.start()
        self.assertTrue(params["resync"])
        self.assertNotIn("force", params)


if __name__ == "__main__":
    unittest.main(verbosity=2)
