"""Runs rclone: the engine for mounts and a process per sync."""

import asyncio
import logging
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import config, paths, providers, util
from ..rc import RcClient, RcError, RcUnavailable
from .common import Drive, Folder, SyncWorker
from .core import DaemonCore

if TYPE_CHECKING:
    from . import Daemon

log = logging.getLogger("guac")


class EngineMixin(DaemonCore):
    # ------------------------------------------------------------------ rclone engine

    async def _start_worker(self, f: Folder) -> SyncWorker:
        sock = paths.sync_socket(f.id)
        try:
            sock.unlink()
        except FileNotFoundError:
            pass
        rcc = RcClient(str(sock))
        w = SyncWorker(await self._launch_rcd(sock, rcc, []), rcc)
        self.workers[f.id] = w
        return w

    async def _stop_worker(self, fid: str) -> None:
        w = self.workers.pop(fid, None)
        if w is None:
            return
        if w.proc.returncode is None:
            # SIGTERM runs rclone's normal exit path at once; core/quit waits 1.5s first
            w.proc.terminate()
            try:
                await asyncio.wait_for(w.proc.wait(), 5)
            except asyncio.TimeoutError:
                w.proc.kill()
                await w.proc.wait()
        try:
            paths.sync_socket(fid).unlink()
        except OSError:
            pass

    async def _cancel_sync(self, f: Folder, wait: float = 45.0) -> None:
        """Stop a running sync through bisync's graceful shutdown: a signal to the sync's own
        rclone. That keeps the listings, so the next sync is an ordinary one. rc job/stop must
        not be used for this: it loses them, and the resync that follows brings deleted files
        back and can copy a partial upload over the whole file. Bisync gives up on transfers
        that won't end after 30 seconds, hence the wait."""
        if f.stopping:
            while f.stopping:
                await asyncio.sleep(0.1)
            return
        f.stopping = True
        w = self.workers.get(f.id)
        try:
            if f.job_id and w is not None and w.proc.returncode is None:
                w.proc.send_signal(signal.SIGINT)
                await asyncio.wait_for(w.proc.wait(), wait)
        except (asyncio.TimeoutError, ProcessLookupError):
            log.warning("sync %s did not wind down; ending its rclone", f.id)
        f.job_id, f.progress, f.moving = 0, {}, []
        await self._stop_worker(f.id)
        f.stopping = False

    async def _supervise_engine(self: "Daemon") -> None:
        delay = 1.0
        while not self._stop.is_set():
            self.rclone_bin = self.rclone_bin or shutil.which("rclone")
            if not self.rclone_bin:
                self.engine_state, self.engine_error = (
                    "missing",
                    "rclone is not installed (sudo pacman -S rclone)",
                )
                self.mark()
                await self._sleep(15)
                continue
            try:
                engine = await self._start_engine()
            except Exception as e:  # noqa: BLE001 - surface any startup failure
                self.engine_state, self.engine_error = "error", util.clean_error(str(e))
                log.error("rclone failed to start: %s", e)
                self.mark()
                await self._sleep(delay)
                delay = min(delay * 2, 60)
                continue
            delay = 1.0
            self.engine_state, self.engine_error = "running", ""
            self.mark()
            try:
                await self._after_engine_start()
            except Exception:
                log.exception("post-start setup failed")
            code = await engine.wait()
            if self._stop.is_set():
                return
            log.warning("rclone exited unexpectedly (%s); restarting", code)
            self.engine_state = "restarting"
            self._on_engine_lost()
            self.mark()
            await self._sleep(1)

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), seconds)
        except asyncio.TimeoutError:
            pass

    async def _start_engine(self) -> asyncio.subprocess.Process:
        sock = paths.rclone_socket()
        paths.ensure_private_dir(sock.parent)
        if sock.exists():
            # A previous daemon's rclone survived it: stop that one so we own a clean engine
            if await asyncio.get_running_loop().run_in_executor(
                self.rc_pool, self.rcc.ping, 1.0
            ):
                try:
                    await self.rc("core/quit", {}, timeout=3)
                except RcError:
                    pass
                for _ in range(50):
                    if not sock.exists():
                        break
                    await asyncio.sleep(0.1)
            try:
                sock.unlink()
            except OSError:
                pass
        self.engine = engine = await self._launch_rcd(
            sock,
            self.rcc,
            [
                "--rc-job-expire-duration=10m",
                "--rc-job-expire-interval=1m",
                # Only the engine rotates the shared log; sync processes just append to it
                "--log-file-max-size=5M",
                "--log-file-max-backups=1",
            ],
        )
        try:
            ver = await self.rc("core/version", timeout=5)
            self.rclone_version = str(ver.get("version", ""))
            cp = await self.rc("config/paths", timeout=5)
            self.rclone_config_path = str(cp.get("config", ""))
        except RcError:
            pass
        log.info("rclone %s ready", self.rclone_version)
        return engine

    async def _launch_rcd(
        self, sock: Path, rcc: RcClient, extra: list[str]
    ) -> asyncio.subprocess.Process:
        """Start an `rclone rcd` on sock and wait until it answers."""
        if not self.rclone_bin:
            raise RcUnavailable("rclone is not installed")
        log_path = paths.rclone_log()
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        args = [
            self.rclone_bin,
            "rcd",
            f"--rc-addr=unix://{sock}",
            "--rc-no-auth",
            f"--log-file={log_path}",
            "--log-level=INFO",
            "--ask-password=false",
            "--stats=0",
            "--fast-list",
            "--transfers=4",
            "--checkers=8",
            # Fail fast when the network drops instead of hanging for rclone's default 5 minutes
            "--timeout=60s",
            "--contimeout=15s",
            "--low-level-retries=5",
            "--use-mmap",
            *extra,
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=fd,
                preexec_fn=util.die_with_parent(),
            )
        finally:
            os.close(fd)
        deadline = time.monotonic() + 20
        loop = asyncio.get_running_loop()
        while True:
            if proc.returncode is not None:
                tail = " ".join(util.tail_lines(log_path, 3))
                raise RuntimeError(f"rclone exited during startup: {tail}")
            if sock.exists() and await loop.run_in_executor(
                self.rc_pool, rcc.ping, 1.0
            ):
                return proc
            if time.monotonic() > deadline:
                proc.kill()
                raise RuntimeError("rclone did not start in time")
            await asyncio.sleep(0.05)

    async def _after_engine_start(self: "Daemon") -> None:
        await self.load_remotes()
        for name in list(self.drives):
            self._spawn(self.reconcile_drive(name, force=True))

    def _on_engine_lost(self) -> None:
        # Syncs run in their own rclone processes and carry on
        for d in self.drives.values():
            if d.mount_state in ("mounted", "mounting", "unmounting"):
                d.mount_state = "off"
                d.retry_at = 0

    def _rclone_conf_signature(self) -> Any:
        try:
            st = os.stat(self.rclone_config_path)
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    async def load_remotes(self: "Daemon") -> None:
        try:
            dump = await self.rc("config/dump", timeout=15)
        except RcError as e:
            log.warning("could not read rclone config: %s", e)
            return
        self._rclone_conf_sig = self._rclone_conf_signature()
        remotes = {}
        for name, conf in dump.items():
            if not isinstance(conf, dict):
                continue
            # Only derived, non-secret facts are kept; tokens and passwords stay inside rclone
            remotes[name] = {
                "type": str(conf.get("type", "")),
                "provider": providers.detect(conf),
                "warnings": providers.remote_warnings(conf),
                "custom_client": bool(str(conf.get("client_id", "")).strip()),
            }
        self.remotes = remotes
        changed = False
        for name in remotes:
            if name not in self.cfg["remotes"]:
                # Remotes found in rclone.conf show up as drives, not streamed until asked
                self.cfg["remotes"][name] = config.normalize_remote({})
                changed = True
            if name not in self.drives:
                self.drives[name] = Drive(name)
        for name in list(self.drives):
            if name not in remotes and self.drives[name].mount_state in (
                "off",
                "error",
                "waiting",
            ):
                del self.drives[name]
        if changed:
            self.save_cfg()
        self._rebuild_folders()
        self.mark()
