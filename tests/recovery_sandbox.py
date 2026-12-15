"""What the daemon tests share: a daemon in throwaway directories with a local "cloud",
mocked or real sync jobs, and the failures they report.
"""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from guac import config, filters, paths, providers
from guac.daemon import (
    Daemon,
)
from guac.inotify import WATCH_MASK, Event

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


class FakeInotify:
    """inotify's stand-in: watches that see nothing but the events a test adds."""

    def __init__(self) -> None:
        self.refuse: dict[str, int] = {}  # path: errno
        self.wds: dict[str, int] = {}
        self.events: list[Event] = []
        # path: directories made in it after it was listed, before its watch came
        self.made_meanwhile: dict[str, list[Path]] = {}
        self.masks: dict[str, int] = {}

    def add_watch(self, path: str, mask: int = WATCH_MASK) -> int:
        self.masks[path] = mask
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
