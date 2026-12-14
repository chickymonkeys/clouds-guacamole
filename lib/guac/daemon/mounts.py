"""Streaming drives: mounting, unmounting, waiting on uploads."""

import asyncio
import logging
import shutil
import subprocess
import time
from typing import TYPE_CHECKING, Any

from .. import util
from ..rc import RcError
from .common import MOUNT_TIMEOUT, Drive, UserError
from .core import DaemonCore
from .fsops import (
    _kernel_path,
    _prepare_mount_point,
    _probe,
    _remove_empty_dir,
    _top_dirs,
)

if TYPE_CHECKING:
    from . import Daemon

log = logging.getLogger("guac")


class MountsMixin(DaemonCore):
    # ------------------------------------------------------------------ mounts

    def _wants_mount(self, name: str) -> bool:
        """A drive's own switch is kept while working offline, so exactly the drives that were
        streaming come back."""
        return (
            bool(self.remote_cfg(name).get("stream"))
            and name in self.remotes
            and not self.cfg["work_offline"]
        )

    async def reconcile_drive(
        self: "Daemon", name: str, force: bool = False, wait: bool = False
    ) -> None:
        d = self.drives.get(name)
        if d is None or self.engine_state != "running":
            return
        if d.lock.locked() and not wait:
            return
        async with d.lock:
            if self._wants_mount(name):
                target = str(self.desired_mount_point(name))
                if d.mount_state == "mounted" and d.mount_point != target:
                    try:
                        await self._unmount(d, force=False)
                    except UserError as e:
                        # Moving it has to wait for uploads to finish or files to be closed
                        d.error = f"Not moved to {target} yet: {e}"
                        self.mark()
                        return
                if d.mount_state == "mounted":
                    return
                if d.mount_state == "foreign" and not force:
                    return
                if not force and d.retry_at > time.time():
                    return
                await self._mount(d)
            else:
                if d.mount_state == "mounted":
                    if not force and d.retry_at > time.time():
                        return
                    try:
                        await self._unmount(d, force=False)
                    except UserError as e:
                        # Pending uploads or a busy mount: stay mounted and try again shortly
                        d.error, d.error_kind = str(e), e.code
                        d.retry_at = time.time() + 30
                        self.mark()
                elif d.mount_state in ("error", "waiting", "foreign"):
                    d.mount_state, d.error, d.error_kind = "off", "", ""
                    self.mark()

    async def _mount(self: "Daemon", d: Drive) -> None:
        mp = str(self.desired_mount_point(d.name))
        d.mount_state, d.error, d.error_kind = "mounting", "", ""
        self.mark()
        # No offline gate here: some VPN and policy-routing setups have no default route in the
        # main table, and a wrong guess would stop drives from ever mounting. rclone fails fast.
        try:
            kpath = await self.fs(_kernel_path, mp, timeout=5)
            existing = util.read_mountinfo().get(kpath)
            if existing is not None:
                try:
                    alive = await self.fs(_probe, mp, timeout=3)
                except asyncio.TimeoutError:
                    alive = False
                if alive:
                    d.mount_state, d.error_kind = "foreign", "foreign"
                    d.error = f"Already mounted by another program ({existing['source'] or existing['fstype']})"
                    self.mark()
                    return
                log.info("clearing stale mount at %s", mp)
                await self._lazy_unmount(kpath)
            await self.fs(_prepare_mount_point, mp, timeout=10)
            fs_name = f"{d.name}:"
            info = await self.rc(
                "operations/fsinfo", {"fs": fs_name}, timeout=MOUNT_TIMEOUT
            )
            polling = bool((info.get("Features") or {}).get("ChangeNotify"))
            label = self.remote_cfg(d.name).get("label") or d.name
            cfg = self.cfg
            vfs_opt = {
                "CacheMode": "full",
                "CacheMaxSize": f"{cfg['cache_max_size_gb']}G",
                "CacheMaxAge": cfg["cache_max_age"],
                "CacheMinFreeSpace": f"{cfg['cache_min_free_gb']}G",
                # Backends that push change notifications keep listings fresh on their own, so
                # listings can stay cached for days: browsing never waits on the network.
                "DirCacheTime": "168h" if polling else "10m",
                "PollInterval": "30s",
                "FastFingerprint": True,
                "ReadAhead": "16M",
                "WriteBack": "5s",
            }
            mount_opt = {"AttrTimeout": "5s", "VolumeName": label, "AsyncRead": True}
            await self.rc(
                "mount/mount",
                {
                    "fs": fs_name,
                    "mountPoint": mp,
                    "vfsOpt": vfs_opt,
                    "mountOpt": mount_opt,
                },
                timeout=MOUNT_TIMEOUT,
            )
        except UserError as e:
            self._mount_failed(d, str(e), "other", retry=False)
            return
        except asyncio.TimeoutError:
            self._mount_failed(d, "The mount folder did not respond", "other")
            return
        except RcError as e:
            msg = util.clean_error(str(e))
            self._mount_failed(d, msg, util.classify_error(msg))
            return
        except OSError as e:
            self._mount_failed(
                d,
                f"Can't use the mount folder {mp}: {e.strerror or e}",
                "other",
                retry=False,
            )
            return
        except Exception as e:
            log.exception("mounting %s failed", d.name)
            self._mount_failed(d, f"Unexpected error: {e}", "other")
            return
        d.mount_state, d.mount_point, d.kernel_path, d.mounted_fs = (
            "mounted",
            mp,
            kpath,
            f"{d.name}:",
        )
        d.backoff, d.retry_at, d.error, d.error_kind = 0, 0, "", ""
        log.info("mounted %s at %s", d.name, mp)
        self.mark()
        self._recent_changed(f"drive:{d.name}", 3)
        self._spawn(self._warm(d))

    def _mount_failed(self, d: Drive, msg: str, kind: str, retry: bool = True) -> None:
        log.warning("mount %s failed (%s): %s", d.name, kind, msg)
        if kind == "auth":
            msg = (
                "Sign-in expired or was revoked. Reconnect this account. (" + msg + ")"
            )
            retry = False
        elif kind == "rate":
            note = self._shared_client_note(d.name)
            if note:
                msg = note + " Retrying meanwhile."
            else:
                msg = "Rate-limited by the provider; retrying. (" + msg + ")"
        d.error, d.error_kind = msg, kind
        d.mount_state = "waiting" if kind in ("network", "rate") else "error"
        if retry:
            d.backoff = min(max(d.backoff * 2, 15.0), 300.0)
            d.retry_at = time.time() + d.backoff
        else:
            d.retry_at = float("inf")
        self.mark()

    async def _unmount(self, d: Drive, force: bool) -> None:
        if not force:
            try:
                st = await self.rc("vfs/stats", {"fs": d.mounted_fs}, timeout=5)
                dc = st.get("diskCache") or {}
                pending = int(dc.get("uploadsInProgress", 0)) + int(
                    dc.get("uploadsQueued", 0)
                )
            except RcError:
                pending = 0
            if pending:
                raise UserError(
                    f"{pending} file(s) are still uploading from {d.name}. Wait, or unmount anyway.",
                    code="uploads_pending",
                )
        d.mount_state = "unmounting"
        self.mark()
        try:
            await self.rc("mount/unmount", {"mountPoint": d.mount_point}, timeout=30)
        except RcError as e:
            msg = util.clean_error(str(e))
            if not force:
                d.mount_state = "mounted"
                self.mark()
                if "busy" in msg.lower():
                    raise UserError(
                        f"{d.name} is in use (an open file or terminal). Close it, or unmount anyway.",
                        code="busy",
                    )
                raise UserError(f"Could not unmount {d.name}: {msg}")
            await self._lazy_unmount(d.mount_point)
            try:
                await self.rc(
                    "mount/unmount", {"mountPoint": d.mount_point}, timeout=10
                )
            except RcError:
                pass
        d.mount_state, d.error, d.error_kind = "off", "", ""
        d.uploads = d.cache_bytes = d.cache_files = 0
        log.info("unmounted %s", d.name)
        self.mark()
        # The mount folder is created on mount; leave no empty folder behind (rmdir never
        # removes anything else, and fails harmlessly on a mount that is still detaching)
        try:
            await self.fs(_remove_empty_dir, d.mount_point, timeout=5)
        except asyncio.TimeoutError:
            pass

    async def _lazy_unmount(self, mp: str) -> None:
        fusermount = shutil.which("fusermount3") or shutil.which("fusermount")
        if not fusermount:
            return
        try:
            proc = await asyncio.create_subprocess_exec(
                fusermount,
                "-u",
                "-z",
                mp,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.wait(), 10)
        except (OSError, asyncio.TimeoutError):
            pass

    async def _warm(self, d: Drive) -> None:
        """Prefetch the first two folder levels so the file manager opens instantly."""
        try:
            st = await self.rc("vfs/stats", {"fs": d.mounted_fs}, timeout=10)
            dc = st.get("diskCache") or {}
            d.meta_path, d.data_path = (
                str(dc.get("pathMeta", "")),
                str(dc.get("path", "")),
            )
            await self.rc("vfs/refresh", {"fs": d.mounted_fs}, timeout=120)
            names = await self.fs(_top_dirs, d.mount_point, 60, timeout=20)
            if names and d.mount_state == "mounted":
                params: dict[str, Any] = {"fs": d.mounted_fs}
                for i, n in enumerate(names):
                    params[f"dir{i}"] = n
                await self.rc("vfs/refresh", params, timeout=300)
        except (RcError, OSError, asyncio.TimeoutError) as e:
            log.debug("warm-up of %s stopped: %s", d.name, e)
