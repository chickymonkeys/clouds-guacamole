#!/usr/bin/env python3
"""Bisync recovery regressions: injected failures and real local rclone jobs, no FUSE.

python3 tests/test_recovery.py
"""

import asyncio
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

from guac import config, filters, paths, providers
from guac.daemon import (
    CHANGED_MAX_BACKOFF,
    CHANGED_RETRY,
    DEBOUNCE,
    MAX_DIRTY_WAIT,
    Daemon,
    Drive,
    Folder,
    SyncWorker,
    UserError,
)
from guac.rc import RcError

REPO = Path(__file__).resolve().parents[1]
OMARCHY_SHELL = Path("/usr/share/omarchy/shell")

BROKEN = (
    "ERROR : Bisync critical error: cannot find prior Path1 or Path2 listings\n"
    "ERROR : Bisync aborted. Must run --resync to recover."
)
CONFLICT = "NOTICE: - Path1 Renaming Path1 copy - Cloud:docs/one.conflict1.md\n"
# A file saved again while it uploaded, as bisync reports it through rc: its retries can't clear
# the error there, so the critical line only names their failure
CHANGED_MID_COPY = (
    "ERROR : notes/today.md: corrupted on transfer: md5 hashes differ src(Local file system) "
    '"9993670565fd3d3c4d3c4ef0d9b48ea7" vs dst(Cloud) "1c84e96214cce65e42619473174b8364"\n'
    "INFO  : notes/today.md: Removing failed copy\n"
    "NOTICE: copy2to1: Received error: corrupted on transfer: md5 hashes differ - retrying as "
    "--resilient is set. Retry 1/3\n"
    "INFO  : notes/today.md: Copied (new)\n"
    "ERROR : Cloud: not deleting files as there were IO errors\n"
    "ERROR : Bisync critical error: not deleting files as there were IO errors\n"
    "ERROR : Bisync aborted. Must run --resync to recover."
)
UNREADABLE_TOO = CHANGED_MID_COPY.replace(
    "INFO  : notes/today.md: Copied (new)\n",
    "INFO  : notes/today.md: Copied (new)\nERROR : a.md: Failed to copy: permission denied\n",
)
UNREACHABLE = (
    'Bisync critical error: couldn\'t list files: Propfind "http://cloud/": '
    "dial tcp 127.0.0.1:1: connect: connection refused"
)


class RecoverySandbox(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="gr-")
        self.root = Path(self.tmp.name)
        self.env = patch.dict(
            os.environ,
            {
                "XDG_CONFIG_HOME": str(self.root / "c"),
                "XDG_STATE_HOME": str(self.root / "s"),
                "XDG_CACHE_HOME": str(self.root / "cache"),
                "XDG_RUNTIME_DIR": str(self.root / "r"),
                "RCLONE_CONFIG": str(self.root / "rclone.conf"),
            },
        )
        self.env.start()
        self.local = self.root / "local"
        self.cloud = self.root / "cloud"
        self.local.mkdir()
        self.cloud.mkdir()
        (self.root / "rclone.conf").write_text(
            f"[Cloud]\ntype = alias\nremote = {self.cloud}\n"
        )
        cfg = config.load()
        cfg["notifications"] = False
        cfg["remotes"] = {
            "Cloud": config.normalize_remote(
                {
                    "stream": False,
                    "folders": [{"id": "a", "path": "", "local": str(self.local)}],
                }
            )
        }
        config.save(cfg)
        config.ensure_filters()
        paths.ensure_private_dir(paths.state_dir())
        paths.ensure_private_dir(paths.runtime_dir())
        self.daemons: list[Daemon] = []
        self.d = self.new_daemon()
        self.f = self.d.folders["a"]
        self.f.initialized = True
        self.f.filters_md5 = filters.digest(self.d._global_filters)

    def new_daemon(self) -> Daemon:
        d = Daemon()
        self.daemons.append(d)
        d._watch_folder = Mock()
        d.notify = Mock()
        d._read_global_filters()
        d.remotes = {
            "Cloud": {
                "type": "alias",
                "provider": providers.detect({"type": "alias"}),
                "warnings": [],
                "custom_client": False,
            }
        }
        d._rebuild_folders()
        return d

    async def asyncTearDown(self) -> None:
        for d in self.daemons:
            for fid in list(d.workers):
                await d._stop_worker(fid)
            d.rc_pool.shutdown(wait=True)
            d.fs_pool.shutdown(wait=True)
        self.env.stop()
        self.tmp.cleanup()

    def state(self) -> dict:
        return self.d._folder_state(self.f, time.time())

    def failed_job(self, error: str, output: str = "") -> dict:
        return {"success": False, "error": error, "output": {"output": output}}


def _write_in_place(path: Path, data: bytes) -> None:
    """Save over a file's own bytes, as programs that don't write a new file and rename do."""
    with open(path, "r+b") as fh:
        fh.write(data)


class MockedJobs(RecoverySandbox):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.rc_mock = AsyncMock(return_value={"jobid": 1})
        self.d.rc = self.rc_mock
        self.d._start_worker = AsyncMock(return_value=SimpleNamespace(rcc=None))
        self.d._stop_worker = AsyncMock()

    async def start(self) -> dict:
        self.assertTrue(await self.d._start_sync(self.f))
        return self.rc_mock.call_args.args[1]

    async def finish(self, result: dict) -> None:
        await self.d._finish_sync(self.f, result)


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


class SchedulerJobs(MockedJobs):
    async def lose_network(self) -> None:
        await self.start()
        await self.finish(self.failed_job(UNREACHABLE))

    async def scheduler_pass(self) -> AsyncMock:
        """One round of the scheduler, recording what it starts instead of starting it."""
        started = AsyncMock(return_value=True)
        self.d._start_sync = started
        self.d.engine_state = "running"
        await self.d._start_due_folders()
        return started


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
        self.f.watching = True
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


class WidgetSource(unittest.TestCase):
    def test_theme_colors_never_use_the_bare_name(self) -> None:
        # QtQuick has its own Color singleton since Qt 6.12, which hides the shell's: under a
        # plain import every theme color is undefined, and the panel loses them silently
        bare = re.compile(r"(?<![\w.])Color\.[a-z]")
        files = [*(REPO / "ui").glob("*.qml"), REPO / "docs/screenshots/shots.qml"]
        for path in files:
            for number, line in enumerate(path.read_text().splitlines(), 1):
                self.assertIsNone(bare.search(line), f"{path.name}:{number}: {line}")


@unittest.skipUnless(
    shutil.which("qs") and OMARCHY_SHELL.is_dir(),
    "widget coverage needs Quickshell and the Omarchy shell",
)
class WidgetRecovery(unittest.TestCase):
    def test_existing_controls_and_visibility(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gw-") as directory:
            root = Path(directory)
            shell = root / "shell"
            shell.mkdir()
            shutil.copy(REPO / "tests" / "recovery_widget.qml", shell / "shell.qml")
            for name in ("Commons", "Ui"):
                (shell / name).symlink_to(OMARCHY_SHELL / name)
            (shell / "gui").symlink_to(REPO / "ui")
            runtime = root / "run"
            runtime.mkdir(mode=0o700)
            env = dict(os.environ)
            original_runtime = env.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
            # Quickshell requires a visible Wayland socket even with Qt's offscreen platform.
            env["WAYLAND_DISPLAY"] = str(
                Path(original_runtime) / env.get("WAYLAND_DISPLAY", "wayland-1")
            )
            env.update(
                {
                    "XDG_RUNTIME_DIR": str(runtime),
                    "XDG_CONFIG_HOME": str(root / "cfg"),
                    "XDG_STATE_HOME": str(root / "state"),
                    "XDG_CACHE_HOME": str(root / "cache"),
                    "QT_QPA_PLATFORM": "offscreen",
                }
            )
            result = subprocess.run(
                ["qs", "-p", str(shell / "shell.qml")],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, output)
            self.assertIn("RECOVERY_WIDGET_PASS", output, output)
            self.assertNotIn("RECOVERY_WIDGET_FAIL", output, output)


if __name__ == "__main__":
    unittest.main(verbosity=2)
