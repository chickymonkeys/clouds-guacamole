#!/usr/bin/env python3
"""What guacd leaves undone while nothing changes (no rclone needed).

Every few minutes each folder kept local syncs, and almost every time nothing changed. What
follows a sync must cost nothing then: no scan of the synced files.
"""

import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock, patch

sys.dont_write_bytecode = True
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "lib"))
sys.path.insert(0, str(REPO))

from guac import recent
from guac.daemon import SyncWorker, common
from guac.inotify import (
    IN_CLOSE_WRITE,
    IN_DELETE,
    IN_MOVED_FROM,
    IN_Q_OVERFLOW,
    Event,
)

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

    def events(self, *events: Event) -> None:
        self.d.inotify = Mock(read=Mock(return_value=list(events)))
        self.d._wd = {1: ("a", str(self.local))}
        self.d._on_inotify()

    async def test_a_saved_file_scans_its_folder_again(self) -> None:
        everything_at = self.d._recent_at
        (self.local / "new.md").write_text("new\n")
        self.events(Event(1, IN_CLOSE_WRITE, 0, "new.md"))
        await self.d._refresh_recent()
        self.assertEqual(self.scanned, [str(self.local)])
        self.assertIn("new.md", self.shown())
        self.assertEqual(
            self.d._recent_at, everything_at, "the others' minute isn't put off"
        )

    async def test_a_deleted_or_moved_file_leaves_the_list(self) -> None:
        for event in (
            Event(1, IN_DELETE, 0, "note.md"),
            Event(1, IN_MOVED_FROM, 0, "note.md"),
            Event(-1, IN_Q_OVERFLOW, 0, ""),
        ):
            with self.subTest(mask=event.mask):
                (self.local / "note.md").write_text("first\n")
                self.d._recent_changed("folder:a", 0)
                await self.d._refresh_recent()
                self.assertEqual(self.shown(), ["note.md"])
                self.scanned.clear()
                (self.local / "note.md").unlink()
                self.events(event)
                await self.d._refresh_recent()
                self.assertEqual(self.scanned, [str(self.local)])
                self.assertEqual(self.shown(), [])

    def age(self, seconds: float) -> None:
        self.d._recent_at -= seconds
        stamp, items = self.d._recent_groups["folder:a"]
        self.d._recent_groups["folder:a"] = (stamp - seconds, items)

    def watched_in_full(self) -> None:
        self.f.watching = self.f.watch_complete = True
        self.f.watch_pending = 0

    async def test_a_folder_not_watched_in_full_is_scanned_again_each_minute(
        self,
    ) -> None:
        """inotify may miss a change there: only the minute's scan tells."""
        self.age(common.RECENT_TTL - 1)
        await self.d._refresh_recent()
        self.assertEqual(self.scanned, [])
        self.age(1)
        await self.d._refresh_recent()
        self.assertEqual(self.scanned, [str(self.local)])

    async def test_a_folder_watched_in_full_is_scanned_only_when_it_changed(
        self,
    ) -> None:
        """Every change in it sends an event: the minute's scan, of tens of thousands of
        files, would find nothing new. Once in a long while it is scanned all the same."""
        self.watched_in_full()
        self.age(common.RECENT_TTL)
        await self.d._refresh_recent()
        await self.d.cmd_touch({})
        await self.d._refresh_recent()
        self.assertEqual(self.scanned, [], "neither each minute nor for the panel")
        self.age(common.RECENT_WATCHED_TTL)
        await self.d._refresh_recent()
        self.assertEqual(self.scanned, [str(self.local)])

    async def test_a_file_the_sync_leaves_out_scans_its_folder_again(self) -> None:
        """It isn't synced, but it is listed among the recent files like any other."""
        self.watched_in_full()
        self.assertTrue(self.d._matcher(self.f).ignored("draft.tmp"))
        (self.local / "draft.tmp").write_text("scratch\n")
        self.events(Event(1, IN_CLOSE_WRITE, 0, "draft.tmp"))
        self.assertFalse(self.f.dirty_since, "nothing to sync")
        await self.d._refresh_recent()
        self.assertEqual(self.scanned, [str(self.local)])
        self.assertIn("draft.tmp", self.shown())
        self.scanned.clear()
        (self.local / ".obsidian").mkdir()
        self.d._wd[2] = ("a", str(self.local / ".obsidian"))
        for wd, name in ((1, ".hidden.tmp"), (2, "workspace.json")):
            self.d.inotify = Mock(
                read=Mock(return_value=[Event(wd, IN_CLOSE_WRITE, 0, name)])
            )
            self.d._on_inotify()
        await self.d._refresh_recent()
        self.assertEqual(
            self.scanned, [], "hidden, or in a hidden folder: never listed"
        )

    async def test_the_minute_scan_leaves_out_a_source_just_scanned(self) -> None:
        self.d._recent_at -= common.RECENT_TTL
        await self.d._refresh_recent()
        self.assertEqual(self.scanned, [], "scanned a moment ago")

    async def test_opening_the_panel_scans_everything(self) -> None:
        self.age(common.RECENT_FRESH + 1)
        await self.d.cmd_touch({})
        await self.d._refresh_recent()
        self.assertEqual(self.scanned, [str(self.local)])
        self.scanned.clear()
        await self.d.cmd_touch({})
        await self.d._refresh_recent()
        self.assertEqual(self.scanned, [], "opened again at once")

    async def test_backups_are_counted_when_they_may_have_changed(self) -> None:
        """Not every few seconds: after a sync that changed files, after pruning, and when
        the panel opens (the user may have deleted some by hand)."""
        counted: list[str] = []
        count = patch(
            "guac.daemon.periodic._count_files",
            lambda root: counted.append(root) or 0,
        )
        count.start()
        self.addCleanup(count.stop)
        self.d.engine_state = "running"
        await self.d._maintain(time.time())
        self.assertEqual(len(counted), 1, "once at start")
        for _ in range(3):
            await self.d._maintain(time.time())
        self.assertEqual(len(counted), 1, "nothing changed meanwhile")
        await self.sync({"success": True})
        await self.d._maintain(time.time())
        self.assertEqual(len(counted), 1, "a sync that copied nothing")
        await self.sync({"success": True}, copied=2)
        await self.d._maintain(time.time())
        self.assertEqual(len(counted), 2)
        await self.d.cmd_touch({})
        await self.d._maintain(time.time())
        self.assertEqual(len(counted), 3)

    async def test_the_engine_is_asked_often_only_while_someone_looks(self) -> None:
        """The bar's widget is always connected; only an open panel shows what a tick
        brings at once. Anything moving is followed every second either way."""
        self.d.clients.add(Mock())
        self.assertEqual(self.d._tick_interval(), common.TICK_BACKGROUND)
        await self.d.cmd_touch({})
        self.assertTrue(self.d._tick_now.is_set(), "the panel's first look is fresh")
        self.assertEqual(self.d._tick_interval(), common.TICK_IDLE)
        self.d._looked_at -= common.LOOKING
        self.assertEqual(self.d._tick_interval(), common.TICK_BACKGROUND)
        self.f.job_id = 1
        self.assertEqual(self.d._tick_interval(), common.TICK_ACTIVE)

    async def test_a_removed_folder_leaves_the_list(self) -> None:
        self.f.initialized = False
        await self.d._refresh_recent()
        self.assertEqual(self.shown(), [])


if __name__ == "__main__":
    unittest.main()
