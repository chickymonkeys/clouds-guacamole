#!/usr/bin/env python3
"""Real local rclone bisync jobs: files saved mid-upload, stopped syncs, a lost connection.

python3 tests/test_real_bisync.py
"""

import asyncio
import os
import shutil
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from guac import paths
from guac.daemon import (
    CHANGED_RETRY,
)

from tests.recovery_sandbox import (
    RecoverySandbox,
    _write_in_place,
)


@unittest.skipUnless(shutil.which("rclone"), "real-job coverage needs rclone")
class RealBisyncRecovery(RecoverySandbox):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        retry_sleep = patch("guac.daemon.syncing.BISYNC_RETRY_SLEEP", 0.5)
        retry_sleep.start()
        self.addCleanup(retry_sleep.stop)
        self.f.initialized = False
        for i in range(4):
            (self.cloud / f"{i}.md").write_text(f"original {i}\n")
        await self.sync()
        self.assertEqual(self.state()["state"], "synced")

    async def sync(self) -> None:
        self.assertTrue(await self.d._start_sync(self.f))
        deadline = time.monotonic() + 20
        while self.f.job_id and time.monotonic() < deadline:
            await self.d._poll_job(self.f)
            await asyncio.sleep(0.05)
        self.assertFalse(self.f.job_id, "local rclone job timed out")

    async def test_mass_delete_restores_via_widget_resync(self) -> None:
        for file in self.local.glob("*.md"):
            file.unlink()
        await self.sync()
        self.assertIn(self.state()["attentionCode"], ("safety", "empty"))
        self.assertEqual(len(list(self.cloud.glob("*.md"))), 4)
        await self.d.cmd_resolve({"id": "a", "action": "resync"})
        await self.sync()
        self.assertEqual(self.state()["state"], "synced")
        for file in self.cloud.glob("*.md"):
            self.assertEqual((self.local / file.name).read_text(), file.read_text())

    async def test_mass_delete_applies_once_via_widget_force(self) -> None:
        for i in range(3):
            (self.local / f"{i}.md").unlink()
        await self.sync()
        self.assertEqual(self.state()["attentionCode"], "safety")
        self.assertEqual(len(list(self.cloud.glob("*.md"))), 4)
        await self.d.cmd_resolve({"id": "a", "action": "force"})
        await self.sync()
        self.assertEqual(self.state()["state"], "synced")
        self.assertEqual([p.name for p in self.cloud.glob("*.md")], ["3.md"])

    async def test_missing_listings_repair_without_manual_state_cleanup(self) -> None:
        for listing in paths.bisync_dir("a").glob("*.lst"):
            listing.unlink()
        await self.sync()
        self.assertEqual(
            self.f.resync_reason, "recover", paths.rclone_log().read_text()
        )
        self.assertFalse(self.f.attention)
        await self.sync()
        self.assertEqual(self.state()["state"], "synced")
        self.assertTrue(self.f.recovery_attempted)
        await self.sync()
        self.assertFalse(self.f.recovery_attempted)

    async def test_conflict_copies_are_actionable_and_preserved(self) -> None:
        (self.cloud / "0.md").write_text("cloud version\n")
        (self.local / "0.md").write_text("local version wins\n")
        now = time.time()
        os.utime(self.cloud / "0.md", (now - 5, now - 5))
        os.utime(self.local / "0.md", (now, now))
        await self.sync()
        self.assertEqual(self.state()["state"], "synced")
        self.assertEqual(self.state()["conflicts"], ["0.conflict1.md"])
        self.assertEqual(self.d.build_state()["summary"]["attention"], 1)
        for directory in (self.cloud, self.local):
            self.assertEqual((directory / "0.md").read_text(), "local version wins\n")
            self.assertEqual(
                (directory / "0.conflict1.md").read_text(), "cloud version\n"
            )
        await self.d.cmd_clear_conflicts({"id": "a"})
        self.assertEqual(self.state()["conflictCount"], 0)
        self.assertTrue((self.local / "0.conflict1.md").exists())

    async def test_connection_lost_during_a_transfer_keeps_deletions(self) -> None:
        (self.local / "0.md").unlink()
        (self.local / "1.md").write_text("edited offline\n")
        # What that failure leaves: the listings set aside, their backups next to them
        for listing in paths.bisync_dir("a").glob("*.lst"):
            shutil.copy2(listing, f"{listing}-old")
            listing.rename(f"{listing}-err")
        await self.d._finish_sync(
            self.f,
            self.failed_job(
                "Bisync critical error: Put: dial tcp: connection refused\n"
                "Bisync aborted. Must run --resync to recover."
            ),
        )
        self.assertEqual(self.state()["state"], "waiting")
        self.f.retry_at = 0
        await self.sync()
        self.assertEqual(self.state()["state"], "synced", self.f.error)
        self.assertFalse(self.f.run_resync, "an ordinary sync is all it takes")
        self.assertFalse((self.local / "0.md").exists(), "not brought back")
        self.assertFalse((self.cloud / "0.md").exists(), "and gone from the cloud")
        self.assertEqual((self.cloud / "1.md").read_text(), "edited offline\n")

    async def test_partial_upload_left_in_the_cloud_never_costs_the_file(self) -> None:
        # A backend without atomic uploads can keep what arrived before the connection went
        whole = "the whole file\n" * 2000
        (self.local / "big.bin").write_text(whole)
        (self.cloud / "big.bin").write_text(whole[:100])
        for listing in paths.bisync_dir("a").glob("*.lst"):
            shutil.copy2(listing, f"{listing}-old")
            listing.rename(f"{listing}-err")
        await self.sync()
        self.assertEqual(self.state()["state"], "synced", self.f.error)
        for directory in (self.local, self.cloud):
            versions = [p.read_text() for p in directory.glob("big*.bin")]
            self.assertIn(whole, versions, f"the whole file is in {directory}")
        self.assertEqual(self.state()["conflictCount"], 1, "and the user is told")

    async def save_mid_upload(
        self,
        big: Path,
        *,
        every_try: bool = False,
        again: bool = False,
        in_place: bool = False,
    ) -> bytes:
        """Edit big, then save it again (atomically, as editors do) while a sync uploads it:
        the copy no longer matches its source. bisync copies it again once it settles, and
        the sync succeeds. Saved again on every try, the sync stops instead."""
        launch = self.d._launch_rcd

        async def throttled(sock: Path, rcc: Any, extra: list[str]) -> Any:
            return await launch(sock, rcc, [*extra, "--bwlimit=256K"])

        size = 512 << 10
        big.write_bytes(os.urandom(size))
        saved, saves, seen = b"", 0, False
        with patch.object(self.d, "_launch_rcd", throttled):
            self.assertTrue(await self.d._start_sync(self.f))
            deadline = time.monotonic() + 60
            while self.f.job_id and time.monotonic() < deadline:
                await self.d._poll_job(self.f)
                moving = big.name in self.f.moving
                if moving and not seen and (every_try or not saves):
                    saved = os.urandom(size)
                    if in_place:
                        _write_in_place(big, saved)
                    else:
                        (big.parent / f"{big.name}.tmp").write_bytes(saved)
                        os.replace(big.parent / f"{big.name}.tmp", big)
                    saves += 1
                seen = moving
                await asyncio.sleep(0.05)
        self.assertTrue(saves, "the upload was never seen under way")
        self.assertFalse(self.f.job_id, "local rclone job timed out")
        log = paths.rclone_log().read_text()
        self.assertTrue(
            "corrupted on transfer" in log or "source file is being updated" in log
        )
        self.assertIn("retrying as --resilient is set", log)
        self.assertEqual(self.f.resync_reason, "")
        self.assertFalse(self.f.attention)
        if every_try:
            self.assertIn("Must run --resync", log)
            # Read from real output as a file saved mid-copy, and nothing else
            self.assertEqual(self.f.error_kind, "busy")
            self.assertEqual(self.f.backoff, CHANGED_RETRY * (2 if again else 1))
            self.assertEqual(bool(self.f.error), again, "once is not worth showing")
            self.f.retry_at = 0
        else:
            self.assertIn("Bisync successful", log)
            self.assertEqual(self.state()["state"], "synced", self.f.error)
        return saved

    def assert_no_conflict_copies(self) -> None:
        self.assertEqual(self.state()["conflictCount"], 0, self.state()["conflicts"])
        for directory in (self.local, self.cloud):
            self.assertEqual(list(directory.glob("*conflict*")), [], directory)

    def assert_both_sides(self, name: str, content: bytes | str) -> None:
        for directory in (self.local, self.cloud):
            got = (directory / name).read_bytes()
            want = content.encode() if isinstance(content, str) else content
            self.assertEqual(got, want, directory / name)

    async def test_file_saved_again_mid_upload_is_copied_again_in_the_same_sync(
        self,
    ) -> None:
        big = self.local / "big.bin"
        saved = await self.save_mid_upload(big)
        self.assert_both_sides("big.bin", saved)
        self.assert_no_conflict_copies()
        latest = os.urandom(1 << 10)
        big.write_bytes(latest)
        await self.sync()
        self.assertEqual(self.state()["state"], "synced", self.f.error)
        self.assert_both_sides("big.bin", latest)
        self.assert_no_conflict_copies()

    async def test_file_written_in_place_mid_upload_is_copied_again(self) -> None:
        # Not every program saves to a new file and renames it
        big = self.local / "big.bin"
        saved = await self.save_mid_upload(big, in_place=True)
        self.assert_both_sides("big.bin", saved)
        self.assert_no_conflict_copies()

    async def test_file_saved_through_every_retry_needs_no_resync(self) -> None:
        # Right after a resync, so bisync has no listing backup of its own to recover from
        big = self.local / "big.bin"
        saved = await self.save_mid_upload(big, every_try=True)
        await self.sync()
        self.assertEqual(self.state()["state"], "synced", self.f.error)
        self.assertFalse(self.f.run_resync, "an ordinary sync is all it takes")
        self.assert_both_sides("big.bin", saved)
        self.assert_no_conflict_copies()

    async def test_saving_on_after_a_stopped_sync_makes_no_conflict_copy(self) -> None:
        # Typing goes on: by the retry, the file has been saved yet again
        big = self.local / "big.bin"
        await self.save_mid_upload(big, every_try=True)
        latest = os.urandom(1 << 20)
        big.write_bytes(latest)
        await self.sync()
        self.assertEqual(self.state()["state"], "synced", self.f.error)
        self.assert_both_sides("big.bin", latest)
        self.assert_no_conflict_copies()

    async def test_a_file_copied_before_the_stop_and_saved_again_makes_no_conflict_copy(
        self,
    ) -> None:
        # The stopped sync did copy this one: to the retry it looks changed on both sides
        (self.local / "0.md").write_text("first edit\n")
        await self.save_mid_upload(self.local / "big.bin", every_try=True)
        self.assertEqual((self.cloud / "0.md").read_text(), "first edit\n")
        (self.local / "0.md").write_text("second edit\n")
        await self.sync()
        self.assertEqual(self.state()["state"], "synced", self.f.error)
        self.assertFalse(self.f.run_resync)
        self.assert_both_sides("0.md", "second edit\n")
        self.assert_no_conflict_copies()

    async def test_a_file_another_device_saved_meanwhile_still_keeps_both(self) -> None:
        (self.local / "0.md").write_text("first edit\n")
        await self.save_mid_upload(self.local / "big.bin", every_try=True)
        (self.cloud / "0.md").write_text("their edit\n")
        now = time.time()
        os.utime(self.cloud / "0.md", (now - 5, now - 5))
        (self.local / "0.md").write_text("my second edit\n")
        await self.sync()
        self.assertEqual(self.state()["state"], "synced", self.f.error)
        self.assert_both_sides("0.md", "my second edit\n")
        self.assert_both_sides("0.conflict1.md", "their edit\n")
        self.assertEqual(self.state()["conflicts"], ["0.conflict1.md"])

    async def test_a_file_brought_down_before_the_stop_and_changed_again_in_the_cloud(
        self,
    ) -> None:
        # Another device saved it twice: once before the stopped sync brought it down. That
        # sync stopped downloading another file it kept saving (bisync uploads first, and
        # stops at the first direction that fails)
        (self.cloud / "0.md").write_text("their first edit\n")
        await self.save_mid_upload(self.cloud / "big.bin", every_try=True)
        self.assertEqual((self.local / "0.md").read_text(), "their first edit\n")
        (self.cloud / "0.md").write_text("their second edit\n")
        await self.sync()
        self.assertEqual(self.state()["state"], "synced", self.f.error)
        self.assert_both_sides("0.md", "their second edit\n")
        self.assert_no_conflict_copies()
        kept = [p.read_text() for p in paths.backup_dir("a").rglob("0.md")]
        self.assertEqual(kept, ["their first edit\n"], "the local file it replaced")

    async def test_a_file_brought_down_before_the_stop_and_saved_here_makes_no_conflict(
        self,
    ) -> None:
        # Its local copy moved into the backups ("Moved"), the download "Copied" after it
        (self.cloud / "0.md").write_text("their edit\n")
        await self.save_mid_upload(self.cloud / "big.bin", every_try=True)
        self.assertEqual((self.local / "0.md").read_text(), "their edit\n")
        (self.local / "0.md").write_text("my edit on theirs\n")
        await self.sync()
        self.assertEqual(self.state()["state"], "synced", self.f.error)
        self.assert_both_sides("0.md", "my edit on theirs\n")
        self.assert_no_conflict_copies()

    async def test_two_stopped_syncs_in_a_row_make_no_conflict_copy(self) -> None:
        # The first sync copied it; the second found both sides equal, then stopped too
        (self.local / "0.md").write_text("first edit\n")
        await self.save_mid_upload(self.local / "big.bin", every_try=True)
        await self.save_mid_upload(self.local / "big.bin", every_try=True, again=True)
        (self.local / "0.md").write_text("second edit\n")
        await self.sync()
        self.assertEqual(self.state()["state"], "synced", self.f.error)
        self.assert_both_sides("0.md", "second edit\n")
        self.assert_no_conflict_copies()

    async def test_cloud_copy_removed_by_a_failed_upload_never_costs_the_file(
        self,
    ) -> None:
        # Google Drive removes the file itself when its new copy fails the check ("Removing
        # failed copy"), so the cloud side looks deleted while the local side changed
        big = self.local / "big.bin"
        big.write_bytes(os.urandom(1 << 20))
        await self.sync()
        await self.sync()  # now in the listings and in their backup
        self.assertTrue((self.cloud / "big.bin").exists())
        await self.save_mid_upload(big, every_try=True)
        (self.cloud / "big.bin").unlink(missing_ok=True)
        latest = os.urandom(1 << 20)
        big.write_bytes(latest)
        await self.sync()
        self.assertEqual(self.state()["state"], "synced", self.f.error)
        self.assertFalse(self.f.run_resync)
        self.assertEqual(big.read_bytes(), latest, "the local file is never lost")
        self.assertEqual((self.cloud / "big.bin").read_bytes(), latest)
        self.assert_no_conflict_copies()

    async def test_repeated_missing_listings_stop_and_offer_resync(self) -> None:
        for attempt in range(2):
            listings = list(paths.bisync_dir("a").glob("*.lst"))
            self.assertEqual(len(listings), 2)
            for listing in listings:
                listing.unlink()
            await self.sync()
            if attempt == 0:
                self.assertEqual(self.f.resync_reason, "recover")
                await self.sync()
                self.assertTrue(self.f.recovery_attempted)
            else:
                self.assertEqual(self.f.attention_code, "resync_failed")
                self.assertFalse(self.d._folder_due(self.f, time.time() + 3600))
        await self.d.cmd_resolve({"id": "a", "action": "resync"})
        await self.sync()
        self.assertEqual(self.state()["state"], "synced")
        self.assertEqual(len(list(self.local.glob("*.md"))), 4)


@unittest.skipUnless(shutil.which("rclone"), "real-job coverage needs rclone")
class RealNetworkLoss(RecoverySandbox):
    """A real HTTP remote, so a lost connection is a genuine one."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.server: subprocess.Popen | None = None
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        (self.root / "rclone.conf").write_text(
            "[Cloud]\ntype = webdav\nvendor = other\n"
            f"url = http://127.0.0.1:{self.port}\n"
        )
        self.d.remotes["Cloud"]["type"] = "webdav"
        self.f.initialized = False
        self.serve()
        for i in range(8):
            (self.cloud / f"{i}.md").write_text(f"original {i}\n")
        await self.sync()
        self.assertEqual(self.state()["state"], "synced", self.f.error)

    async def asyncTearDown(self) -> None:
        self.cut()
        await super().asyncTearDown()

    def serve(self) -> None:
        self.server = subprocess.Popen(
            ["rclone", "serve", "webdav", str(self.cloud)]
            + ["--addr", f"127.0.0.1:{self.port}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", self.port)) == 0:
                    return
            time.sleep(0.05)
        self.fail("the test server did not start")

    def cut(self) -> None:
        if self.server is not None:
            self.server.kill()
            self.server.wait()
            self.server = None

    async def sync(self) -> None:
        self.assertTrue(await self.d._start_sync(self.f))
        deadline = time.monotonic() + 20
        while self.f.job_id and time.monotonic() < deadline:
            await self.d._poll_job(self.f)
            await asyncio.sleep(0.05)
        self.assertFalse(self.f.job_id, "rclone job timed out")

    async def test_waits_quietly_then_catches_up_without_a_resync(self) -> None:
        self.cut()
        (self.local / "0.md").write_text("edited with no network\n")
        (self.local / "1.md").unlink()
        self.d._mark_folder_dirty(self.f, time.time())
        await self.sync()
        state = self.state()
        self.assertEqual((state["state"], state["errorKind"]), ("waiting", "network"))
        self.assertTrue(state["localChanges"])
        summary = self.d.build_state()["summary"]
        self.assertEqual((summary["attention"], summary["waitingNetwork"]), (0, 1))

        self.serve()
        await self.d.cmd_sync_now({"id": "a"})
        await self.sync()
        self.assertEqual(self.state()["state"], "synced", self.f.error)
        self.assertFalse(self.state()["localChanges"])
        self.assertFalse(self.f.run_resync)
        self.assertEqual((self.cloud / "0.md").read_text(), "edited with no network\n")
        self.assertFalse((self.local / "1.md").exists(), "not brought back")
        self.assertFalse((self.cloud / "1.md").exists())

    async def start_moving(self) -> bytes:
        """A sync with a deletion and an edit to carry, stopped partway through a big upload."""
        data = os.urandom(150 * 1024 * 1024)
        (self.local / "big.bin").write_bytes(data)
        (self.local / "1.md").unlink()
        (self.local / "0.md").write_text("edited\n")
        self.d._mark_folder_dirty(self.f, time.time())
        self.assertTrue(await self.d._start_sync(self.f))
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            await self.d._poll_job(self.f)
            self.assertTrue(self.f.job_id, "the sync ended before it could be stopped")
            if self.f.progress.get("bytes", 0) > 1_000_000:
                return data
            await asyncio.sleep(0.02)
        self.fail("nothing moved")

    async def stopped_by_the_switch(self) -> float:
        started = time.monotonic()
        await self.d.cmd_set_setting({"key": "work_offline", "value": True})
        while self.d._tasks:
            await asyncio.sleep(0.05)
            self.assertLess(time.monotonic() - started, 50)
        self.assertFalse(self.f.job_id)
        self.assertFalse(self.d.workers, "its rclone is gone")
        self.assertEqual(self.state()["state"], "offline")
        return time.monotonic() - started

    def assert_ordinary_sync_lost_nothing(self) -> None:
        self.assertEqual(self.state()["state"], "synced", self.f.error)
        self.assertFalse(self.f.run_resync, "no resync: the listings survived")
        self.assertFalse((self.local / "1.md").exists(), "deleted stays deleted")
        self.assertFalse((self.cloud / "1.md").exists())
        self.assertEqual((self.cloud / "0.md").read_text(), "edited\n")

    async def test_going_offline_stops_a_sync_and_loses_nothing(self) -> None:
        data = await self.start_moving()
        await self.stopped_by_the_switch()
        self.assertTrue(self.state()["localChanges"])
        await self.d.cmd_set_setting({"key": "work_offline", "value": False})
        await self.sync()
        self.assert_ordinary_sync_lost_nothing()
        self.assertEqual((self.cloud / "big.bin").read_bytes(), data)
        self.assertEqual((self.local / "big.bin").read_bytes(), data)

    async def test_a_dead_network_doesnt_hold_up_going_offline(self) -> None:
        data = await self.start_moving()
        self.cut()
        await asyncio.sleep(0.5)
        self.assertLess(
            await self.stopped_by_the_switch(), 45, "not rclone's 4 minutes"
        )
        self.serve()
        await self.d.cmd_set_setting({"key": "work_offline", "value": False})
        await self.sync()
        self.assert_ordinary_sync_lost_nothing()
        kept = [p.read_bytes() for p in self.local.glob("big*")]
        self.assertIn(data, kept, "a partial upload never replaces the whole file")

    async def test_shutting_down_mid_sync_loses_nothing(self) -> None:
        """What runs at logout, reboot and guac stop."""
        data = await self.start_moving()
        await self.d._shutdown()
        self.assertFalse(self.f.job_id)
        await self.sync()
        self.assert_ordinary_sync_lost_nothing()
        self.assertEqual((self.cloud / "big.bin").read_bytes(), data)

    async def test_work_offline_runs_nothing_and_catches_up_once(self) -> None:
        self.cut()
        await self.d.cmd_set_setting({"key": "work_offline", "value": True})
        (self.local / "0.md").write_text("edited offline\n")
        self.d._mark_folder_dirty(self.f, time.time() - 60)
        self.d.engine_state = "running"
        await self.d._start_due_folders()
        self.assertFalse(self.f.job_id, "no rclone while working offline")
        self.assertFalse(self.d.workers)
        self.assertEqual(self.state()["state"], "offline")
        self.assertEqual(self.d.build_state()["summary"]["attention"], 0)

        self.serve()
        await self.d.cmd_set_setting({"key": "work_offline", "value": False})
        self.assertTrue(self.d._folder_due(self.f, time.time()))
        await self.sync()
        self.assertEqual(self.state()["state"], "synced", self.f.error)
        self.assertFalse(self.f.run_resync)
        self.assertEqual((self.cloud / "0.md").read_text(), "edited offline\n")


if __name__ == "__main__":
    unittest.main(verbosity=2)
