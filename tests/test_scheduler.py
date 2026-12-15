#!/usr/bin/env python3
"""When folders kept local sync: settling edits, retries, sync now, pausing.

python3 tests/test_scheduler.py
"""

import sys
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from guac.daemon import (
    CHANGED_RETRY,
    DEBOUNCE,
    MAX_DIRTY_WAIT,
    Folder,
    UserError,
)

from tests.recovery_sandbox import (
    BROKEN,
    CHANGED_MID_COPY,
    UNREACHABLE,
    SchedulerJobs,
)


class SyncHandling(SchedulerJobs):
    """What a folder does when syncing can't happen, and what it tells you meanwhile."""

    async def test_network_failure_waits_without_asking_for_attention(self) -> None:
        await self.lose_network()
        self.assertEqual(self.state()["state"], "waiting")
        summary = self.d.build_state()["summary"]
        self.assertEqual(summary["attention"], 0, "nothing here needs the user")
        self.assertEqual(summary["waitingNetwork"], 1)
        self.assertFalse(self.d._folder_due(self.f, time.time()))
        self.assertTrue(self.d._folder_due(self.f, self.f.retry_at + 1))
        # Still waiting, not "synced", between the retry time and the retry finishing
        self.f.retry_at = time.time() - 1
        self.assertEqual(self.state()["state"], "waiting")

    async def test_token_refresh_cut_off_by_the_network_does_not_ask_to_reconnect(
        self,
    ) -> None:
        await self.start()
        await self.finish(
            self.failed_job(
                "couldn't find root directory ID: couldn't fetch token: "
                'Post "https://oauth2.googleapis.com/token": remote error: tls: handshake failure'
            )
        )
        self.assertFalse(self.f.attention)
        self.assertEqual(self.state()["errorKind"], "network")
        self.assertEqual(self.state()["state"], "waiting")

    async def test_stale_lock_waits_without_asking_for_attention(self) -> None:
        await self.start()
        await self.finish(self.failed_job("prior lock file found"))
        self.assertEqual(self.state()["state"], "waiting")
        self.assertEqual(self.state()["errorKind"], "lock")
        summary = self.d.build_state()["summary"]
        self.assertEqual(summary["attention"], 0)
        self.assertEqual(summary["waitingNetwork"], 0, "the network is fine")

    async def test_failures_with_something_to_do_still_show(self) -> None:
        for error, kind in (
            ("googleapi: Error 403: Quota exceeded (rateLimitExceeded)", "rate"),
            ("Failed to copy: no space left on device", "other"),
        ):
            with self.subTest(kind=kind):
                await self.start()
                await self.finish(self.failed_job(error))
                self.assertEqual(self.state()["state"], "error")
                self.assertEqual(self.d.build_state()["summary"]["attention"], 1)

    async def test_wrong_route_check_cannot_stall_a_folder(self) -> None:
        # VPN and policy-routing setups have no default route in the main table: the route
        # stays "down" forever, so a network failure must keep being retried on its own
        self.d.online = False
        await self.lose_network()
        self.assertTrue(self.d._folder_due(self.f, self.f.retry_at + 1))
        self.f.retry_at = self.f.next_due = 0
        started = await self.scheduler_pass()
        started.assert_awaited_once_with(self.f)

    async def test_a_retry_happens_when_it_says_it_does(self) -> None:
        # Started by a local edit, so the timer is minutes away
        self.f.next_due = time.time() + 3600
        await self.lose_network()
        self.assertLess(self.f.next_due, time.time() + 60)
        self.assertTrue(self.d._folder_due(self.f, self.f.retry_at + 1))
        self.assertEqual(self.state()["nextSync"], int(self.f.retry_at))

    async def test_lost_connection_is_not_repaired_with_a_resync(self) -> None:
        # bisync sets the listings aside here, and --recover puts them back on the next run;
        # a resync would bring back whatever was deleted since the last sync
        for cause in (
            "unchunked simple update failed: dial tcp: connection refused",
            "googleapi: Error 403: Quota exceeded (rateLimitExceeded)",
        ):
            with self.subTest(cause=cause):
                await self.start()
                await self.finish(
                    self.failed_job(
                        f"Bisync critical error: {cause}\n"
                        "Bisync aborted. Must run --resync to recover."
                    )
                )
                self.assertEqual(self.f.resync_reason, "")
                self.assertNotIn("resync", await self.start())
                await self.finish({"success": True})

    async def test_missing_backups_still_repair_after_the_retry(self) -> None:
        await self.lose_network()
        await self.start()
        await self.finish(self.failed_job(BROKEN))
        self.assertEqual(self.f.resync_reason, "recover")
        self.assertFalse(self.f.attention)

    async def test_why_a_folder_waits_outlives_a_restart(self) -> None:
        await self.lose_network()
        restored = self.new_daemon()
        f = restored.folders["a"]
        self.assertEqual(restored._folder_state(f, time.time())["state"], "waiting")

    async def test_sync_now_retries_a_waiting_folder_at_once(self) -> None:
        self.d.online = False
        await self.lose_network()
        await self.d.cmd_sync_now({"id": "a"})
        self.assertFalse(self.f.error_kind)
        started = await self.scheduler_pass()
        started.assert_awaited_once_with(self.f)

    async def test_sync_now_does_not_wait_for_edits_to_settle(self) -> None:
        self.f.next_due = time.time() + 3600
        self.d._mark_folder_dirty(self.f, time.time())
        self.assertFalse(self.d._folder_due(self.f, time.time()), "it would by itself")
        await self.d.cmd_sync_now({"id": "a"})
        started = await self.scheduler_pass()
        started.assert_awaited_once_with(self.f)

    async def test_no_route_retries_rarely_until_it_comes_back(self) -> None:
        self.d.online = False
        await self.lose_network()
        self.assertEqual(self.f.backoff, 600)
        self.assertEqual(self.d._folder_due_at(self.f, 0.0), self.f.retry_at)
        with patch("guac.daemon.util.has_default_route", return_value=True):
            self.d.engine_state = "stopped"
            await self.d._tick()
        self.assertTrue(self.d.online)
        self.assertLessEqual(self.f.retry_at, time.time() + 10)
        self.assertEqual(self.f.backoff, 0)

    async def test_scheduler_sleeps_through_folders_that_cannot_run(self) -> None:
        self.f.next_due = 0
        del self.d.remotes["Cloud"]
        self.assertGreater(self.d._scheduler_sleep(time.time()), 1.0)

    async def test_failed_sync_keeps_changes_waiting(self) -> None:
        self.d._mark_folder_dirty(self.f, time.time())
        self.assertTrue(self.state()["localChanges"])
        await self.start()
        self.assertFalse(self.state()["localChanges"], "they are on their way")
        await self.finish(self.failed_job(UNREACHABLE))
        self.assertTrue(self.state()["localChanges"], "they did not get there")
        self.assertFalse(self.d._folder_due(self.f, time.time()), "backoff still rules")
        self.f.retry_at = 0
        await self.start()
        await self.finish({"success": True})
        self.assertFalse(self.state()["localChanges"])

    async def test_changes_seen_during_a_failed_sync_are_kept(self) -> None:
        await self.start()
        self.d._mark_folder_dirty(self.f, time.time())
        await self.finish(self.failed_job(UNREACHABLE))
        self.assertTrue(self.f.dirty_since)

    async def test_a_file_that_keeps_changing_waits_and_says_so(self) -> None:
        delays = []
        for _ in range(6):
            await self.start()
            await self.finish(self.failed_job("bisync aborted", CHANGED_MID_COPY))
            delays.append(self.f.backoff)
        self.assertEqual(delays, [10, 20, 40, 80, 160, 300])
        self.assertEqual(self.state()["state"], "waiting")
        self.assertEqual(self.state()["errorKind"], "busy")
        self.assertIn("notes/today.md", self.f.error)
        summary = self.d.build_state()["summary"]
        self.assertEqual(summary["attention"], 0, "nothing here needs the user")
        self.assertEqual(summary["waitingNetwork"], 0, "the network is fine")
        # Still failing at the longest wait: never quiet, or the cloud changes the file
        await self.start()
        await self.finish(self.failed_job("bisync aborted", CHANGED_MID_COPY))
        self.assertEqual(self.f.backoff, 300)
        self.assertEqual(self.state()["state"], "error")
        self.assertEqual(self.state()["errorKind"], "changing")
        self.assertIn("notes/today.md", self.f.error)
        self.assertEqual(self.d.build_state()["summary"]["attention"], 1)
        self.assertFalse(self.f.attention, "still retried, never stopped")
        self.f.retry_at = 0
        await self.start()
        await self.finish({"success": True})
        self.assertEqual((self.f.backoff, self.f.error), (0, ""))
        self.assertEqual(self.state()["state"], "synced")

    async def test_a_long_network_wait_does_not_count_as_files_changing(self) -> None:
        self.d.online = False
        await self.lose_network()
        self.assertEqual(self.f.backoff, 600)
        self.f.retry_at = 0
        await self.start()
        await self.finish(self.failed_job("bisync aborted", CHANGED_MID_COPY))
        self.assertEqual(self.f.backoff, CHANGED_RETRY)
        self.assertEqual((self.f.error, self.state()["state"]), ("", "synced"))

    async def test_edits_stay_waiting_when_one_changed_mid_copy(self) -> None:
        self.d._mark_folder_dirty(self.f, time.time())
        await self.start()
        await self.finish(self.failed_job("bisync aborted", CHANGED_MID_COPY))
        self.assertTrue(self.state()["localChanges"], "they did not all get there")
        self.assertEqual(self.state()["state"], "changes")

    async def test_the_retry_waits_for_edits_to_settle(self) -> None:
        self.d._mark_folder_dirty(self.f, time.time())
        await self.start()
        await self.finish(self.failed_job("bisync aborted", CHANGED_MID_COPY))
        due = self.f.retry_at
        self.assertTrue(self.d._folder_due(self.f, due + 1), "nothing new since")
        self.d._mark_folder_dirty(self.f, due)  # still typing when it falls due
        self.assertFalse(self.d._folder_due(self.f, due + 1))
        self.assertEqual(self.d._folder_due_at(self.f, due + 1), due + DEBOUNCE)
        self.assertTrue(self.d._folder_due(self.f, due + DEBOUNCE))

    async def test_a_long_retry_waits_for_edits_to_settle_too(self) -> None:
        # Edits began long before the retry: the most it waits counts from the retry
        self.f.error_kind, self.f.backoff = "busy", 20
        self.d._mark_folder_dirty(self.f, time.time())
        await self.start()
        await self.finish(self.failed_job("bisync aborted", CHANGED_MID_COPY))
        self.assertEqual(self.f.backoff, 40)
        due = self.f.retry_at
        self.d._mark_folder_dirty(self.f, due - 1)  # still typing when it falls due
        self.assertFalse(self.d._folder_due(self.f, due))
        self.assertEqual(self.d._folder_due_at(self.f, due), due - 1 + DEBOUNCE)
        self.assertTrue(self.d._folder_due(self.f, due - 1 + DEBOUNCE))
        for t in range(0, int(MAX_DIRTY_WAIT), 2):
            self.d._mark_folder_dirty(self.f, due + t)
        self.assertFalse(self.d._folder_due(self.f, due + MAX_DIRTY_WAIT - 1))
        self.assertEqual(self.d._folder_due_at(self.f, due), due + MAX_DIRTY_WAIT)
        self.assertTrue(self.d._folder_due(self.f, due + MAX_DIRTY_WAIT))

    async def test_sync_now_during_a_sync_runs_again_at_once(self) -> None:
        await self.start()
        self.d._mark_folder_dirty(self.f, time.time())  # what the user just changed
        await self.d.cmd_sync_now({"id": "a"})
        self.assertTrue(self.f.rerun)
        await self.finish({"success": True})
        self.assertTrue(self.d._folder_due(self.f, time.time()))

    async def test_resolving_a_folder_does_not_wait_for_edits_to_settle(self) -> None:
        for action in ("resync", "force", "dismiss"):
            with self.subTest(action=action):
                self.f.initialized, self.f.resync_reason = True, ""
                self.f.force_next = False
                self.d._folder_attention(self.f, "safety", "Check both copies")
                self.d._mark_folder_dirty(self.f, time.time())
                await self.d.cmd_resolve({"id": "a", "action": action})
                self.assertTrue(self.d._folder_due(self.f, time.time()))
                self.f.dirty_since = 0

    async def test_a_pending_resync_waits_for_edits_to_settle(self) -> None:
        now = time.time()
        self.f.resync_reason = "recover"
        self.assertTrue(self.d._folder_due(self.f, now), "nothing to wait for")
        self.d._mark_folder_dirty(self.f, now)
        self.assertFalse(self.d._folder_due(self.f, now + 1))
        self.assertEqual(self.d._folder_due_at(self.f, now + 1), now + DEBOUNCE)
        self.assertTrue(self.d._folder_due(self.f, now + DEBOUNCE))
        # Held back no longer than local edits ever are
        for t in range(1, int(MAX_DIRTY_WAIT), 2):
            self.d._mark_folder_dirty(self.f, now + t)
        self.assertFalse(self.d._folder_due(self.f, now + MAX_DIRTY_WAIT - 1))
        self.assertTrue(self.d._folder_due(self.f, now + MAX_DIRTY_WAIT))

    async def test_lost_worker_backs_off_and_says_so_when_it_repeats(self) -> None:
        delays = []
        for _ in range(4):
            await self.start()
            self.d.workers.pop("a", None)
            await self.d._poll_job(self.f)
            self.assertFalse(self.f.job_id)
            delays.append(self.f.backoff)
        self.assertEqual(delays, [5, 10, 20, 40])
        self.assertEqual(self.state()["state"], "error")
        self.assertIn("rclone", self.f.error)
        self.f.retry_at = 0
        await self.start()
        await self.finish({"success": True})
        self.assertEqual((self.f.backoff, self.f.error), (0, ""))

    async def test_one_lost_worker_is_not_worth_showing(self) -> None:
        await self.start()
        await self.d._poll_job(self.f)
        self.assertEqual(self.f.backoff, 5)
        self.assertEqual(self.f.error, "")

    async def test_lost_worker_keeps_changes_waiting(self) -> None:
        self.d._mark_folder_dirty(self.f, time.time())
        await self.start()
        await self.d._poll_job(self.f)
        self.assertTrue(self.state()["localChanges"])

    async def test_an_edit_while_the_sync_starts_is_not_lost(self) -> None:
        async def rc(method: str, params: dict, **kw: object) -> dict:
            if method == "sync/bisync":
                # Saved after bisync may have listed it, before guacd heard the job started
                self.d._mark_folder_dirty(self.f, time.time())
            return {"jobid": 1}

        self.rc_mock.side_effect = rc
        await self.start()
        await self.finish({"success": True})
        self.assertTrue(self.f.dirty_since, "another sync follows")

    async def test_restored_local_folder_is_watched_again(self) -> None:
        watch = self.d._watch_folder = Mock()
        self.f.watching = False
        self.d._folder_attention(self.f, "missing_local", "Restore it")
        await self.d.cmd_resolve({"id": "a", "action": "resync"})
        await self.start()
        await self.finish({"success": True})
        watch.assert_called_once_with(self.f)

    async def test_watching_folder_is_left_alone(self) -> None:
        watch = self.d._watch_folder = Mock()
        self.f.watching = self.f.watch_complete = True
        await self.start()
        await self.finish({"success": True})
        watch.assert_not_called()

    async def test_sync_now_is_honest_about_a_folder_it_cannot_sync(self) -> None:
        self.d._folder_attention(self.f, "safety", "Check both copies")
        with self.assertRaisesRegex(UserError, "needs attention"):
            await self.d.cmd_sync_now({"id": "a"})
        reply = await self.d.cmd_sync_now({})
        self.assertIn("needs attention", reply["message"])
        self.assertNotIn("Syncing now", reply["message"])

    async def test_sync_all_counts_what_it_skipped(self) -> None:
        other = Folder("b", "Cloud", "other", str(self.root / "other"))
        self.d.folders[other.id] = other
        other.paused = True
        third = Folder("c", "Cloud", "third", str(self.root / "third"))
        self.d.folders[third.id] = third
        self.d._folder_attention(third, "safety", "Check both copies")
        reply = await self.d.cmd_sync_now({})
        self.assertEqual(reply["message"], "Syncing now (1 paused, 1 needs attention)")


if __name__ == "__main__":
    unittest.main(verbosity=2)
