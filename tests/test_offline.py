#!/usr/bin/env python3
"""Working offline, and a drive or folder coming back: no rclone runs while off.

python3 tests/test_offline.py
"""

import asyncio
import signal
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from guac import config
from guac.daemon import (
    Drive,
    Folder,
    SyncWorker,
    UserError,
)
from guac.rc import RcError

from tests.recovery_sandbox import (
    UNREACHABLE,
    SchedulerJobs,
)


class OfflineSwitch(SchedulerJobs):
    async def switch(self, on: bool) -> str:
        reply = await self.d.cmd_set_setting({"key": "work_offline", "value": on})
        return reply["message"]

    async def settle(self) -> None:
        for _ in range(100):
            if not self.d._tasks:
                return
            await asyncio.sleep(0.01)
        self.fail("what the switch started never finished")

    def running_worker(self) -> Mock:
        """The sync's own rclone, as far as stopping it goes."""
        proc = Mock(returncode=None, wait=AsyncMock(return_value=0))
        self.d.workers["a"] = SyncWorker(proc, Mock())
        return proc


class WorkOffline(OfflineSwitch):
    """Folders on the one switch: no rclone at all until it is turned off."""

    async def test_no_folder_starts_and_each_says_so(self) -> None:
        await self.switch(True)
        self.f.next_due = 0
        self.d._mark_folder_dirty(self.f, time.time() - 60)
        self.assertEqual(self.state()["state"], "offline")
        self.assertTrue(self.state()["localChanges"])
        self.assertFalse(self.d._folder_due(self.f, time.time()))
        self.assertEqual(self.d._folder_due_at(self.f, time.time()), float("inf"))
        (await self.scheduler_pass()).assert_not_awaited()

    async def test_every_way_a_sync_starts_stays_stopped(self) -> None:
        await self.switch(True)
        with self.assertRaisesRegex(UserError, "offline"):
            await self.d.cmd_sync_now({"id": "a"})
        self.assertIn("offline", (await self.d.cmd_sync_now({}))["message"])
        self.d._on_resume()
        self.f.resync_reason = "manual"
        self.f.initialized = False
        (await self.scheduler_pass()).assert_not_awaited()

    async def test_it_outlives_the_daemon_and_changes_waiting_do_too(self) -> None:
        await self.switch(True)
        self.d._mark_folder_dirty(self.f, time.time())
        restarted = self.new_daemon()
        self.assertTrue(restarted.cfg["work_offline"])
        f = restarted.folders["a"]
        self.assertEqual(restarted._folder_state(f, time.time())["state"], "offline")
        self.assertTrue(restarted._folder_state(f, time.time())["localChanges"])

    async def test_changes_already_waiting_are_saved_when_it_goes_on(self) -> None:
        self.d._mark_folder_dirty(self.f, time.time())
        await self.switch(True)
        self.assertTrue(self.new_daemon().folders["a"].dirty_since)

    async def test_turning_it_off_catches_up_without_undoing_a_pause(self) -> None:
        other = Folder("b", "Cloud", "other", str(self.root / "other"), paused=True)
        self.d.folders[other.id] = other
        await self.switch(True)
        self.f.retry_at = time.time() + 600
        self.f.backoff = 600
        self.f.error, self.f.error_kind = "dial tcp: unreachable", "network"
        message = await self.switch(False)
        self.assertIn("catching up", message)
        self.assertIn("1 paused", message)
        self.assertEqual((self.f.retry_at, self.f.backoff, self.f.error), (0, 0, ""))
        self.assertTrue(self.d._folder_due(self.f, time.time()))
        self.assertTrue(other.paused, "a folder's own pause is its own")
        self.assertFalse(self.d._folder_due(other, time.time()))
        spec = self.d.cfg["remotes"]["Cloud"]["folders"][0]
        self.assertFalse(spec["paused"], "the switch never rewrites folders")

    async def test_a_quick_trip_offline_lists_nothing_again(self) -> None:
        """Listing a big folder takes minutes, and on Dropbox a few too many earn a five-minute
        wait. One synced moments ago with no edits has nothing to catch up on."""
        self.f.initialized = True
        due = self.f.next_due = time.time() + 100
        await self.switch(True)
        self.assertEqual(await self.switch(False), "Back online")
        self.assertEqual(self.f.next_due, due, "it keeps its place in the schedule")
        (await self.scheduler_pass()).assert_not_awaited()

    async def test_a_check_that_fell_due_meanwhile_runs_on_return(self) -> None:
        self.f.initialized = True
        self.f.next_due = time.time() + 100
        await self.switch(True)
        self.f.next_due = time.time() - 1
        self.assertEqual(await self.switch(False), "Back online; catching up now")
        (await self.scheduler_pass()).assert_awaited_once()

    async def test_edits_made_offline_go_out_on_return(self) -> None:
        self.f.initialized = True
        self.f.next_due = time.time() + 100
        await self.switch(True)
        self.d._mark_folder_dirty(self.f, time.time())
        self.assertIn("catching up", await self.switch(False))
        self.assertLess(self.d._folder_due_at(self.f, time.time()), self.f.next_due)

    async def test_a_folder_that_was_failing_is_tried_at_once(self) -> None:
        self.f.initialized = True
        self.f.next_due = time.time() + 100
        await self.switch(True)
        self.f.error, self.f.error_kind = "dial tcp: unreachable", "network"
        self.assertIn("catching up", await self.switch(False))
        (await self.scheduler_pass()).assert_awaited_once()

    async def test_a_sync_the_switch_stopped_runs_again_on_return(self) -> None:
        self.f.initialized = True
        self.running_worker()
        await self.start()
        await self.switch(True)
        await self.settle()
        self.assertIn("catching up", await self.switch(False))
        (await self.scheduler_pass()).assert_awaited_once()

    async def test_catching_up_is_an_ordinary_sync(self) -> None:
        await self.switch(True)
        self.d._mark_folder_dirty(self.f, time.time())
        await self.switch(False)
        params = await self.start()
        self.assertNotIn("resync", params)
        self.assertNotIn("force", params)

    async def test_a_sync_under_way_winds_down_and_nothing_restarts_it(self) -> None:
        proc = self.running_worker()
        await self.start()
        await self.d.cmd_sync_now({"id": "a"})
        self.assertTrue(self.f.rerun)
        self.assertIn("under way", await self.switch(True))
        await self.settle()
        proc.send_signal.assert_called_once_with(signal.SIGINT)
        self.assertEqual(self.state()["state"], "offline")
        self.assertFalse(self.d._folder_due(self.f, time.time()), "no rerun afterwards")

    async def test_stopping_never_goes_through_job_stop(self) -> None:
        """It loses the listings: a resync follows, deleted files come back, and on a backend
        without atomic uploads a partial upload replaces the whole file on both sides."""
        self.running_worker()
        await self.start()
        await self.d._cancel_sync(self.f)
        calls = [c.args[0] for c in self.rc_mock.call_args_list]
        self.assertNotIn("job/stop", calls)
        self.assertFalse(self.f.job_id or self.f.stopping)

    async def test_a_sync_that_wont_wind_down_is_ended(self) -> None:
        async def hang() -> None:
            await asyncio.sleep(60)

        proc = self.running_worker()
        proc.wait = hang
        stop_worker = self.d._stop_worker = AsyncMock()
        await self.start()
        await self.d._cancel_sync(self.f, wait=0.01)
        stop_worker.assert_awaited_once_with("a")
        self.assertFalse(self.f.job_id or self.f.stopping)

    async def test_two_stops_at_once_signal_once(self) -> None:
        proc = self.running_worker()
        await self.start()
        await asyncio.gather(self.d._cancel_sync(self.f), self.d._cancel_sync(self.f))
        proc.send_signal.assert_called_once_with(signal.SIGINT)

    async def test_a_sync_winding_down_is_not_read_as_a_failure(self) -> None:
        await self.start()
        self.d._finish_sync = AsyncMock()

        async def stopped_meanwhile(*_args, **_kwargs) -> dict:
            self.f.stopping = True
            return {"finished": True, "success": False, "error": "context canceled"}

        self.running_worker()
        self.rc_mock.side_effect = stopped_meanwhile
        await self.d._poll_job(self.f)
        await self.d._poll_job(self.f)
        self.d._finish_sync.assert_not_awaited()

    async def test_edits_a_stopped_sync_set_out_with_stay_waiting(self) -> None:
        self.running_worker()
        self.d._mark_folder_dirty(self.f, time.time() - 60)
        await self.start()
        await self.switch(True)
        await self.settle()
        self.assertTrue(self.state()["localChanges"])
        self.assertTrue(self.new_daemon().folders["a"].dirty_since)

    async def test_a_sync_that_was_still_starting_is_stopped_too(self) -> None:
        await self.switch(True)
        self.running_worker()
        self.f.job_id = 7
        self.d._stop_syncs_for_offline()
        await self.settle()
        self.assertFalse(self.f.job_id)

    async def test_coming_straight_back_syncs_again(self) -> None:
        self.running_worker()
        await self.start()
        await self.switch(True)
        await self.switch(False)
        await self.settle()
        self.assertFalse(self.f.stopping)
        self.assertTrue(self.d._folder_due(self.f, time.time()))

    async def test_the_switch_hides_a_network_failure_in_flight(self) -> None:
        await self.start()
        await self.switch(True)
        await self.finish(self.failed_job(UNREACHABLE))
        self.assertEqual(self.state()["state"], "offline")
        self.assertEqual(self.d.build_state()["summary"]["attention"], 0)

    async def test_attention_stays_visible_and_its_fix_waits(self) -> None:
        self.d._folder_attention(self.f, "safety", "Check both copies")
        await self.switch(True)
        self.assertEqual(self.state()["state"], "offline")
        self.assertTrue(self.state()["attention"])
        self.assertEqual(self.d.build_state()["summary"]["attention"], 1)
        reply = await self.d.cmd_resolve({"id": "a", "action": "resync"})
        self.assertNotIn("Resyncing", reply["message"])
        self.assertFalse(self.d._folder_due(self.f, time.time()))
        await self.switch(False)
        self.assertTrue((await self.start())["resync"])

    async def test_resume_and_new_folders_wait_and_say_so(self) -> None:
        self.f.paused = True
        self.f.path = "docs"
        self.d.drives["Cloud"] = Drive("Cloud")
        await self.switch(True)
        reply = await self.d.cmd_pause_folder({"id": "a", "paused": False})
        self.assertNotIn("catching up", reply["message"])
        added = await self.d.cmd_add_folder(
            {"remote": "Cloud", "path": "new", "local": str(self.root / "new")}
        )
        self.assertIn("go back online", added["message"])
        self.assertEqual(
            self.d._folder_state(self.d.folders[added["id"]], time.time())["state"],
            "offline",
        )
        self.assertFalse(self.d._folder_due(self.d.folders[added["id"]], time.time()))

    async def test_reloading_the_config_applies_a_hand_edit(self) -> None:
        cfg = config.load()
        cfg["work_offline"] = True
        config.save(cfg)
        self.d.load_remotes = AsyncMock()
        await self.d.reload()
        self.assertEqual(self.state()["state"], "offline")
        self.f.retry_at = time.time() + 600
        cfg["work_offline"] = False
        config.save(cfg)
        await self.d.reload()
        self.assertEqual(self.f.retry_at, 0, "turned off by hand, it catches up too")


class CheckingProgress(OfflineSwitch):
    """rclone counts checks without a total, so the last sync's count stands in for one."""

    async def poll(self, stats: dict) -> None:
        self.running_worker()
        self.f.job_id = 7
        self.rc_mock.side_effect = [{"finished": False}, stats]
        await self.d._poll_job(self.f)
        self.rc_mock.side_effect = None

    async def finish_with(self, stats: dict | Exception, success: bool = True) -> None:
        self.running_worker()
        self.f.job_id = 7
        self.rc_mock.side_effect = [stats]
        await self.finish({"success": success, "error": "" if success else "boom"})
        self.rc_mock.side_effect = None

    async def test_a_finished_sync_gives_the_next_one_its_total(self) -> None:
        await self.finish_with({"checks": 158322})
        self.assertEqual(self.new_daemon().folders["a"].expected_checks, 158322)
        await self.poll({"checks": 24612})
        self.assertEqual(self.f.progress["checks"], 24612)
        self.assertEqual(self.f.progress["expectedChecks"], 158322)

    async def test_nothing_is_promised_before_the_first_sync_finishes(self) -> None:
        await self.poll({"checks": 500})
        self.assertEqual(self.state()["progress"]["expectedChecks"], 0)

    async def test_only_a_finished_sync_changes_the_total(self) -> None:
        self.f.expected_checks = 158322
        await self.finish_with({"checks": 12}, success=False)
        self.assertEqual(self.f.expected_checks, 158322)

    async def test_stats_that_cant_be_read_keep_the_total(self) -> None:
        self.f.expected_checks = 158322
        await self.finish_with(RcError("gone"))
        self.assertEqual(self.f.expected_checks, 158322)


class WorkOfflineDrives(OfflineSwitch):
    """Drives on the same switch: each keeps its own, so exactly what was on comes back."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.d.engine_state = "running"
        self.d.cfg["mount_root"] = str(self.root / "stream")
        self.d.remotes["Idle"] = self.d.remotes["Cloud"]
        self.d.cfg["remotes"]["Cloud"]["stream"] = True
        self.d.cfg["remotes"]["Idle"] = config.normalize_remote({"stream": False})
        self.drive = self.d.drives["Cloud"] = Drive(
            "Cloud",
            mount_state="mounted",
            mount_point=str(self.d.desired_mount_point("Cloud")),
            kernel_path=str(self.d.desired_mount_point("Cloud")),
            mounted_fs="Cloud:",
        )
        self.idle = self.d.drives["Idle"] = Drive("Idle")
        self.pending = 0
        self.unmount_error: RcError | None = None
        self.rc_mock.side_effect = self.answer
        self.mount = self.d._mount = AsyncMock(side_effect=self.mounted)

    async def answer(self, method: str, params=None, timeout=None) -> dict:
        if method == "vfs/stats":
            return {"diskCache": {"uploadsQueued": self.pending}}
        if method == "mount/unmount" and self.unmount_error:
            raise self.unmount_error
        return {"jobid": 1}

    async def mounted(self, d: Drive) -> None:
        d.mount_state = "mounted"

    async def go(self, on: bool) -> str:
        message = await self.switch(on)
        await self.settle()
        return message

    def shown(self, name: str) -> dict:
        drives = self.d.build_state()["drives"]
        return next(d for d in drives if d["name"] == name)

    def unmounts(self) -> int:
        calls = self.rc_mock.call_args_list
        return sum(1 for c in calls if c.args[0] == "mount/unmount")

    async def test_every_drive_disconnects_and_keeps_its_own_switch(self) -> None:
        await self.go(True)
        self.assertEqual(self.drive.mount_state, "off")
        self.assertTrue(self.d.cfg["remotes"]["Cloud"]["stream"])
        self.assertEqual(self.d.build_state()["summary"]["mounted"], 0)
        self.assertEqual(self.d.build_state()["summary"]["streaming"], 1)
        self.assertEqual(self.shown("Cloud")["mountState"], "offline")
        self.assertEqual(self.shown("Idle")["mountState"], "off", "this one stays off")

    async def test_back_online_brings_back_exactly_what_was_on(self) -> None:
        await self.go(True)
        await self.go(False)
        self.assertEqual(self.drive.mount_state, "mounted")
        self.assertEqual(self.idle.mount_state, "off")
        self.mount.assert_awaited_once_with(self.drive)
        self.assertEqual(self.shown("Cloud")["mountState"], "mounted")

    async def test_nothing_mounts_after_a_restart(self) -> None:
        await self.go(True)
        restarted = self.new_daemon()
        restarted.engine_state = "running"
        restarted.drives["Cloud"] = Drive("Cloud")
        restarted._mount = AsyncMock()
        self.assertFalse(restarted._wants_mount("Cloud"))
        await restarted.reconcile_drive("Cloud", force=True)
        restarted._mount.assert_not_awaited()

    async def tick(self, uploads: int) -> None:
        """One real tick, with rclone reporting this many uploads for the mounted drive."""
        self.d.rc_batch = AsyncMock(
            return_value=[
                {"mountPoints": [{"MountPoint": self.drive.mount_point}]},
                {"diskCache": {"uploadsQueued": uploads}},
                {},
            ]
        )
        self.d._rclone_conf_sig = self.d._rclone_conf_signature()
        with patch(
            "guac.daemon.util.read_mountinfo",
            return_value={self.drive.kernel_path: {}},
        ):
            await self.d._tick()
        await self.settle()

    async def test_uploads_hold_a_drive_only_until_they_finish(self) -> None:
        self.pending = self.drive.uploads = 2
        self.assertIn("Finishing", await self.go(True))
        self.assertEqual(self.drive.mount_state, "mounted")
        self.assertEqual(self.unmounts(), 0, "nothing is forced")
        self.assertEqual(self.drive.error_kind, "uploads_pending")
        self.assertIn("still uploading", self.shown("Cloud")["error"])
        self.assertEqual(self.d.build_state()["summary"]["attention"], 0)
        await self.tick(uploads=2)
        self.assertEqual(self.drive.mount_state, "mounted", "it keeps waiting")
        self.pending = 0
        await self.tick(uploads=0)
        self.assertEqual(self.drive.mount_state, "off", "not 30 seconds later")
        self.assertEqual(self.shown("Cloud")["error"], "")
        self.assertEqual(self.shown("Cloud")["mountState"], "offline")

    async def test_a_busy_drive_can_be_let_go_and_still_comes_back(self) -> None:
        self.unmount_error = RcError("device or resource busy")
        await self.go(True)
        self.assertEqual(self.drive.mount_state, "mounted")
        self.assertEqual(self.drive.error_kind, "busy")
        self.unmount_error = None
        await self.d.cmd_unmount_anyway({"remote": "Cloud"})
        self.assertEqual(self.drive.mount_state, "off")
        self.assertTrue(self.d.cfg["remotes"]["Cloud"]["stream"], "its switch is kept")
        await self.go(False)
        self.assertEqual(self.drive.mount_state, "mounted")

    async def test_unmount_anyway_is_only_for_the_way_offline(self) -> None:
        with self.assertRaises(UserError):
            await self.d.cmd_unmount_anyway({"remote": "Cloud"})
        self.assertEqual(self.drive.mount_state, "mounted")
        self.assertEqual(self.unmounts(), 0)

    async def test_changing_your_mind_leaves_a_held_drive_connected(self) -> None:
        self.pending = 2
        await self.go(True)
        await self.go(False)
        self.assertEqual(self.drive.mount_state, "mounted")
        self.assertEqual((self.drive.error, self.drive.error_kind), ("", ""))
        self.assertEqual(self.unmounts(), 0)
        self.mount.assert_not_awaited()

    async def test_connecting_is_refused_but_leaving_is_not(self) -> None:
        await self.go(True)
        for command, args in (
            (self.d.cmd_stream, {"remote": "Idle", "on": True}),
            (self.d.cmd_stream_all, {"on": True}),
            (self.d.cmd_takeover, {"remote": "Cloud"}),
        ):
            with self.assertRaisesRegex(UserError, "offline"):
                await command(args)
        self.assertFalse(self.d.cfg["remotes"]["Idle"]["stream"])
        await self.d.cmd_stream({"remote": "Cloud", "on": False})
        await self.go(False)
        self.mount.assert_not_awaited()

    async def test_a_failed_drive_goes_quiet_and_is_tried_again_on_return(self) -> None:
        self.drive.mount_state, self.drive.error_kind = "error", "other"
        self.drive.error, self.drive.retry_at = "Mount failed", float("inf")
        self.assertEqual(self.d.build_state()["summary"]["attention"], 1)
        await self.go(True)
        self.assertEqual(self.shown("Cloud")["mountState"], "offline")
        self.assertEqual(self.d.build_state()["summary"]["attention"], 0)
        await self.go(False)
        self.mount.assert_awaited_once_with(self.drive)

    async def test_quotas_stop_asking_the_cloud(self) -> None:
        self.d._refresh_quotas = AsyncMock()
        self.d._refresh_recent = AsyncMock()
        self.d.online = True
        self.d._sleep = AsyncMock(side_effect=lambda _: self.d._stop.set())
        await self.go(True)
        await self.d._slow_loop()
        self.d._refresh_quotas.assert_not_awaited()
        await self.go(False)
        self.d._stop.clear()
        await self.d._slow_loop()
        self.d._refresh_quotas.assert_awaited_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
