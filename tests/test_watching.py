#!/usr/bin/env python3
"""Whether every directory of a folder kept local is watched, and since when (no inotify needed).

Only a folder watched in full sees each local change; only such a folder may skip a check.

python3 tests/test_watching.py
"""

import asyncio
import errno
import os
import sys
import time
import unittest
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock, patch

sys.dont_write_bytecode = True
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "lib"))
sys.path.insert(0, str(REPO))

from guac.daemon import watching
from guac.inotify import (
    IN_CREATE,
    IN_DELETE_SELF,
    IN_IGNORED,
    IN_ISDIR,
    IN_MODIFY,
    IN_MOVE_SELF,
    IN_Q_OVERFLOW,
    IN_UNMOUNT,
    Event,
    Inotify,
)

from tests.recovery_sandbox import MockedJobs


class FakeInotify:
    def __init__(self) -> None:
        self.refuse: dict[str, int] = {}  # path: errno
        self.wds: dict[str, int] = {}
        self.events: list[Event] = []
        # path: directories made in it after it was listed, before its watch came
        self.made_meanwhile: dict[str, list[Path]] = {}

    def add_watch(self, path: str) -> int:
        if path in self.refuse:
            raise OSError(self.refuse[path], os.strerror(self.refuse[path]))
        for d in self.made_meanwhile.pop(path, []):
            d.mkdir(parents=True)
        return self.wds.setdefault(path, len(self.wds) + 1)

    def rm_watch(self, wd: int) -> None:
        pass

    def read(self) -> list[Event]:
        events, self.events = self.events, []
        return events


class FullyWatched(MockedJobs):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        for d in ("a", "a/b", "c"):
            (self.local / d).mkdir()
        self.ino = FakeInotify()
        self.d.inotify = cast(Inotify, self.ino)
        del self.d._watch_folder  # the real one

    async def watch(self) -> None:
        self.d._watch_folder(self.f)
        await asyncio.gather(*self.d._tasks)

    def event(self, path: str, mask: int, name: str = "") -> None:
        self.ino.events.append(Event(self.ino.wds[path], mask, 0, name))
        self.d._on_inotify()

    async def test_every_directory_watched(self) -> None:
        await self.watch()
        self.assertEqual(len(self.ino.wds), 4)
        self.assertTrue(self.f.watch_complete)
        self.assertAlmostEqual(self.f.watched_since, time.monotonic(), delta=2)
        st = self.local.stat()
        self.assertEqual(self.f.local_id, (st.st_dev, st.st_ino))

    async def test_a_directory_missed_is_not_fully_watched(self) -> None:
        for code in (errno.ENOSPC, errno.EACCES, errno.ENOMEM):
            with self.subTest(errno=errno.errorcode[code]):
                self.f.watch_error = ""
                self.ino.refuse = {str(self.local / "a" / "b"): code}
                await self.watch()
                self.assertTrue(self.f.watching)
                self.assertFalse(self.f.watch_complete)
                self.assertEqual(self.f.watched_since, 0)

    def test_the_kernel_tells_of_a_write_before_the_file_is_closed(self) -> None:
        ino = Inotify()
        self.addCleanup(ino.close)
        ino.add_watch(str(self.local))
        with open(self.local / "app.log", "w") as fh:
            ino.read()
            fh.write("a line\n")
            fh.flush()
            self.assertIn(IN_MODIFY, [e.mask & IN_MODIFY for e in ino.read()])

    async def test_a_trash_folder_is_watched_when_it_syncs(self) -> None:
        trash = self.local / ".Trash-1000" / "files"
        trash.mkdir(parents=True)
        await self.watch()
        self.assertNotIn(str(trash), self.ino.wds, "filters.txt leaves it out")
        self.f.excludes = ["node_modules"]  # its own list: the trash syncs
        await self.watch()
        self.assertIn(str(trash), self.ino.wds)
        self.assertTrue(self.f.watched_since)

    async def test_a_directory_gone_since_needs_no_watch(self) -> None:
        self.ino.refuse = {str(self.local / "c"): errno.ENOENT}
        await self.watch()
        self.assertTrue(self.f.watched_since)

    @unittest.skipIf(os.geteuid() == 0, "root reads every directory")
    async def test_an_unreadable_directory_is_not_fully_watched(self) -> None:
        (self.local / "a").chmod(0)
        try:
            await self.watch()
        finally:
            (self.local / "a").chmod(0o755)
        self.assertEqual(self.f.watched_since, 0)

    async def test_too_many_directories_is_not_fully_watched(self) -> None:
        with patch.object(watching, "MAX_WATCH_DIRS", 2):
            await self.watch()
        self.assertEqual(self.f.watched_since, 0)

    async def test_a_new_directory_counts_from_when_it_is_watched(self) -> None:
        await self.watch()
        (self.local / "new").mkdir()
        self.event(str(self.local), IN_CREATE | IN_ISDIR, "new")
        self.assertEqual(self.f.watched_since, 0, "not yet: its watch is still coming")
        await asyncio.gather(*self.d._tasks)
        self.assertIn(str(self.local / "new"), self.ino.wds)
        self.assertAlmostEqual(self.f.watched_since, time.monotonic(), delta=2)
        self.ino.refuse = {str(self.local / "new2"): errno.EACCES}
        (self.local / "new2").mkdir()
        self.event(str(self.local), IN_CREATE | IN_ISDIR, "new2")
        await asyncio.gather(*self.d._tasks)
        self.assertEqual(self.f.watched_since, 0)
        # The next sync that succeeds watches again what it missed
        self.ino.refuse = {}
        await self.start()
        await self.finish({"success": True})
        await asyncio.gather(*self.d._tasks)
        self.assertTrue(self.f.watched_since)

    async def test_a_tree_copied_in_while_it_is_watched_is_watched_in_full(
        self,
    ) -> None:
        # Made before their parents' watches came: no event tells of them
        late = self.local / "a" / "b" / "late"
        self.ino.made_meanwhile = {
            str(self.local / "a" / "b"): [late / "deeper" / "deepest"],
            str(self.local / "c"): [self.local / "c" / "also"],
        }
        await self.watch()
        for d in (
            late,
            late / "deeper",
            late / "deeper" / "deepest",
            self.local / "c/also",
        ):
            self.assertIn(str(d), self.ino.wds)
        self.assertTrue(self.f.watched_since)
        self.assertTrue(self.f.dirty_since, "what is in them syncs")
        # And when a new directory's own watch comes after what was put in it
        self.ino.made_meanwhile = {str(self.local / "new"): [self.local / "new/sub"]}
        (self.local / "new").mkdir()
        self.event(str(self.local), IN_CREATE | IN_ISDIR, "new")
        await asyncio.gather(*self.d._tasks)
        self.assertIn(str(self.local / "new/sub"), self.ino.wds)

    async def test_an_ordinary_watch_marks_nothing_changed(self) -> None:
        await self.watch()
        self.assertFalse(self.f.dirty_since)

    async def test_a_new_directory_named_like_a_temp_file_is_watched(self) -> None:
        await self.watch()
        (self.local / "draft.tmp").mkdir()
        self.event(str(self.local), IN_CREATE | IN_ISDIR, "draft.tmp")
        await asyncio.gather(*self.d._tasks)
        self.assertIn(str(self.local / "draft.tmp"), self.ino.wds)

    async def test_a_folder_watched_in_part_is_walked_again_hourly(self) -> None:
        self.ino.refuse = {str(self.local / "c"): errno.EACCES}
        await self.watch()
        walks = 0
        collect = watching._collect_dirs

        def counted(*args: Any) -> tuple[list[str], bool]:
            nonlocal walks
            walks += 1
            return collect(*args)

        with patch.object(watching, "_collect_dirs", counted):
            for _ in range(3):
                await self.start()
                await self.finish({"success": True})
                await asyncio.gather(*self.d._tasks)
            self.assertEqual(walks, 0, "not after every sync")
            self.f.watch_retry_at = time.time() - 1
            await self.start()
            await self.finish({"success": True})
            await asyncio.gather(*self.d._tasks)
        self.assertEqual(walks, 1)

    async def test_a_failed_read_counts_as_lost_events(self) -> None:
        await self.watch()

        self.ino.read = Mock(side_effect=OSError(errno.EIO, "I/O error"))
        self.d._on_inotify()
        self.assertEqual(self.f.watched_since, 0)
        self.assertTrue(self.f.dirty_since)

    async def test_lost_events_and_lost_watches(self) -> None:
        await self.watch()
        # Events lost: among them, perhaps, a directory created with no watch yet
        self.ino.events.append(Event(-1, IN_Q_OVERFLOW, 0, ""))
        self.d._on_inotify()
        self.assertEqual(self.f.watched_since, 0)
        self.assertTrue(self.f.dirty_since)
        (self.local / "unseen").mkdir()
        await self.start()
        await self.finish({"success": True})
        await asyncio.gather(*self.d._tasks)
        self.assertIn(str(self.local / "unseen"), self.ino.wds)
        self.assertTrue(self.f.watched_since)
        for path, mask in (
            (str(self.local / "a"), IN_UNMOUNT),
            (str(self.local), IN_DELETE_SELF),
            (str(self.local), IN_MOVE_SELF),
        ):
            with self.subTest(mask=mask):
                await self.watch()
                self.assertTrue(self.f.watched_since)
                self.event(path, mask)
                self.event(path, IN_IGNORED)
                self.assertEqual(self.f.watched_since, 0)
        await self.watch()
        self.d._unwatch_folder("a")
        self.assertEqual(self.f.watched_since, 0)


if __name__ == "__main__":
    unittest.main()
