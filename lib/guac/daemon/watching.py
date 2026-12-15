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
    IN_MODIFY,
    IN_MOVE_SELF,
    IN_MOVED_TO,
    IN_Q_OVERFLOW,
    IN_UNMOUNT,
    WATCH_MASK,
    Inotify,
)
from .common import _IGNORED_EVENT_RE, MAX_WATCH_DIRS, Folder
from .core import DaemonCore
from .fsops import _collect_dirs, _local_id, _new_child_dirs, _relative

if TYPE_CHECKING:
    from . import Daemon

log = logging.getLogger("guac")

# A folder some directories of which can't be watched is walked again at most this often
WATCH_RETRY = 3600.0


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
        # This pass looks at every directory again
        f.watch_complete = True
        self._watch_tree(f, f.local)

    def _watch_tree(self: "Daemon", f: Folder, top: str) -> None:
        """Watch top and below. Until that is done the folder isn't fully watched: counted
        here, not in the task, which starts later."""
        f.watch_pending += 1
        self._update_watched_since(f)
        self._spawn(self._add_watches(f, top))

    def _ensure_watching(self: "Daemon", f: Folder) -> None:
        """Also a folder that went away and came back, which no first sync will rewatch. If
        it was moved, the watches that followed it there must go."""
        if f.watch_error or f.watch_pending:
            return
        if not f.watching:
            self._unwatch_folder(f.id)
            self._watch_folder(f)
        elif not f.watch_complete and time.time() >= f.watch_retry_at:
            # A directory missed before may be watchable now: until then no check is skipped
            self._watch_folder(f)

    def _update_watched_since(self, f: Folder) -> None:
        """Keep watched_since: since when no local change can have gone unseen."""
        if not (f.watching and f.watch_complete and not f.watch_pending):
            f.watched_since = 0.0
        elif not f.watched_since:
            f.watched_since = time.monotonic()

    async def _add_watches(self: "Daemon", f: Folder, top: str) -> None:
        complete = False  # also if the pass raises: what it missed is unknown
        try:
            complete = await self._watch_dirs(f, top)
        finally:
            f.watch_pending -= 1
            if not complete:
                f.watch_complete = False
                if top == f.local:
                    f.watch_retry_at = time.time() + WATCH_RETRY
            self._update_watched_since(f)

    async def _watch_dirs(self: "Daemon", f: Folder, top: str) -> bool:
        """Whether every directory from top down now has a watch."""
        if self.inotify is None:
            f.watch_error = "File watching is unavailable; syncing on a timer only"
            return False
        inotify, matcher, local = self.inotify, self._matcher(f), f.local

        def skip(d: str) -> bool:
            return matcher.ignored(_relative(d, local), True)

        whole = top == local

        def walk() -> tuple[tuple[int, int] | None, list[str], bool]:
            local_id = _local_id(top) if whole else None
            dirs, complete = _collect_dirs(top, MAX_WATCH_DIRS, skip)
            return local_id, dirs, complete

        try:
            local_id, dirs, complete = await self.fs(walk, timeout=120)
        except (asyncio.TimeoutError, OSError):
            if whole:
                f.local_id = None
            return False
        if whole:
            f.local_id = local_id
        known = set(dirs)
        while dirs:
            if self.folders.get(f.id) is not f:
                return False  # removed while the walk was out
            complete = self._add_dir_watches(f, inotify, dirs) and complete
            if f.watch_error:
                complete = False
                break
            # One made inside a directory before its watch came sent no event: look again at
            # those just watched until nothing new turns up, as in a tree copied in
            try:
                # known changes only once this is back: the thread may read it as it is
                dirs, read = await self.fs(
                    _new_child_dirs, dirs, known, skip, timeout=120
                )
            except (asyncio.TimeoutError, OSError):
                complete = False
                break
            complete = complete and read
            if len(known) + len(dirs) > MAX_WATCH_DIRS:
                complete = False
                break
            if dirs:
                known.update(dirs)
                self._mark_folder_dirty(f, time.time())
                self.wake()
        was = f.watching
        f.watching = bool(self._folder_wds.get(f.id))
        if f.watching != was:
            self.mark()
        return complete

    def _add_dir_watches(self, f: Folder, inotify: Inotify, dirs: list[str]) -> bool:
        """Whether each of dirs now has a watch."""
        wds = self._folder_wds.setdefault(f.id, set())
        complete = True
        for d in dirs:
            try:
                wd = inotify.add_watch(
                    d, WATCH_MASK | (IN_MODIFY if f.modify_since else 0)
                )
            except OSError as e:
                if e.errno == errno.ENOSPC:
                    f.watch_error = "Too many folders to watch (raise fs.inotify.max_user_watches); syncing on a timer"
                    self.mark()
                    return False
                # One deleted since was seen going by its parent's watch
                complete = complete and e.errno == errno.ENOENT
                continue
            self._wd[wd] = (f.id, d)
            wds.add(wd)
        return complete

    def _watch_modify(self, f: Folder, on: bool) -> None:
        """Have every watch of f report IN_MODIFY (a write, before the file is closed), or
        stop. Wanted only while f holds a cloud cursor, which the first write forgets: else
        every write() would wake guacd. Adding a watch again changes its mask in place,
        losing no event. A path gone, or now another directory, means not every watch asks.
        modify_since set means every watch asks already, new ones included: nothing to do."""
        if on and f.modify_since:
            return
        f.modify_since = 0.0
        if self.inotify is None:
            return
        every = True
        for wd in list(self._folder_wds.get(f.id, ())):
            try:
                new = self.inotify.add_watch(
                    self._wd[wd][1], WATCH_MASK | (IN_MODIFY if on else 0)
                )
                if new != wd:
                    every = False
                    if new not in self._wd:
                        self.inotify.rm_watch(new)  # not one of ours
            except (OSError, KeyError):
                every = False
        if on and every:
            f.modify_since = time.monotonic()

    def _unwatch_folder(self, fid: str) -> None:
        f = self.folders.get(fid)
        if f is not None:
            f.watch_complete = False
            f.modify_since = 0.0
            self._update_watched_since(f)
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
        now = time.time()
        try:
            events = self.inotify.read()
        except OSError:
            self._events_lost(now)  # with whatever was read before the error
            return
        touched: set[str] = set()
        listed: set[str] = set()  # the recent files may be others, nothing to sync
        quieted: set[str] = set()
        for ev in events:
            if ev.mask & IN_Q_OVERFLOW:
                self._events_lost(now)
                continue
            entry = self._wd.get(ev.wd)
            if entry is None:
                continue
            fid, dirpath = entry
            f = self.folders.get(fid)
            if ev.mask & IN_UNMOUNT and f is not None:
                # What is there now is another filesystem's, and unwatched
                f.watch_complete = False
                self._update_watched_since(f)
            if ev.mask & IN_IGNORED:
                self._wd.pop(ev.wd, None)
                self._folder_wds.get(fid, set()).discard(ev.wd)
                continue
            if f is None:
                continue
            if ev.mask & IN_MODIFY:
                # The first write, of any name, since a cursor was taken: the cursor goes,
                # and so does IN_MODIFY until the next one. Closing the file wakes the syncer
                self._forget_cursor(f)
                if fid not in quieted:
                    quieted.add(fid)
                    self._watch_modify(f, False)
                continue
            # Never-synced files and folders never wake the syncer. Such a file is still
            # listed among the recent ones, unless it is hidden or in a hidden folder
            rel = _relative(os.path.join(dirpath, ev.name), f.local) if ev.name else ""
            if rel and self._matcher(f).ignored(rel, bool(ev.mask & IN_ISDIR)):
                if not any(part.startswith(".") for part in rel.split("/")):
                    listed.add(fid)
                continue
            if ev.name and not ev.mask & IN_ISDIR and _IGNORED_EVENT_RE.match(ev.name):
                # An editor's temp file doesn't wake it either. Its own rules may sync it
                # though: the next check must not be skipped past it
                self._forget_cursor(f)
                continue
            if ev.mask & IN_ISDIR and ev.mask & (IN_CREATE | IN_MOVED_TO):
                self._watch_tree(f, os.path.join(dirpath, ev.name))
            if ev.mask & (IN_DELETE_SELF | IN_MOVE_SELF) and dirpath == f.local:
                f.watching = False
                self._update_watched_since(f)
            touched.add(fid)
            self._mark_folder_dirty(f, now)
        for fid in touched | listed:
            # Saved, deleted or moved: its newest files may be others now
            self._recent_changed(f"folder:{fid}", 2)
        if touched:
            self.wake()

    def _events_lost(self: "Daemon", now: float) -> None:
        """Any folder may have changed meanwhile, and a directory made then may have no
        watch: each syncs, and is walked again after."""
        for f in self.folders.values():
            f.watch_complete = False
            self._update_watched_since(f)
            self._mark_folder_dirty(f, now)
            self._recent_changed(f"folder:{f.id}", 2)

    def _mark_folder_dirty(self: "Daemon", f: Folder, now: float) -> None:
        if f.next_cursor:
            # What the sync uploads now has IDs its listing doesn't know: if the cloud moved
            # it out again before the next probe, only the account-wide rule would tell
            f.next_cursor.ids = None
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
