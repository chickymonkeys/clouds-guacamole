"""The daemon's state, and the plumbing every part uses: rclone calls, threads, notices,
starting and stopping."""

import asyncio
import concurrent.futures
import logging
import os
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import __version__, cloud_changes, config, filters, paths, providers, util
from ..inotify import Inotify
from ..rc import RcClient, RcError
from .common import CLIENT_LINE_LIMIT, Client, Drive, Folder, SyncWorker, _batch_result

if TYPE_CHECKING:
    from . import Daemon

log = logging.getLogger("guac")


class DaemonCore:
    def __init__(self) -> None:
        self.cfg = config.load()
        self.st = config.load_state()
        self.rclone_bin = shutil.which("rclone")
        self.rcc = RcClient(str(paths.rclone_socket()))
        self.rc_pool = concurrent.futures.ThreadPoolExecutor(
            16, thread_name_prefix="rc"
        )
        # Filesystem probes get their own pool: a hung FUSE stat must never starve rc calls
        self.fs_pool = concurrent.futures.ThreadPoolExecutor(4, thread_name_prefix="fs")
        # Change checks with the clouds (probing.py), two at a time
        self._cloud_slots = threading.BoundedSemaphore(2)
        self._cloud_accounts: dict[str, cloud_changes.Account] = {}
        self._cloud_unreadable: set[str] = set()  # told once in the log
        self.engine: asyncio.subprocess.Process | None = None
        self.workers: dict[str, SyncWorker] = {}  # folder id -> rclone running its sync
        self.engine_state = "starting"
        self.engine_error = ""
        self.rclone_version = ""
        self.rclone_config_path = ""
        self._rclone_conf_sig: Any = None
        self.remotes: dict[str, dict[str, Any]] = {}
        self.drives: dict[str, Drive] = {}
        self.folders: dict[str, Folder] = {}
        self.clients: set[Client] = set()
        self.online = util.has_default_route()
        self.transfers: dict[str, Any] = {"count": 0, "speed": 0, "names": []}
        self.recent: list[dict[str, Any]] = []
        self._recent_at = 0.0  # the last scan of every source
        self._recent_due = 0.0  # when the sources that changed are scanned, if any did
        # Each source's newest files ("drive:<name>", "folder:<id>") and when it was scanned,
        # and the sources whose files changed since: only those are scanned again
        self._recent_groups: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._recent_stale: set[str] = set()
        self.auth: dict[str, Any] = {
            "busy": False,
            "waiting": False,
            "url": "",
            "error": "",
            "success": "",
            "remote": "",
        }
        self._auth_proc: asyncio.subprocess.Process | None = None
        self._auth_task: asyncio.Task | None = None
        self.inotify: Inotify | None = None
        self._wd: dict[int, tuple[str, str]] = {}
        self._folder_wds: dict[str, set[int]] = {}
        self._last_state_line = ""
        self._boot_offset = self._boottime_offset()
        self._notified: dict[str, float] = {}
        self._backups_pruned = 0.0
        self._backups_stale = True  # backup_files is counted again (periodic._maintain)
        self.backup_files = 0  # local files syncs replaced or deleted, kept in backups/
        self._filters_sig: Any = None
        self._global_filters = ""  # filters.txt as last read
        self._global_md5 = ""
        # filters.txt's digest saved by versions that tracked one for every folder
        self._legacy_filters_md5 = ""
        self._matchers: dict[str, tuple[str, filters.Matcher]] = {}
        self._rc_batch = True  # until an rclone without job/batch says otherwise
        self._tasks: list[asyncio.Task] = []
        # Bound to the event loop on first use
        self._dirty = asyncio.Event()
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self._tick_now = asyncio.Event()
        self._looked_at = -float("inf")  # time.monotonic() the panel last opened

    # ------------------------------------------------------------------ plumbing

    @staticmethod
    def _boottime_offset() -> float:
        # CLOCK_MONOTONIC stops during suspend, CLOCK_BOOTTIME doesn't: their gap grows on resume
        return time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic()

    def mark(self) -> None:
        self._dirty.set()
        # Whatever changed may have made a folder due: the scheduler sleeps until told so
        self._wake.set()

    def wake(self) -> None:
        self._wake.set()

    async def rc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 30.0,
        client: RcClient | None = None,
    ) -> dict[str, Any]:
        """Call the engine, or with client, the rclone process running a sync."""
        loop = asyncio.get_running_loop()
        fut = loop.run_in_executor(
            self.rc_pool, (client or self.rcc).call, method, params or {}, timeout
        )
        try:
            return await asyncio.wait_for(fut, timeout + 5)
        except asyncio.TimeoutError:
            raise RcError(f"rclone {method} timed out")

    async def rc_batch(
        self, calls: list[tuple[str, dict[str, Any]]], timeout: float = 5.0
    ) -> list[dict[str, Any] | RcError]:
        """Quick engine calls in one request, so rclone wakes once instead of once per call.
        Each result is the call's reply or its error; rclone without job/batch gets one each."""
        if self._rc_batch:
            try:
                res = await self.rc(
                    "job/batch",
                    {
                        "concurrency": 1,
                        "inputs": [{"_path": method, **p} for method, p in calls],
                    },
                    timeout=timeout,
                )
            except RcError as e:
                if e.status != 404:
                    raise
                self._rc_batch = False
            else:
                results = res.get("results")
                if isinstance(results, list) and len(results) == len(calls):
                    return [_batch_result(r) for r in results]
        out: list[dict[str, Any] | RcError] = []
        for method, p in calls:
            try:
                out.append(await self.rc(method, p, timeout=timeout))
            except RcError as e:
                out.append(e)
        return out

    async def fs(self, fn: Callable, *args: Any, timeout: float = 5.0) -> Any:
        loop = asyncio.get_running_loop()
        return await asyncio.wait_for(
            loop.run_in_executor(self.fs_pool, fn, *args), timeout
        )

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.append(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task) -> None:
        try:
            self._tasks.remove(task)
        except ValueError:
            pass
        if not task.cancelled() and task.exception() is not None:
            log.error("background task failed", exc_info=task.exception())

    def notify(
        self, key: str, summary: str, body: str = "", urgency: str = "normal"
    ) -> None:
        # notify-send's arguments are readable by other local users (/proc/<pid>/cmdline),
        # so callers pass fixed text only. Labels, paths and errors stay in the panel.
        if not self.cfg.get("notifications", True) or not shutil.which("notify-send"):
            return
        now = time.time()
        if now - self._notified.get(key, 0) < 600:
            return
        self._notified[key] = now

        async def send() -> None:
            try:
                proc = await asyncio.create_subprocess_exec(
                    "notify-send",
                    "-a",
                    "Clouds Guacamole",
                    "-u",
                    urgency,
                    "-i",
                    "folder-cloud",
                    summary,
                    body,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                await asyncio.wait_for(proc.wait(), 10)
            except (OSError, asyncio.TimeoutError):
                pass

        self._spawn(send())

    def save_cfg(self) -> None:
        config.save(self.cfg)

    def mount_root(self) -> Path:
        return paths.expand(self.cfg["mount_root"])

    def local_root(self) -> Path:
        return paths.expand(self.cfg["local_root"])

    def cloud_root(self) -> Path:
        """What "open the cloud folder" opens: the shared parent of the stream and sync roots
        (~/Cloud for ~/Cloud/Stream and ~/Cloud/Sync), else the stream root."""
        mount_root, local_root = self.mount_root(), self.local_root()
        parent = mount_root.parent
        if parent == local_root.parent and parent not in (Path.home(), Path("/")):
            return parent
        return mount_root

    def desired_mount_point(self, name: str) -> Path:
        r = self.cfg["remotes"].get(name) or {}
        if r.get("mount_path"):
            return paths.expand(r["mount_path"])
        return self.mount_root() / name

    def _shared_client_note(self, name: str) -> str:
        """For a rate limit: the advice when the drive signs in with rclone's shared OAuth client."""
        r = self.remotes.get(name) or {}
        rtype = r.get("type")
        if rtype not in providers.CLIENT_GUIDES or r.get("custom_client"):
            return ""
        if rtype == "drive":
            return (
                "Google is rejecting rclone's shared client ID (its quota, shared by every rclone user, "
                "is used up). Set up your own client ID to fix this for good."
            )
        return (
            f"rclone's built-in {r['provider']['name']} app is shared by every rclone user and is "
            "being rate-limited. Set up your own to fix this for good."
        )

    def remote_cfg(self, name: str) -> dict[str, Any]:
        if name not in self.cfg["remotes"]:
            self.cfg["remotes"][name] = config.normalize_remote({})
        return self.cfg["remotes"][name]

    # ------------------------------------------------------------------ lifecycle

    async def run(self: "Daemon") -> int:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self._stop.set)
        loop.add_signal_handler(signal.SIGHUP, lambda: self._spawn(self.reload()))

        paths.ensure_private_dir(paths.state_dir())
        paths.ensure_private_dir(paths.backup_root())
        config.ensure_filters()
        self._spawn(self._ensure_local_root())
        self._filters_sig = self._filters_signature()
        self._read_global_filters()
        self._legacy_filters_md5 = str(self.st.get("filters_md5") or "")
        self.st["filters_md5"] = self._global_md5
        self._init_inotify()
        self._rebuild_folders()

        server = await self._start_server()
        log.info("guacd %s listening on %s", __version__, paths.daemon_socket())
        for coro in (
            self._supervise_engine(),
            self._ticker(),
            self._scheduler(),
            self._broadcaster(),
            self._slow_loop(),
        ):
            self._spawn(coro)

        await self._stop.wait()
        log.info("shutting down")
        server.close()
        await self._shutdown()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        try:
            paths.daemon_socket().unlink()
        except OSError:
            pass
        return 0

    async def _ensure_local_root(self) -> None:
        """The sync root exists from the start, so the cloud folder shows both halves."""
        try:
            await self.fs(os.makedirs, str(self.local_root()), 0o755, True, timeout=5)
        except (OSError, asyncio.TimeoutError) as e:
            log.warning("could not create %s: %s", self.local_root(), e)

    async def reload(self: "Daemon") -> None:
        was_offline = self.cfg["work_offline"]
        self.cfg = config.load()
        await self.load_remotes()
        self._rebuild_folders()
        if was_offline and not self.cfg["work_offline"]:
            self._back_online()
        for name in list(self.drives):
            self._spawn(self.reconcile_drive(name))
        self.mark()

    async def _start_server(self: "Daemon") -> asyncio.AbstractServer:
        paths.ensure_runtime_dir()
        sock_path = paths.daemon_socket()
        try:
            sock_path.unlink()
        except FileNotFoundError:
            pass
        # Private through its 0700 folder, then by its own mode. Never via os.umask: that is
        # process-wide, and folders created meanwhile by other threads (the sync root) would
        # lose their execute bit and refuse every file
        server = await asyncio.start_unix_server(
            self._handle_client, path=str(sock_path), limit=CLIENT_LINE_LIMIT
        )
        os.chmod(sock_path, 0o600)
        return server

    async def _shutdown(self: "Daemon") -> None:
        await asyncio.gather(
            *(self._cancel_sync(f) for f in list(self.folders.values()) if f.job_id)
        )
        await asyncio.gather(*(self._stop_worker(fid) for fid in list(self.workers)))
        if self.engine_state == "running":
            for d in list(self.drives.values()):
                if d.mount_state == "mounted":
                    try:
                        await self.rc(
                            "mount/unmount", {"mountPoint": d.mount_point}, timeout=15
                        )
                    except RcError:
                        await self._lazy_unmount(d.mount_point)
            try:
                await self.rc("core/quit", {}, timeout=5)
            except RcError:
                pass
        if self.engine and self.engine.returncode is None:
            try:
                await asyncio.wait_for(self.engine.wait(), 10)
            except asyncio.TimeoutError:
                self.engine.kill()
        self._persist_all_folders()
