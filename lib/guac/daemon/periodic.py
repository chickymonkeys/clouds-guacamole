"""What runs on a timer: engine checks, quotas, recent files, upkeep."""

import asyncio
import logging
import os
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import config, filters, paths, recent, util
from ..rc import RcError
from .common import (
    LOOKING,
    QUOTA_TTL,
    RECENT_FRESH,
    RECENT_LIMIT,
    RECENT_TTL,
    RECENT_WATCHED_TTL,
    TICK_ACTIVE,
    TICK_BACKGROUND,
    TICK_IDLE,
    Folder,
    _stats_speed,
)
from .core import DaemonCore
from .fsops import _count_files, _prune_backups

if TYPE_CHECKING:
    from . import Daemon

log = logging.getLogger("guac")


class PeriodicMixin(DaemonCore):
    # ------------------------------------------------------------------ periodic work

    async def _ticker(self: "Daemon") -> None:
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._tick_now.wait(), self._tick_interval())
            except asyncio.TimeoutError:
                pass
            self._tick_now.clear()
            if self._stop.is_set():
                return
            try:
                await self._tick()
            except Exception:
                log.exception("tick failed")

    def _tick_interval(self) -> float:
        """How long until the engine is asked again: often while anything moves, or while
        someone may be looking at the panel; seldom else, which is nearly all the time."""
        if (
            any(f.job_id for f in self.folders.values())
            or self.transfers.get("count", 0) > 0
            or any(d.uploads for d in self.drives.values())
        ):
            return TICK_ACTIVE
        if self.clients and time.monotonic() - self._looked_at < LOOKING:
            return TICK_IDLE
        return TICK_BACKGROUND

    async def _tick(self: "Daemon") -> None:
        now = time.time()
        offset = self._boottime_offset()
        if offset - self._boot_offset > 20:
            log.info("resumed from suspend")
            self._boot_offset = offset
            self._on_resume()
        online = util.has_default_route()
        if online != self.online:
            self.online = online
            log.info("network %s", "up" if online else "down")
            if online:
                self._on_resume()
            self.mark()
        if self.engine_state != "running":
            return
        if self._rclone_conf_signature() != self._rclone_conf_sig:
            await self.load_remotes()

        # Only drives already mounted before the listing can have "disappeared" from it: one that
        # finishes mounting while we look would otherwise be reset by a stale snapshot
        mounted_before = {
            name: d.mount_point
            for name, d in self.drives.items()
            if d.mount_state == "mounted"
        }
        # What the engine knows, asked in one request. With nothing mounted there is nothing
        # to lose and nothing streaming, so no need to ask rclone at all.
        calls: list[tuple[str, dict[str, Any]]] = []
        if mounted_before:
            calls.append(("mount/listmounts", {}))
        vfs_fs = {
            name: self.drives[name].mounted_fs
            for name in mounted_before
            if self.drives[name].mounted_fs
        }
        calls += [("vfs/stats", {"fs": fs}) for fs in vfs_fs.values()]
        if self._engine_streaming():
            calls.append(("core/stats", {}))
        try:
            replies = await self.rc_batch(calls) if calls else []
        except RcError:
            return
        mounts_reply = replies.pop(0) if mounted_before else {}
        if isinstance(mounts_reply, RcError):
            return
        vfs_replies = dict(zip(vfs_fs, replies))
        stats_reply = replies[len(vfs_fs)] if len(replies) > len(vfs_fs) else None
        ours: set[Any] = set()
        kernel: dict[str, dict[str, str]] = {}
        if mounted_before:
            ours = {m.get("MountPoint") for m in mounts_reply.get("mountPoints") or []}
            kernel = util.read_mountinfo()
        for d in list(self.drives.values()):
            if (
                d.mount_state == "mounted"
                and mounted_before.get(d.name) == d.mount_point
                and (d.mount_point not in ours or d.kernel_path not in kernel)
            ):
                log.warning("mount of %s disappeared", d.name)
                if d.mount_point in ours:
                    try:
                        await self.rc(
                            "mount/unmount", {"mountPoint": d.mount_point}, timeout=10
                        )
                    except RcError:
                        pass
                d.mount_state, d.retry_at = "off", 0
                self.mark()
            if d.mount_state == "mounted":
                try:
                    st = vfs_replies.get(d.name)
                    if st is None or vfs_fs.get(d.name) != d.mounted_fs:
                        st = await self.rc("vfs/stats", {"fs": d.mounted_fs}, timeout=5)
                    elif isinstance(st, RcError):
                        raise st
                    dc = st.get("diskCache") or {}
                    uploads = int(dc.get("uploadsInProgress", 0)) + int(
                        dc.get("uploadsQueued", 0)
                    )
                    if (
                        uploads,
                        int(dc.get("bytesUsed", 0)),
                        int(dc.get("files", 0)),
                    ) != (d.uploads, d.cache_bytes, d.cache_files):
                        d.uploads, d.cache_bytes, d.cache_files = (
                            uploads,
                            int(dc.get("bytesUsed", 0)),
                            int(dc.get("files", 0)),
                        )
                        self.mark()
                    if d.error_kind == "uploads_pending" and not uploads:
                        d.retry_at = 0
                    if not d.meta_path:
                        d.meta_path, d.data_path = (
                            str(dc.get("pathMeta", "")),
                            str(dc.get("path", "")),
                        )
                except RcError:
                    pass
            want = self._wants_mount(d.name)
            if (
                want
                and d.mount_state in ("off", "waiting", "error")
                and d.retry_at <= now
            ) or (
                not want
                and d.mount_state in ("mounted", "error", "waiting")
                and d.retry_at <= now
            ):
                self._spawn(self.reconcile_drive(d.name))

        self._stop_syncs_for_offline()
        for f in list(self.folders.values()):
            if f.job_id:
                await self._poll_job(f)

        try:
            # The engine moves streamed files, so only while a drive is mounted; syncs report
            # through their own processes
            moving: list[str] = []
            speed = 0
            if self._engine_streaming():
                stats = stats_reply
                if stats is None:
                    stats = await self.rc("core/stats", {}, timeout=5)
                elif isinstance(stats, RcError):
                    raise stats
                moving = [
                    str(t.get("name", "")) for t in stats.get("transferring") or []
                ]
                speed = _stats_speed(stats)
            for f in self.folders.values():
                if f.job_id:
                    moving += f.moving
                    speed += int(f.progress.get("speed", 0) or 0)
            transfers = {
                "count": len(moving),
                "speed": speed,
                "names": [
                    util.neutralize_controls(os.path.basename(n)) for n in moving[:3]
                ],
            }
            if transfers != self.transfers:
                self.transfers = transfers
                self.mark()
        except RcError:
            pass

    def _engine_streaming(self) -> bool:
        return any(
            d.mount_state in ("mounting", "mounted", "unmounting")
            for d in self.drives.values()
        )

    def _on_resume(self) -> None:
        now = time.time()
        for d in self.drives.values():
            if (
                d.mount_state in ("waiting", "error")
                and d.error_kind != "auth"
                and d.retry_at != float("inf")
            ):
                d.retry_at = now + 3
                d.backoff = 0
        for f in self.folders.values():
            if not f.attention:
                f.retry_at = min(f.retry_at, now + 10) if f.retry_at else 0
                f.next_due = min(f.next_due, now + 10)
                f.backoff = 0
        for name in self.drives:
            q = self.st["quota"].get(name)
            if q:
                q["at"] = 0
        self.wake()

    async def _slow_loop(self: "Daemon") -> None:
        while not self._stop.is_set():
            await self._sleep(5)
            try:
                await self._maintain(time.time())
            except Exception:
                log.exception("maintenance failed")

    async def _maintain(self: "Daemon", now: float) -> None:
        """What the slow loop looks at every few seconds. Most of it is due only now and
        then: the rest of the time, a few comparisons and one stat."""
        if self.engine_state != "running":
            return
        if now >= self._recent_due and (
            now - self._recent_at >= RECENT_TTL or self._recent_due
        ):
            await self._refresh_recent()
        if self.online and not self.cfg["work_offline"]:
            await self._refresh_quotas(now)
        # Read and hashed again only when the file was touched
        sig = self._filters_signature()
        if sig != self._filters_sig:
            self._filters_sig = sig
            self._global_filters_changed()
        if now - self._backups_pruned > 6 * 3600:
            self._backups_pruned = now
            await self.fs(
                _prune_backups,
                str(paths.backup_root()),
                int(self.cfg.get("backup_days", 30)),
                timeout=120,
            )
            self._backups_stale = True
        # Only when they may have changed: at start, after a sync that changed files or
        # pruning, and when the panel opens (the user may have deleted some by hand)
        if self._backups_stale:
            self._backups_stale = False
            count = await self.fs(_count_files, str(paths.backup_root()), timeout=20)
            if count != self.backup_files:
                self.backup_files = count
                self.mark()

    def _filters_signature(self) -> Any:
        try:
            st = paths.filters_file().stat()
            return (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        except OSError:
            return None

    def _read_global_filters(self) -> None:
        try:
            self._global_filters = paths.filters_file().read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            self._global_filters = ""
        self._global_md5 = filters.digest(self._global_filters)

    def _global_filters_changed(self: "Daemon") -> None:
        """filters.txt was edited, here or by hand: folders without their own list resync."""
        old = self._global_md5
        self._read_global_filters()
        if self._global_md5 == old:
            return
        log.info("filters changed: next syncs of folders using them are resyncs")
        self.st["filters_md5"] = self._global_md5
        for f in self.folders.values():
            if not f.excludes:
                self._filters_changed(f)
        self._persist_all_folders()

    def _filters_of(self, f: Folder) -> tuple[Path, str]:
        """The file with f's rules and the rules in it: its own list, else filters.txt."""
        if f.excludes:
            return paths.folder_filters_file(f.id), filters.override_text(f.excludes)
        return paths.filters_file(), self._global_filters

    def _matcher(self, f: Folder) -> filters.Matcher:
        # Asked for every file event: rebuilt only when the folder's rules change
        key = "\n".join(f.excludes) if f.excludes else self._global_md5
        cached = self._matchers.get(f.id)
        if cached is None or cached[0] != key:
            cached = (key, filters.Matcher(self._filters_of(f)[1]))
            self._matchers[f.id] = cached
        return cached[1]

    def _check_filters(self, f: Folder) -> None:
        """A folder whose rules differ from its last sync's resyncs once: newer wins, nothing
        is deleted, backups are kept. Files newly excluded stay where they are on both sides;
        files no longer excluded are brought over."""
        md5 = filters.digest(self._filters_of(f)[1])
        if not f.initialized or not f.filters_md5:
            f.filters_md5 = f.filters_md5 or md5
            return
        if md5 != f.filters_md5:
            f.resync_reason = f.resync_reason or "filters"
        elif f.resync_reason == "filters":
            # Changed and changed back before any sync used it
            f.resync_reason = ""

    def _filters_changed(self: "Daemon", f: Folder) -> None:
        self._check_filters(f)
        self._forget_cursor(f)
        # Folders newly synced (or no longer) are watched (or not) from now on
        if f.watching or f.id in self._folder_wds:
            self._unwatch_folder(f.id)
            self._watch_folder(f)
        self.mark()

    async def _refresh_quotas(self, now: float, only: str | None = None) -> None:
        for name in list(self.remotes):
            if only and name != only:
                continue
            q = self.st["quota"].get(name) or {}
            if q.get("unsupported") and now - q.get("at", 0) < 24 * 3600:
                continue
            if not only and now - q.get("at", 0) < QUOTA_TTL:
                continue
            d = self.drives.get(name)
            if d is None or d.quota_busy:
                continue
            d.quota_busy = True
            try:
                about = await self.rc(
                    "operations/about", {"fs": f"{name}:"}, timeout=30
                )
                total, used = (
                    int(about.get("total", 0) or 0),
                    int(about.get("used", 0) or 0),
                )
                free = int(about.get("free", 0) or 0)
                if 0 < total < (1 << 50):
                    self.st["quota"][name] = {
                        "total": total,
                        "used": used,
                        "free": free,
                        "at": now,
                    }
                elif used:
                    self.st["quota"][name] = {
                        "total": 0,
                        "used": used,
                        "free": free,
                        "at": now,
                    }
                else:
                    self.st["quota"][name] = {"unsupported": True, "at": now}
                config.save_state(self.st)
                self.mark()
            except RcError as e:
                msg = str(e).lower()
                if "doesn't support about" in msg or "not supported" in msg:
                    self.st["quota"][name] = {"unsupported": True, "at": now}
                else:
                    # Keep what we had; try again in a few minutes
                    q["at"] = now - QUOTA_TTL + 300
                    self.st["quota"][name] = q
            finally:
                d.quota_busy = False

    def _recent_changed(self, key: str, delay: float) -> None:
        """Have this source's recent files scanned again in delay seconds."""
        self._recent_stale.add(key)
        now = time.time()
        self._recent_due = min(self._recent_due or now + delay, now + delay)

    async def _refresh_recent(self) -> None:
        """Scan again the sources whose recent files changed, and once a minute all the
        others but folders watched in full, then merge them with what was last found in
        each. Scanning every synced folder reads all their entries, tens of thousands: too
        much to do after every sync, or every minute."""
        now = time.time()
        everything = now - self._recent_at >= RECENT_TTL
        sources: dict[str, Callable[[], list[dict[str, Any]]]] = {}
        for d in self.drives.values():
            if d.mount_state == "mounted" and d.meta_path:
                sources[f"drive:{d.name}"] = partial(
                    recent.from_vfs_cache,
                    d.meta_path,
                    d.data_path,
                    d.mount_point,
                    d.name,
                    RECENT_LIMIT,
                )
        # How old a source's last scan may be when every source is due: a folder whose
        # every change sends an event is scanned on those, and only now and then otherwise
        oldest: dict[str, float] = {}
        for f in self.folders.values():
            if f.initialized:
                key = f"folder:{f.id}"
                sources[key] = partial(
                    recent.from_local_folder,
                    f.local,
                    f.remote,
                    f.path,
                    RECENT_LIMIT,
                    self._matcher(f).ignored_entry,
                )
                if f.watching and f.watch_complete and not f.watch_pending:
                    oldest[key] = RECENT_WATCHED_TTL
        for key in set(self._recent_groups) - set(sources):
            del self._recent_groups[key]
        scan = {
            key: fn
            for key, fn in sources.items()
            if key in self._recent_stale
            or key not in self._recent_groups
            or (
                everything
                and now - self._recent_groups[key][0] >= oldest.get(key, RECENT_FRESH)
            )
        }
        self._recent_stale = set()
        if scan:
            try:
                found = await self.fs(
                    lambda: {key: fn() for key, fn in scan.items()}, timeout=30
                )
            except (asyncio.TimeoutError, OSError):
                self._recent_stale |= set(scan)
                return
            for key, items in found.items():
                self._recent_groups[key] = (now, items)
        if everything:
            self._recent_at = now
        if not self._recent_stale:  # else one changed while it was scanned: due again
            self._recent_due = 0.0
        items = [
            dict(
                item,
                name=util.neutralize_controls(item["name"]),
                folder=util.neutralize_controls(item["folder"]),
            )
            for item in recent.merge(
                (items for _, items in self._recent_groups.values()), RECENT_LIMIT
            )
        ]
        if items != self.recent:
            self.recent = items
            self.mark()
