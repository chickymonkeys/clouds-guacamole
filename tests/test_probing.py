#!/usr/bin/env python3
"""Timed checks left out when neither the cloud nor this device changed (no rclone, no network).

python3 tests/test_probing.py
"""

import asyncio
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import unittest
import urllib.error
from collections.abc import Callable
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

sys.dont_write_bytecode = True
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "lib"))
sys.path.insert(0, str(REPO))

from guac import cloud_api, cloud_changes, config, drive_changes, filters, util
from guac.daemon import Folder, probing
from guac.daemon.probing import FULL_CHECK_MAX
from guac.inotify import (
    IN_CLOSE_WRITE,
    IN_CREATE,
    IN_MODIFY,
    IN_MOVED_FROM,
    IN_MOVED_TO,
    WATCH_MASK,
    Event,
    Inotify,
)

from tests.recovery_sandbox import FakeInotify, MockedJobs

IDS = drive_changes.FolderIds(
    frozenset({"f", "x"}),
    {"top": ("Top", frozenset({"r"}))},
    frozenset({("r", "top"), ("top", "f")}),
)


def lists_until_given_up(give_up: Any) -> object:
    """A listing that goes on until it is given up on (5 s at most)."""
    stop = time.monotonic() + 5
    while not give_up() and time.monotonic() < stop:
        time.sleep(0.01)
    raise cloud_changes.CloudError("given up")


async def until(
    cond: Callable[[], object], secs: float, each: Callable[[], Any] | None = None
) -> bool:
    """Whether cond() held within secs, awaiting each() before every look."""
    stop = time.monotonic() + secs
    while True:
        if each is not None:
            await each()
        if cond() or time.monotonic() > stop:
            return bool(cond())
        await asyncio.sleep(0.01)


class Feed:
    """A drive's change feed, saying what each test wants."""

    def __init__(self) -> None:
        self.answer: object = "same"  # "same", "changed", or an exception to raise
        self.calls: list[str] = []  # take, probe, list, and the syncs, in order
        self.gate: threading.Event | None = None  # a probe hangs until it is set
        self.taken = 0
        self.probed_with: list[object] = []  # the IDs each probe was given
        self.give_up: Any = None  # what the last probe was given to stop reading pages
        # (give_up) -> what folder_ids answers, or raises
        self.listing: Any = lambda give_up: IDS

    def take(self, path: str) -> str:
        self.calls.append("take")
        self.taken += 1
        return f"c{self.taken}"

    def probe(self, cursor: str, ids: object = None, give_up: Any = None) -> str | None:
        self.calls.append("probe")
        self.probed_with.append(ids)
        self.give_up = give_up
        if self.gate is not None:
            self.gate.wait(10)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return None if self.answer == "changed" else cursor + "+"

    def folder_ids(self, path: str, give_up: Any) -> object:
        self.calls.append("list")
        return self.listing(give_up)


class Probing(MockedJobs):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.feed = Feed()
        self.d._cloud_account = Mock(return_value=self.feed)
        self.d.engine_state = "running"

        async def rc(method: str, params: dict, **kw: object) -> dict:
            if method == "sync/bisync":
                self.feed.calls.append(f"bisync {Path(params['path2']).name}")
            return {"jobid": 1}

        self.rc_mock.side_effect = rc
        # Whatever the test machine's own filesystems: the folders are on a local one
        self.mounts = {"/": {"fstype": "ext4", "source": "/dev/sda1"}}
        mounts = patch.object(util, "read_mountinfo", lambda: dict(self.mounts))
        mounts.start()
        self.addCleanup(mounts.stop)
        self.ino = FakeInotify()
        await self.ready(self.f)

    async def watched(self, f: Folder) -> None:
        """Every directory of f watched, by a real watch pass on a stand-in for inotify."""
        if isinstance(self.d._watch_folder, Mock):
            del self.d._watch_folder  # the real one
        self.d.inotify = cast(Inotify, self.ino)
        self.d._watch_folder(f)
        await asyncio.gather(*self.d._tasks)
        self.assertTrue(f.watched_since)

    async def ready(self, f: Folder) -> None:
        """f fully watched, after a full sync that succeeded: its next check may be left out."""
        await self.watched(f)
        f.next_due, f.asked_for = 0, True  # as if asked for: no Drive listing first
        self.d._forget_cursor(f)
        await self.passes()
        self.assertTrue(f.job_id, "the sync started")
        await self.d._finish_sync(f, {"success": True})

    async def passes(self) -> None:
        """Scheduler passes, each waiting for what it asked the cloud, and for what that
        started in turn (a watch pass), until none asks."""
        for _ in range(5):
            await self.d._start_due_folders()
            if not self.d._tasks:
                return
            while self.d._tasks:
                await asyncio.gather(*self.d._tasks)

    def syncs(self) -> int:
        return sum(c.startswith("bisync") for c in self.feed.calls)

    def probes(self) -> int:
        return self.feed.calls.count("probe")

    async def check(self, f: Folder | None = None) -> bool:
        """f's timer is up: whether a sync ran (and succeeded)."""
        f = f or self.f
        before = self.syncs()
        f.next_due = min(f.next_due, time.time() - 1)
        await self.passes()
        if self.syncs() == before:
            return False
        await self.d._finish_sync(f, {"success": True})
        return True

    async def assert_skipped(self) -> None:
        self.assertFalse(await self.check(), "nothing changed: no sync")

    async def assert_runs_without_asking(self) -> None:
        probes = self.probes()
        self.assertTrue(await self.check(), "a full check")
        self.assertEqual(self.probes(), probes, "decided without the cloud")


class Skipping(Probing):
    async def test_a_quiet_check_is_skipped(self) -> None:
        full = self.f.full_sync_at
        with self.assertLogs("guac", "INFO") as logs:
            await self.assert_skipped()
        now = time.time()
        self.assertEqual(self.probes(), 1)
        self.assertGreater(self.f.next_due, now + 5 * 60 - 5, "the timer starts again")
        self.assertIn(
            "sync a: no changes in the cloud or on this device, check skipped",
            "\n".join(logs.output),
        )
        # The panel shows a check just now; the full listing is still the old one
        self.assertAlmostEqual(self.state()["lastSync"], now, delta=2)
        self.assertEqual(self.state()["state"], "synced")
        self.assertEqual(self.f.full_sync_at, full)
        self.assertEqual(self.f.cursor and self.f.cursor.value, "c1+", "moved on")
        await self.assert_skipped()

    async def test_a_change_in_the_cloud_or_no_answer_runs_the_check(self) -> None:
        for answer in (
            "changed",
            cloud_changes.CloudError("HTTP 409"),
            RuntimeError("anything else"),
        ):
            with self.subTest(answer=answer):
                await self.ready(self.f)
                await self.assert_skipped()
                self.feed.answer = answer
                self.assertTrue(await self.check())
                # A cloud that couldn't answer isn't asked for a cursor before the sync
                calls = ["probe", "take", "bisync a"]
                if answer != "changed":
                    calls.remove("take")
                self.assertEqual(self.feed.calls[-len(calls) :], calls)
                self.feed.answer = "same"

    async def test_a_probe_that_hangs_runs_the_check(self) -> None:
        self.feed.gate = threading.Event()
        try:
            with (
                patch("guac.daemon.probing.CLOUD_TIMEOUT", 0.2),
                self.assertLogs("guac", "INFO") as logs,
            ):
                self.assertTrue(await self.check())
        finally:
            self.feed.gate.set()
        self.assertIn("no answer in", "\n".join(logs.output))

    async def test_a_local_edit_runs_the_check_without_asking(self) -> None:
        await self.assert_skipped()
        self.d._mark_folder_dirty(self.f, time.time() - 60)
        await self.assert_runs_without_asking()
        await self.assert_skipped()

    async def test_a_folder_not_fully_watched_runs_its_check(self) -> None:
        def unwatched(f: Folder) -> None:
            f.watching = False

        def incomplete(f: Folder) -> None:
            f.watch_complete = False

        def pending(f: Folder) -> None:
            f.watch_pending = 1

        def gap_since_the_sync(f: Folder) -> None:
            f.watched_since = time.monotonic()

        for flip in (unwatched, incomplete, pending, gap_since_the_sync):
            with self.subTest(flip=flip.__name__):
                await self.ready(self.f)
                await self.assert_skipped()
                flip(self.f)
                self.d._update_watched_since(self.f)  # as the daemon does after each
                await self.assert_runs_without_asking()
                if flip is pending:
                    self.f.watch_pending = 0  # the pass it stood for never comes

    async def test_a_clock_set_back_cannot_hide_a_gap_in_watching(self) -> None:
        await self.assert_skipped()
        # A gap since the last full sync, then all watched again
        self.f.watched_since = 0
        with patch("time.time", Mock(return_value=time.time() - 3600)):
            self.d._update_watched_since(self.f)  # after the clock went back an hour
        self.assertTrue(await self.check())

    async def test_a_lost_cursor_runs_the_check(self) -> None:
        async def failed_sync() -> None:
            self.d._mark_folder_dirty(self.f, time.time() - 60)
            self.f.next_due = 0
            await self.passes()
            await self.d._finish_sync(self.f, self.failed_job("x"))
            # Only the cursor is missing now
            self.f.retry_at = self.f.backoff = 0
            self.f.error = self.f.error_kind = ""
            self.f.dirty_since, self.f.dirty_during_run = 0, False

        async def resync_pending() -> None:
            self.f.resync_reason = "manual"

        async def filters_changed() -> None:
            since = self.f.watched_since
            self.d._filters_changed(self.f)
            # Rewatched at once: only the cursor is missing
            self.f.watch_complete, self.f.watched_since = True, since

        for lose in (failed_sync, resync_pending, filters_changed):
            with self.subTest(lose=lose.__name__):
                await self.assert_skipped()
                await lose()
                await self.assert_runs_without_asking()
        await self.assert_skipped()

    async def test_a_restarted_daemon_checks_in_full_first(self) -> None:
        d = self.new_daemon()
        d._cloud_account = Mock(return_value=self.feed)
        d.rc = self.rc_mock
        d._start_worker = AsyncMock(return_value=SimpleNamespace(rcc=None))
        d._stop_worker = AsyncMock()
        self.d, self.f = d, d.folders["a"]
        self.f.initialized = True
        await self.watched(self.f)
        d.engine_state = "running"
        await self.assert_runs_without_asking()
        await self.assert_skipped()

    async def test_a_full_check_at_least_every_six_hours(self) -> None:
        now = [time.time()]
        start = now[0]
        with patch("time.time", lambda: now[0]):
            await self.ready(self.f)
            full = self.f.full_sync_at
            skipped = 0
            while not await self.check() and skipped < 100:
                self.assertEqual(self.f.full_sync_at, full)
                self.assertEqual(self.f.last_sync, now[0])
                skipped += 1
                now[0] += 10 * 60
        self.assertEqual(now[0] - start, FULL_CHECK_MAX)
        self.assertEqual(skipped, FULL_CHECK_MAX // 600)
        self.assertEqual(self.f.full_sync_at, now[0])

    async def test_the_cursor_comes_before_the_sync_and_goes_if_it_fails(self) -> None:
        self.assertEqual(self.feed.calls, ["take", "bisync a"])
        await self.assert_skipped()
        self.d._mark_folder_dirty(self.f, time.time() - 60)
        self.f.next_due = 0
        await self.passes()
        self.assertEqual(self.feed.calls[-2:], ["take", "bisync a"])
        self.assertEqual(self.f.next_cursor and self.f.next_cursor.value, "c2")
        self.assertIsNone(self.f.cursor, "not trusted until the sync succeeds")
        await self.d._finish_sync(self.f, self.failed_job("x"))
        self.assertIsNone(self.f.cursor)
        self.assertIsNone(self.f.next_cursor)
        # Its retry doesn't wait on the cloud first: that may well be what failed
        self.f.retry_at, self.f.last_event = 0, time.time() - 60
        await self.passes()
        self.assertEqual(self.feed.calls[-2:], ["bisync a", "bisync a"])

    async def test_an_rclone_conf_it_cannot_read_stops_no_check(self) -> None:
        del self.d._cloud_account  # the real one
        self.d.remotes["Cloud"]["type"] = "dropbox"
        self.d.rclone_config_path = str(self.root / "rclone.conf")
        broken = patch.object(
            cloud_changes.Account, "supported", side_effect=RecursionError("deep")
        )
        with broken, self.assertLogs("guac", "INFO") as logs:
            for _ in range(2):
                self.assertTrue(await self.check())
        told = [line for line in logs.output if "can't be read" in line]
        self.assertEqual(len(told), 1)
        self.assertIn("RecursionError", told[0])

    async def test_a_sync_asked_for_never_skips(self) -> None:
        await self.assert_skipped()
        await self.d.cmd_sync_now({"id": "a"})
        await self.assert_runs_without_asking()
        await self.assert_skipped()
        # Asked while a sync runs: that one may have looked before what the user means
        self.d._mark_folder_dirty(self.f, time.time() - 60)
        await self.passes()
        self.assertTrue(self.f.job_id)
        await self.d.cmd_sync_now({"id": "a"})
        await self.d._finish_sync(self.f, {"success": True})
        await self.assert_runs_without_asking()


class LocalChanges(Probing):
    """What inotify reports, as a folder's own rules see it."""

    def event(self, name: str, mask: int = IN_CLOSE_WRITE) -> None:
        (self.local / name).write_text("edited")
        self.ino.events.append(Event(self.ino.wds[str(self.local)], mask, 0, name))
        self.d._on_inotify()
        if self.f.dirty_since:  # settled, as if a minute ago
            self.f.dirty_since = self.f.last_event = time.time() - 60

    async def test_a_temp_name_the_folder_syncs_runs_the_check(self) -> None:
        # Its own list replaces filters.txt: *.tmp syncs there
        self.f.excludes = ["node_modules"]
        self.f.filters_md5 = filters.digest(self.d._filters_of(self.f)[1])
        await self.assert_skipped()
        self.assertFalse(self.d._matcher(self.f).ignored("draft.tmp"))
        self.event("draft.tmp")
        self.assertFalse(self.f.dirty_since, "a temp name still wakes nothing")
        self.assertTrue(await self.check())

    async def test_a_temp_name_the_global_filters_sync_runs_the_check(self) -> None:
        await self.assert_skipped()
        self.assertFalse(self.d._matcher(self.f).ignored("x.kate-swp"))
        self.event("x.kate-swp")
        self.assertTrue(await self.check())

    async def test_a_name_never_synced_changes_nothing(self) -> None:
        self.assertTrue(self.d._matcher(self.f).ignored("x.tmp"))
        self.event("x.tmp")
        await self.assert_skipped()

    async def test_a_file_written_and_still_open_runs_the_check(self) -> None:
        await self.assert_skipped()
        self.event("app.log", IN_MODIFY)
        self.assertFalse(self.f.dirty_since, "only closing it wakes the syncer")
        self.assertTrue(await self.check())
        # Written while a sync runs, perhaps after bisync looked
        await self.assert_skipped()
        self.d._mark_folder_dirty(self.f, time.time() - 60)
        await self.passes()
        self.assertTrue(self.f.job_id)
        self.event("app.log", IN_MODIFY)
        await self.d._finish_sync(self.f, {"success": True})
        self.assertIsNone(self.f.cursor)

    async def test_writes_are_asked_for_from_before_the_cursor_is_taken(self) -> None:
        await self.assert_skipped()
        cursor = self.f.cursor
        assert cursor is not None
        self.assertLess(0, self.f.modify_since)
        self.assertLessEqual(self.f.modify_since, cursor.at)
        self.assertEqual(self.ino.masks[str(self.local)], WATCH_MASK | IN_MODIFY)
        self.event("app.log", IN_MODIFY)
        self.assertEqual(self.ino.masks[str(self.local)], WATCH_MASK, "quiet again")
        self.assertTrue(await self.check())
        for since in (0.0, cursor.at + 1):
            with self.subTest(modify_since=since):
                await self.ready(self.f)
                await self.assert_skipped()
                self.f.modify_since = since  # dropped, or asked for only after the take
                self.assertTrue(await self.check())

    async def test_a_folder_moved_away_through_a_parent_runs_the_check(self) -> None:
        await self.assert_skipped()
        # Renaming a parent tells the folder's own watches nothing
        os.rename(self.local, self.root / "moved-away")
        await self.check()
        self.assertEqual(self.f.attention_code, "missing_local")

    async def test_another_folder_in_its_place_runs_the_check(self) -> None:
        await self.assert_skipped()
        os.rename(self.local, self.root / "moved-away")
        self.local.mkdir()
        (self.local / "new.md").write_text("unseen")
        self.assertTrue(await self.check())
        # The folder now at that path is the one watched, and vouched for from then on: the
        # sync took a cursor once it was
        st = self.local.stat()
        self.assertEqual(self.f.local_id, (st.st_dev, st.st_ino))
        self.assertEqual(self.feed.calls[-2:], ["take", "bisync a"])
        await self.assert_skipped()

    async def test_a_folder_that_can_never_skip_asks_the_cloud_nothing(self) -> None:
        root = str(self.root.resolve())
        network = {"fstype": "nfs4", "source": "server:/x"}
        for found in ("from the start", "later"):
            with self.subTest(found=found):
                self.mounts = {"/": {"fstype": "ext4", "source": "x"}}
                if found == "from the start":
                    self.mounts[root] = network
                await self.ready(self.f)
                self.mounts[root] = network
                start = len(self.feed.calls)
                for _ in range(3):
                    self.assertTrue(await self.check())
                self.d._mark_folder_dirty(self.f, time.time() - 60)
                self.assertTrue(await self.check(), "a local edit")
                self.assertEqual(self.feed.calls[start:], ["bisync a"] * 4)

    async def test_a_folder_inotify_cannot_vouch_for_runs_the_check(self) -> None:
        root = str(self.root.resolve())
        for kind, mounts in (
            ("network", {root: {"fstype": "nfs4", "source": "server:/x"}}),
            ("fuse", {root: {"fstype": "fuse.sshfs", "source": "host:"}}),
            (
                "mounted inside",
                {f"{root}/local/sub": {"fstype": "ext4", "source": "x"}},
            ),
            ("unknown", {}),
        ):
            with self.subTest(kind=kind):
                await self.ready(self.f)
                await self.assert_skipped()
                self.mounts = {"/": {"fstype": "ext4", "source": "x"}, **mounts}
                if kind == "unknown":
                    self.mounts = {}
                self.assertTrue(await self.check())
                self.mounts = {"/": {"fstype": "ext4", "source": "x"}}

    async def test_an_edit_runs_the_check(self) -> None:
        await self.assert_skipped()
        self.event("draft.md")
        self.assertTrue(self.f.dirty_since)
        self.assertTrue(await self.check())


class Scheduler(Probing):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        other = self.root / "other"
        other.mkdir()
        cfg = config.load()
        cfg["remotes"]["Cloud"]["folders"].append(
            {"id": "b", "path": "b", "local": str(other)}
        )
        config.save(cfg)
        self.d.cfg = config.load()
        self.d._rebuild_folders()
        self.b = self.d.folders["b"]
        self.b.initialized, self.b.filters_md5 = True, self.f.filters_md5
        await self.ready(self.b)
        self.feed.gate = threading.Event()
        self.addCleanup(self.feed.gate.set)

    async def test_a_hanging_probe_holds_up_no_other_folder(self) -> None:
        self.f.next_due = time.time() - 1
        await self.d._start_due_folders()
        self.assertEqual(self.f.asking_cloud, "probe")
        await self.d._start_due_folders()
        self.assertEqual(len(self.d._tasks), 1, "asked once at a time")
        self.d._mark_folder_dirty(self.b, time.time() - 60)
        started = time.monotonic()
        while not self.b.job_id and time.monotonic() - started < 3:
            await self.d._start_due_folders()
            await asyncio.sleep(0.02)
        self.assertTrue(self.b.job_id, "b's edit syncs while a's probe hangs")
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(self.f.asking_cloud, "probe")
        assert self.feed.gate is not None
        self.feed.gate.set()
        await asyncio.gather(*self.d._tasks)

    async def probing(self) -> None:
        """a's timer is up, and its probe is under way: it hangs until the gate opens."""
        self.f.next_due = time.time() - 1
        await self.d._start_due_folders()
        self.assertEqual(self.f.asking_cloud, "probe")
        while "probe" not in self.feed.calls[-1:]:
            await asyncio.sleep(0.01)

    async def test_a_sync_asked_for_while_the_cloud_is_asked_runs(self) -> None:
        await self.probing()
        await self.d.cmd_sync_now({"id": "a"})
        assert self.feed.gate is not None
        self.feed.gate.set()
        with self.assertNoLogs("guac", "INFO"):
            await asyncio.gather(*self.d._tasks)
        await self.passes()
        self.assertEqual(self.feed.calls[-3:], ["probe", "take", "bisync a"])

    async def test_a_folder_removed_while_the_cloud_is_asked(self) -> None:
        await self.probing()
        cfg = config.load()
        cfg["remotes"]["Cloud"]["folders"] = [
            spec for spec in cfg["remotes"]["Cloud"]["folders"] if spec["id"] != "a"
        ]
        config.save(cfg)
        self.d.cfg = config.load()
        self.d._rebuild_folders()
        assert self.feed.gate is not None
        self.feed.gate.set()
        with self.assertNoLogs("guac", "INFO"):
            await asyncio.gather(*self.d._tasks)
        self.assertEqual(self.feed.calls[-1], "probe", "nothing more asked")

    async def test_paused_or_offline_while_the_cloud_is_asked(self) -> None:
        def pause() -> None:
            self.f.paused = True

        def work_offline() -> None:
            self.d.cfg["work_offline"] = True

        for hold in (pause, work_offline):
            with self.subTest(hold=hold.__name__):
                self.feed.answer = "changed" if hold is work_offline else "same"
                checked, taken = self.f.last_sync, self.feed.taken
                await self.probing()
                hold()
                assert self.feed.gate is not None
                self.feed.gate.set()
                await asyncio.gather(*self.d._tasks)
                self.assertEqual(self.f.last_sync, checked, "not shown as checked")
                self.assertEqual(self.feed.taken, taken, "nothing more asked")
                self.f.paused, self.d.cfg["work_offline"] = False, False
                self.feed.gate = threading.Event()
                self.feed.answer = "same"
                await self.ready(self.f)

    async def test_without_a_network_the_cloud_is_not_asked(self) -> None:
        self.d.online = False
        calls = list(self.feed.calls)
        self.assertTrue(await self.check())
        self.assertEqual(self.feed.calls, [*calls, "bisync a"])

    async def test_a_folder_that_changed_while_asked_is_not_skipped(self) -> None:
        self.f.next_due = time.time() - 1
        await self.d._start_due_folders()
        self.assertEqual(self.f.asking_cloud, "probe")
        self.d._mark_folder_dirty(self.f, time.time() - 60)
        assert self.feed.gate is not None
        self.feed.gate.set()
        await asyncio.gather(*self.d._tasks)
        self.assertLess(self.f.next_due, time.time(), "not pushed back")
        await self.passes()
        self.assertEqual(self.feed.calls[-3:], ["probe", "take", "bisync a"])


class DriveIds(Probing):
    """On Drive, a folder's items listed after its cursor: only their changes count."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.d.remotes["Cloud"]["type"] = "drive"

    async def listed(self, times: int = 1) -> None:
        """Until the cloud was asked times for listings, or the test fails."""
        listed = await until(lambda: self.feed.calls.count("list") >= times, 5)
        self.assertTrue(listed, "never listed")

    async def listing_started(self) -> None:
        """a's timer is up, the cloud says it changed: its listing is under way."""
        self.feed.answer = "changed"
        self.f.next_due = time.time() - 1
        await self.d._start_due_folders()
        await self.listed()

    async def changed_in_the_cloud(self) -> list[str]:
        """A timed check the cloud says is needed, run: what was asked for it."""
        self.feed.answer = "changed"
        start = len(self.feed.calls)
        self.assertTrue(await self.check())
        self.feed.answer = "same"
        return self.feed.calls[start:]

    async def test_a_routine_check_lists_the_folder_after_its_cursor(self) -> None:
        self.assertEqual(
            await self.changed_in_the_cloud(), ["probe", "take", "list", "bisync a"]
        )
        self.assertIs(self.f.cursor and self.f.cursor.ids, IDS)
        for _ in range(2):
            await self.assert_skipped()
        self.assertEqual(self.feed.probed_with[-2:], [IDS, IDS], "kept as it moves on")

    async def test_nothing_waiting_on_a_sync_waits_for_a_listing(self) -> None:
        async def edited() -> None:
            self.d._mark_folder_dirty(self.f, time.time() - 60)

        async def asked_for() -> None:
            await self.d.cmd_sync_now({"id": "a"})

        async def asked_for_while_it_ran() -> None:
            self.d._mark_folder_dirty(self.f, time.time() - 60)
            await self.passes()
            await self.d.cmd_sync_now({"id": "a"})
            await self.d._finish_sync(self.f, {"success": True})

        async def resync() -> None:
            self.f.resync_reason = "manual"

        async def on_dropbox() -> None:
            self.d.remotes["Cloud"]["type"] = "dropbox"
            self.f.next_due = time.time() - 1
            self.feed.answer = "changed"

        for why in (edited, asked_for, asked_for_while_it_ran, resync, on_dropbox):
            with self.subTest(why=why.__name__):
                start = len(self.feed.calls)
                await why()
                self.assertTrue(await self.check())
                self.assertEqual(self.feed.calls[start:][-2:], ["take", "bisync a"])
                self.assertIsNone(self.f.cursor and self.f.cursor.ids)
                self.d.remotes["Cloud"]["type"] = "drive"
                self.feed.answer = "same"
        self.assertIn("list", await self.changed_in_the_cloud(), "but a routine one")

    async def test_a_probe_stops_reading_a_long_feed_in_time(self) -> None:
        """Pages of changes one after another hold a probes' slot: the probe stops reading
        well before it is given up on, and the check runs in full."""
        await self.changed_in_the_cloud()
        with patch.object(probing, "PROBE_READING", 0.05):
            await self.assert_skipped()
            give_up = self.feed.give_up
            self.assertFalse(give_up())
            await asyncio.sleep(0.06)
            self.assertTrue(give_up())
        self.assertLess(probing.PROBE_READING, probing.CLOUD_TIMEOUT)

    async def test_an_item_added_here_after_the_listing_forgets_it(self) -> None:
        """Moved in, made or renamed after the listing: the sync uploads it under an ID not
        listed, and the cloud could move it out again before the next probe."""
        self.feed.answer = "changed"
        self.f.next_due = time.time() - 1
        await self.passes()
        self.assertTrue(self.f.job_id)
        self.assertIs(self.f.next_cursor and self.f.next_cursor.ids, IDS)
        (self.local / "report.md").write_text("moved in")
        wd = self.ino.wds[str(self.local)]
        self.ino.events.append(Event(wd, IN_MOVED_TO, 0, "report.md"))
        self.d._on_inotify()
        await self.d._finish_sync(self.f, {"success": True})
        cursor = self.f.cursor
        self.assertEqual(cursor and (cursor.value, cursor.ids), ("c2", None))

    async def test_an_edit_as_the_listing_ends_drops_it_too(self) -> None:
        def edited_meanwhile(give_up: Any) -> object:
            self.f.dirty_since = time.time()  # in the last wait for the listing
            return IDS

        self.feed.listing = edited_meanwhile
        await self.listing_started()
        await asyncio.gather(*self.d._tasks)
        cursor = self.f.next_cursor
        self.assertEqual(cursor and (cursor.value, cursor.ids), ("c2", None))

    async def test_a_listing_of_no_use_is_not_asked_again_for_a_while(self) -> None:
        def offline(give_up: Any) -> object:
            raise cloud_changes.CloudError("network")

        for listing, again in (
            (lambda give_up: None, False),
            (lists_until_given_up, False),
            (offline, True),
        ):
            with self.subTest(again=again), patch.object(probing, "LIST_TIMEOUT", 0.2):
                self.f.list_again_at = 0.0
                self.feed.listing = listing
                self.assertIn("list", await self.changed_in_the_cloud())
                self.assertEqual("list" in await self.changed_in_the_cloud(), again)
        self.f.list_again_at = time.time() - 1
        self.feed.listing = lambda give_up: IDS
        self.assertIn("list", await self.changed_in_the_cloud(), "tried again, later")

    async def test_an_edit_ends_the_listing_and_its_sync_starts(self) -> None:
        self.feed.listing = lists_until_given_up
        await self.listing_started()
        self.d._mark_folder_dirty(self.f, time.time() - 60)
        started = time.monotonic()
        with self.assertNoLogs("guac", "INFO"):
            await asyncio.gather(*self.d._tasks)
        self.assertLess(time.monotonic() - started, 1)
        cursor = self.f.next_cursor
        self.assertEqual(cursor and (cursor.value, cursor.ids), ("c2", None))
        await self.passes()
        self.assertEqual(self.feed.calls[-1], "bisync a")

    async def test_what_the_sync_writes_here_forgets_its_listing(self) -> None:
        """An item that came after the listing, written here by the sync, and gone from
        the folder before the next probe: only the sync's own write tells. drive_changes
        relies on it."""
        self.feed.answer = "changed"
        self.f.next_due = time.time() - 1
        await self.passes()
        self.assertTrue(self.f.job_id)
        self.assertIs(self.f.next_cursor and self.f.next_cursor.ids, IDS)
        (self.local / "came.md").write_text("brought down")
        wd = self.ino.wds[str(self.local)]
        self.ino.events.append(Event(wd, IN_MODIFY, 0, "came.md"))
        self.ino.events.append(Event(wd, IN_CLOSE_WRITE, 0, "came.md"))
        self.d._on_inotify()
        await self.d._finish_sync(self.f, {"success": True})
        self.assertIsNone(self.f.cursor, "no cursor, with its IDs, outlives the write")
        self.assertFalse(
            self.d._may_skip(self.f, time.time()), "its next check is full"
        )

    async def test_an_edit_waits_for_no_page_under_way(self) -> None:
        """The second review's case (test_daemon2.py): a page that takes long (a slow
        socket, DNS) holds up no sync of an edit."""

        def listing(give_up: Any) -> object:
            while not give_up():
                time.sleep(3)  # one page
            raise cloud_changes.CloudError("given up")

        self.feed.listing = listing
        await self.listing_started()
        self.d._mark_folder_dirty(self.f, time.time() - 60)
        started = time.monotonic()
        with self.assertNoLogs("guac", "INFO"):
            await asyncio.gather(*self.d._tasks)
        self.assertLess(time.monotonic() - started, 1)
        await self.passes()
        self.assertEqual(self.feed.calls[-1], "bisync a")

    async def test_a_file_the_sync_brings_under_a_temp_name_forgets_it_too(
        self,
    ) -> None:
        """As rclone writes (the second review's test_pin4.py): name.XXXX.partial, then
        renamed. An empty file is never written to: no IN_MODIFY, only the rename tells.
        Whatever runs after, no probe is ever given the IDs listed before."""
        for written in (False, True):
            with self.subTest(written=written):
                self.feed.answer = "changed"
                self.f.next_due = time.time() - 1
                await self.passes()
                self.assertIs(self.f.next_cursor and self.f.next_cursor.ids, IDS)
                part = "came.md.a1b2c3d4.partial"
                (self.local / "came.md").write_text("x" if written else "")
                wd = self.ino.wds[str(self.local)]
                self.ino.events += [
                    Event(wd, IN_CREATE, 0, part),
                    *([Event(wd, IN_MODIFY, 0, part)] if written else []),
                    Event(wd, IN_CLOSE_WRITE, 0, part),
                    Event(wd, IN_MOVED_FROM, 1, part),
                    Event(wd, IN_MOVED_TO, 1, "came.md"),
                ]
                self.d._on_inotify()
                await self.d._finish_sync(self.f, {"success": True})
                self.assertFalse(self.d._may_skip(self.f, time.time()))
                self.feed.answer = "same"
                probes = len(self.feed.probed_with)
                for _ in range(3):
                    self.f.last_event = time.time() - 60
                    self.f.next_due = min(self.f.next_due, time.time() - 1)
                    await self.passes()
                    if self.f.job_id:
                        await self.d._finish_sync(self.f, {"success": True})
                self.assertNotIn(IDS, self.feed.probed_with[probes:])
                await self.ready(self.f)

    async def test_a_write_while_it_lists_ends_it_and_its_sync_starts(self) -> None:
        """A file written and still open: no close, so not dirty, but the cursor goes."""

        self.feed.listing = lists_until_given_up
        await self.listing_started()
        self.d._forget_cursor(self.f)  # as IN_MODIFY does
        started = time.monotonic()
        with self.assertNoLogs("guac", "INFO"):
            await asyncio.gather(*self.d._tasks)
        self.assertLess(time.monotonic() - started, 1)
        await self.passes()
        self.assertEqual(self.feed.calls[-3:], ["take", "list", "bisync a"])
        self.assertEqual(self.f.next_cursor and self.f.next_cursor.value, "")

    async def test_a_listing_that_fails_or_hangs_keeps_just_the_cursor(self) -> None:
        gate = threading.Event()
        self.addCleanup(gate.set)

        def fails(give_up: Any) -> object:
            raise cloud_changes.CloudError("HTTP 500")

        def hangs(give_up: Any) -> object:
            gate.wait(10)  # deaf to give_up: guacd stops waiting all the same
            return IDS

        for listing, said in ((fails, "HTTP 500"), (hangs, "no answer in 0 s")):
            with (
                self.subTest(said=said),
                patch("guac.daemon.probing.LIST_TIMEOUT", 0.2),
                self.assertLogs("guac", "INFO") as logs,
            ):
                self.feed.listing = listing
                calls = await self.changed_in_the_cloud()
                self.assertEqual(calls[-2:], ["list", "bisync a"])
                self.assertIsNone(self.f.cursor and self.f.cursor.ids)
                self.assertIn(
                    f"sync a: could not list its items in Drive ({said})",
                    "\n".join(logs.output),
                )

    async def test_listings_hold_up_no_probe(self) -> None:
        gate, ran = threading.Event(), []
        self.addCleanup(gate.set)
        self.feed.listing = lambda give_up: gate.wait(10) and IDS
        feed = cast(cloud_changes.Account, self.feed)
        cursor = self.f.next_cursor = probing.Cursor("c", time.monotonic())
        listings = [
            asyncio.ensure_future(self.d._list_ids(self.f, cursor, feed))
            for _ in range(3)
        ]
        await self.listed(3)
        with patch("guac.daemon.probing.CLOUD_TIMEOUT", 1):
            await self.d._cloud(ran.append, "a probe's turn")
        self.assertEqual(ran, ["a probe's turn"])
        gate.set()
        self.assertEqual(await asyncio.gather(*listings), [IDS] * 3)


class ListingSlots(Probing):
    """Listings of Drive folders under way, while other folders sync."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        cfg = config.load()
        for fid in "bcd":
            local = self.root / f"kept-{fid}"
            local.mkdir()
            cfg["remotes"]["Cloud"]["folders"].append(
                {"id": fid, "path": fid, "local": str(local)}
            )
        config.save(cfg)
        self.d.cfg = config.load()
        self.d._rebuild_folders()
        for fid in "bcd":
            g = self.d.folders[fid]
            g.initialized, g.filters_md5 = True, self.f.filters_md5
            await self.ready(g)
        self.d.remotes["Cloud"]["type"] = "drive"
        self.feed.answer = "changed"

        self.feed.listing = lists_until_given_up

    def listing_folders(self) -> list[str]:
        return sorted(f.id for f in self.d.folders.values() if f.asking_cloud == "list")

    async def start_routine_checks(self, *fids: str) -> None:
        for fid in fids:
            self.d.folders[fid].next_due = time.time() - 1
        lists = min(len(fids), probing.MAX_LISTINGS)
        await until(
            lambda: len(self.listing_folders()) >= lists, 2, self.d._start_due_folders
        )

    async def test_an_edit_elsewhere_never_waits_for_listings(self) -> None:
        """The review's case (test_slots.py), with the listings running for real."""
        await self.start_routine_checks("a", "b", "c")
        self.assertEqual(len(self.listing_folders()), 2, "two at most")
        d = self.d.folders["d"]
        self.d._mark_folder_dirty(d, time.time() - 60)
        synced = await until(lambda: d.job_id, 1, self.d._start_due_folders)
        self.assertTrue(synced, "d's edit syncs while two folders list")
        self.assertEqual(self.feed.calls.count("list"), 2)
        self.assertIn(
            "bisync c", self.feed.calls, "the third checked without a listing"
        )
        for f in self.d.folders.values():
            f.paused = True  # ends the listings
        await asyncio.gather(*self.d._tasks)

    async def test_a_folder_paused_or_removed_while_it_lists_ends_it(self) -> None:
        def pause() -> None:
            self.f.paused = True

        def remove() -> None:
            cfg = config.load()
            cfg["remotes"]["Cloud"]["folders"] = [
                spec for spec in cfg["remotes"]["Cloud"]["folders"] if spec["id"] != "a"
            ]
            config.save(cfg)
            self.d.cfg = config.load()
            self.d._rebuild_folders()

        for hold in (pause, remove):
            with self.subTest(hold=hold.__name__):
                self.feed.answer = "same"
                await self.ready(self.f)
                self.feed.answer = "changed"
                self.feed.calls.clear()
                await self.start_routine_checks("a")
                self.assertEqual(self.listing_folders(), ["a"])
                hold()
                started = time.monotonic()
                with self.assertNoLogs("guac", "INFO"):
                    await asyncio.gather(*self.d._tasks)
                self.assertLess(time.monotonic() - started, 1)
                self.assertNotIn("bisync a", self.feed.calls)
                self.f.paused = False


class CloudCalls(MockedJobs):
    def test_a_silent_socket_gives_up_before_guacd_stops_waiting(self) -> None:
        self.assertLess(cloud_api.HTTP_TIMEOUT, probing.CLOUD_TIMEOUT)

    async def test_calls_given_up_on_never_run(self) -> None:
        gate, ran = threading.Event(), []
        self.addCleanup(gate.set)
        with patch("guac.daemon.probing.CLOUD_TIMEOUT", 0.2):
            hung = [asyncio.ensure_future(self.d._cloud(gate.wait, 10)) for _ in "ab"]
            await asyncio.sleep(0.05)  # both slots taken
            with self.assertRaises(asyncio.TimeoutError):
                await self.d._cloud(ran.append, "waited its turn")
            queued = asyncio.ensure_future(self.d._cloud(ran.append, "shutting down"))
            await asyncio.sleep(0.05)
            self.d._stop.set()
            gate.set()
            await asyncio.gather(*hung, queued, return_exceptions=True)
        await asyncio.sleep(0.1)
        self.assertEqual(ran, [])

    def test_guacd_exits_without_waiting_for_a_hung_cloud_call(self) -> None:
        script = (
            "import asyncio, sys, time\n"
            f"sys.path.insert(0, {str(REPO / 'lib')!r})\n"
            "from guac.daemon import Daemon, probing\n"
            "probing.CLOUD_TIMEOUT = 0.2\n"
            "async def main():\n"
            "    d = Daemon()\n"
            "    try:\n"
            "        await d._cloud(time.sleep, 60)\n"
            "    except asyncio.TimeoutError:\n"
            "        print('gave up')\n"
            "asyncio.run(main())\n"
        )
        started = time.monotonic()
        try:
            out = subprocess.run(
                [sys.executable, "-c", script],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except subprocess.TimeoutExpired:
            self.fail("guacd waited for the hung call before exiting")
        self.assertEqual(out.stdout.strip(), "gave up", out.stderr)
        self.assertLess(time.monotonic() - started, 10)


class GuacsOwnDrive(MockedJobs):
    @unittest.skipUnless(
        shutil.which("rclone") and shutil.which("unshare"), "needs rclone and unshare"
    )
    async def test_a_drive_guac_adds_can_skip_checks(self) -> None:
        """The remote as guac asks rclone to save it (config/create), saved by rclone
        itself with no network (unshare -rn)."""
        created: dict[str, Any] = {}

        async def rc(method: str, params: dict, **kw: object) -> dict:
            if method == "config/create":
                created.update(params)
            return {}

        self.d.rc = AsyncMock(side_effect=rc)
        self.d.engine_state = "running"
        token = '{"access_token":"a","token_type":"Bearer","refresh_token":"r"}'
        self.d._authorize = AsyncMock(return_value=token)
        self.d.load_remotes = AsyncMock()
        self.d.reconcile_drive = AsyncMock()
        await self.d.cmd_add_oauth(
            {
                "provider": "drive",
                "name": "Gd",
                "client_id": "123-abc.apps.googleusercontent.com",
                "client_secret": "GOCSPX-abcdefghijklmnop",
                "stream": False,
            }
        )
        await asyncio.gather(*self.d._tasks)
        conf = self.root / "guac-made.conf"
        args = [f"{k}={v}" for k, v in created["parameters"].items()]

        def save() -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["unshare", "-rn", "rclone", "config", "create", "Gd", "drive", *args]
                + ["--non-interactive", "--obscure"],
                env={**os.environ, "RCLONE_CONFIG": str(conf)},
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )

        saved = await asyncio.to_thread(save)
        if saved.returncode != 0 and "unshare" in saved.stderr:
            self.skipTest("unshare is not allowed here")
        self.assertEqual(saved.returncode, 0, saved.stderr)
        self.assertIn("scope = drive\n", conf.read_text())
        self.assertTrue(cloud_changes.Account(str(conf), "Gd").supported())


class Secrets(Probing):
    async def test_no_token_in_the_log(self) -> None:
        conf = self.root / "secret.conf"
        token = {
            "access_token": "ACCESS-sekrit",
            "refresh_token": "REFRESH-sekrit",
            "expiry": "2001-01-01T00:00:00Z",
        }
        conf.write_text(
            "[Cloud]\ntype = drive\nclient_id = id\nclient_secret = SECRET-sekrit\n"
            f"token = {json.dumps(token)}\n"
        )
        del self.d._cloud_account
        self.d.rclone_config_path = str(conf)
        self.d.remotes["Cloud"]["type"] = "drive"

        def cloud(req: Any, timeout: float = 0) -> io.BytesIO:
            if "token" in req.full_url:
                return io.BytesIO(
                    b'{"access_token": "FRESH-sekrit", "expires_in": 3600}'
                )
            if "startPageToken" in req.full_url:
                return io.BytesIO(b'{"startPageToken": "7"}')
            body = io.BytesIO(b'{"error": "FRESH-sekrit REFRESH-sekrit"}')
            raise urllib.error.HTTPError(req.full_url, 401, "no", Message(), body)

        with (
            patch.object(cloud_api._OPENER, "open", cloud),
            self.assertLogs("guac", "DEBUG") as logs,
        ):
            await self.ready(self.f)
            self.assertTrue(await self.check())
        text = "\n".join(logs.output)
        self.assertIn("HTTP 401", text)
        self.assertNotIn("sekrit", text)


if __name__ == "__main__":
    unittest.main()
