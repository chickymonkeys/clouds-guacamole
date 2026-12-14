"""Local changes, from inotify, wake the syncer."""

import asyncio
import errno
import logging
import os
import time
from typing import TYPE_CHECKING

from ..inotify import (
    IN_CREATE,
    IN_DELETE_SELF,
    IN_IGNORED,
    IN_ISDIR,
    IN_MOVE_SELF,
    IN_MOVED_TO,
    IN_Q_OVERFLOW,
    Inotify,
)
from .common import _IGNORED_EVENT_RE, MAX_WATCH_DIRS, Folder
from .core import DaemonCore
from .fsops import _collect_dirs, _relative

if TYPE_CHECKING:
    from . import Daemon

log = logging.getLogger("guac")


class WatchingMixin(DaemonCore):
    # ------------------------------------------------------------------ inotify

    def _init_inotify(self) -> None:
        try:
            self.inotify = Inotify()
        except OSError as e:
            log.warning(
                "inotify unavailable (%s); folders kept local sync on a timer only", e
            )
            self.inotify = None
            return
        asyncio.get_running_loop().add_reader(self.inotify.fd, self._on_inotify)

    def _watch_folder(self: "Daemon", f: Folder) -> None:
        self._spawn(self._add_watches(f.id, f.local))

    def _ensure_watching(self: "Daemon", f: Folder) -> None:
        """Also a folder that went away and came back, which no first sync will rewatch. If
        it was moved, the watches that followed it there must go."""
        if not f.watching and not f.watch_error:
            self._unwatch_folder(f.id)
            self._watch_folder(f)

    async def _add_watches(self: "Daemon", fid: str, top: str) -> None:
        f = self.folders.get(fid)
        if f is None or self.inotify is None:
            if f is not None:
                f.watch_error = "File watching is unavailable; syncing on a timer only"
            return
        try:
            matcher, local = self._matcher(f), f.local
            dirs = await self.fs(
                _collect_dirs,
                top,
                MAX_WATCH_DIRS,
                lambda d: matcher.ignored(_relative(d, local), True),
                timeout=120,
            )
        except (asyncio.TimeoutError, OSError):
            return
        wds = self._folder_wds.setdefault(fid, set())
        for d in dirs:
            if fid not in self.folders:
                return
            try:
                wd = self.inotify.add_watch(d)
            except OSError as e:
                if e.errno == errno.ENOSPC:
                    f.watch_error = "Too many folders to watch (raise fs.inotify.max_user_watches); syncing on a timer"
                    self.mark()
                    break
                continue
            self._wd[wd] = (fid, d)
            wds.add(wd)
        was = f.watching
        f.watching = bool(wds)
        if f.watching != was:
            self.mark()

    def _unwatch_folder(self, fid: str) -> None:
        for wd in self._folder_wds.pop(fid, set()):
            self._wd.pop(wd, None)
            if self.inotify is not None:
                try:
                    self.inotify.rm_watch(wd)
                except OSError:
                    pass

    def _on_inotify(self: "Daemon") -> None:
        if self.inotify is None:
            return
        try:
            events = self.inotify.read()
        except OSError:
            return
        now = time.time()
        touched: set[str] = set()
        for ev in events:
            if ev.mask & IN_Q_OVERFLOW:
                for f in self.folders.values():
                    self._mark_folder_dirty(f, now)
                    self._recent_changed(f"folder:{f.id}", 2)
                continue
            entry = self._wd.get(ev.wd)
            if entry is None:
                continue
            fid, dirpath = entry
            if ev.mask & IN_IGNORED:
                self._wd.pop(ev.wd, None)
                self._folder_wds.get(fid, set()).discard(ev.wd)
                continue
            f = self.folders.get(fid)
            if f is None:
                continue
            if ev.name and _IGNORED_EVENT_RE.match(ev.name):
                continue
            # Never-synced files and folders never wake the syncer either
            if ev.name and self._matcher(f).ignored(
                _relative(os.path.join(dirpath, ev.name), f.local),
                bool(ev.mask & IN_ISDIR),
            ):
                continue
            if ev.mask & IN_ISDIR and ev.mask & (IN_CREATE | IN_MOVED_TO):
                self._spawn(self._add_watches(fid, os.path.join(dirpath, ev.name)))
            if ev.mask & (IN_DELETE_SELF | IN_MOVE_SELF) and dirpath == f.local:
                f.watching = False
            touched.add(fid)
            self._mark_folder_dirty(f, now)
        for fid in touched:
            # Saved, deleted or moved: its newest files may be others now
            self._recent_changed(f"folder:{fid}", 2)
        if touched:
            self.wake()

    def _mark_folder_dirty(self: "Daemon", f: Folder, now: float) -> None:
        if f.job_id:
            f.dirty_during_run = True
            return
        if not f.dirty_since or f.followup_only:
            f.dirty_since = now
            f.followup_only = False
            if self._sync_held(f):
                # They may wait for days, across reboots: don't forget they are there
                self._persist_folder(f)
            self.mark()
        f.last_event = now
