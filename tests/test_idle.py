#!/usr/bin/env python3
"""What guacd leaves undone while nothing changes (no rclone needed).

Every few minutes each folder kept local syncs, and almost every time nothing changed. What
follows a sync must cost nothing then: no scan of the synced files, no count of the backups.
"""

import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock, patch

sys.dont_write_bytecode = True
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "lib"))
sys.path.insert(0, str(REPO))

from guac import recent
from guac.daemon import SyncWorker, common, periodic
from guac.inotify import IN_CLOSE_WRITE, Event

from tests.recovery_sandbox import MockedJobs


class IdleWork(MockedJobs):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.scanned: list[str] = []
        scan = recent.from_local_folder

        def counted(local: str, remote: str, path: str, limit: int) -> list[dict]:
            self.scanned.append(local)
            return scan(local, remote, path, limit)

        spy = patch.object(recent, "from_local_folder", counted)
        spy.start()
        self.addCleanup(spy.stop)
        (self.local / "note.md").write_text("first\n")
        self.f.watching = True
        await self.d._refresh_recent()
        self.assertEqual(self.scanned, [str(self.local)])
        self.scanned.clear()

    async def sync(self, result: dict, copied: int = 0) -> None:
        """A sync that ends with this result, having copied this many files."""
        self.d.workers["a"] = cast(SyncWorker, SimpleNamespace(rcc=None))

        async def rc(method: str, params: dict, **kw: object) -> dict:
            return {"transfers": copied} if method == "core/stats" else {"jobid": 1}

        self.rc_mock.side_effect = rc
        await self.start()
        await self.finish(result)

    def shown(self) -> list[str]:
        return [r["name"] for r in self.d.recent]

    async def test_a_sync_that_copied_nothing_scans_nothing(self) -> None:
        await self.sync({"success": True})
        await self.d._refresh_recent()
        self.assertEqual(self.scanned, [])
        self.assertEqual(self.shown(), ["note.md"], "still listed, as last scanned")

    async def test_a_sync_that_copied_or_failed_scans_its_folder_again(self) -> None:
        for result, copied in (({"success": True}, 2), (self.failed_job("x"), 0)):
            with self.subTest(result=result):
                self.f.retry_at = self.f.backoff = 0
                await self.sync(result, copied)
                self.assertLessEqual(self.d._recent_due, time.time() + 1)
                await self.d._refresh_recent()
                self.assertEqual(self.scanned, [str(self.local)])
                self.scanned.clear()
                await self.d._refresh_recent()
                self.assertEqual(self.scanned, [], "once")

    async def test_a_saved_file_scans_its_folder_again(self) -> None:
        (self.local / "new.md").write_text("new\n")
        self.d.inotify = Mock(
            read=Mock(return_value=[Event(1, IN_CLOSE_WRITE, 0, "new.md")])
        )
        self.d._wd = {1: ("a", str(self.local))}
        self.d._on_inotify()
        await self.d._refresh_recent()
        self.assertEqual(self.scanned, [str(self.local)])
        self.assertIn("new.md", self.shown())

    async def test_unchanged_folders_are_scanned_again_now_and_then(self) -> None:
        stamp, items = self.d._recent_groups["folder:a"]
        self.d._recent_groups["folder:a"] = (stamp - common.RECENT_TTL, items)
        await self.d._refresh_recent()
        self.assertEqual(self.scanned, [], "watched: a long while yet")
        self.f.watching = False
        await self.d._refresh_recent()
        self.assertEqual(
            self.scanned, [str(self.local)], "unwatched: as often as a mount"
        )
        self.scanned.clear()
        self.f.watching = True
        stamp, items = self.d._recent_groups["folder:a"]
        self.d._recent_groups["folder:a"] = (stamp - common.LOCAL_RECENT_TTL, items)
        await self.d._refresh_recent()
        self.assertEqual(self.scanned, [str(self.local)])

    async def test_opening_the_panel_scans_everything(self) -> None:
        self.d._recent_at -= 60
        await self.d.cmd_touch({})
        await self.d._refresh_recent()
        self.assertEqual(self.scanned, [str(self.local)])

    async def test_a_removed_folder_leaves_the_list(self) -> None:
        self.f.initialized = False
        await self.d._refresh_recent()
        self.assertEqual(self.shown(), [])

    async def test_backups_are_counted_only_when_they_may_have_changed(self) -> None:
        self.d.engine_state, self.d.online = "running", False
        self.d._backups_pruned = time.time()
        count = Mock(return_value=0)

        async def loop_once() -> None:
            self.d._stop.clear()
            self.d._sleep = AsyncMock(side_effect=lambda _: self.d._stop.set())
            await self.d._slow_loop()

        with patch.object(periodic, "_count_files", count):
            await loop_once()
            self.assertEqual(count.call_count, 1, "once on start")
            await self.sync({"success": True})
            await loop_once()
            self.assertEqual(count.call_count, 1, "a sync that copied nothing")
            await self.sync({"success": True}, copied=1)
            await loop_once()
            self.assertEqual(count.call_count, 2)
            self.d._backups_counted -= common.BACKUP_COUNT_TTL
            await loop_once()
            self.assertEqual(count.call_count, 3, "and now and then")


if __name__ == "__main__":
    unittest.main()
