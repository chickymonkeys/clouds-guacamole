"""Folders kept local: when each syncs, and what a sync's end means."""

import asyncio
import logging
import os
import time
from typing import TYPE_CHECKING, Any

from .. import bisync, config, filters, paths, providers, util
from ..rc import RcError, RcUnavailable
from .common import (
    BISYNC_RETRIES,
    BISYNC_RETRY_SLEEP,
    CHANGED_MAX_BACKOFF,
    CHANGED_RETRY,
    DEBOUNCE,
    FOLLOWUP_DEBOUNCE,
    MAX_DIRTY_WAIT,
    MAX_SYNC_JOBS,
    NETWORK_MAX_BACKOFF,
    SCHEDULER_MAX_SLEEP,
    SYNC_STATS_GROUP,
    Folder,
    _parse_conflicts,
    _stats_speed,
    _transient_failure,
)
from .core import DaemonCore
from .fsops import _ensure_link, _write_filters

if TYPE_CHECKING:
    from . import Daemon

log = logging.getLogger("guac")


class SyncingMixin(DaemonCore):
    # ------------------------------------------------------------------ folders kept local

    def _rebuild_folders(self: "Daemon") -> None:
        seen = set()
        now = time.time()
        for rname, r in self.cfg["remotes"].items():
            for spec in r.get("folders", []):
                fid = spec["id"]
                seen.add(fid)
                f = self.folders.get(fid)
                if f is None:
                    saved = self.st["folders"].get(fid, {})
                    f = Folder(
                        id=fid,
                        remote=rname,
                        path=spec["path"],
                        local=str(paths.expand(spec["local"])),
                        paused=spec.get("paused", False),
                        label=spec.get("label") or "",
                        excludes=list(spec.get("excludes") or []),
                    )
                    f.initialized = bool(saved.get("initialized"))
                    f.last_sync = float(saved.get("last_sync", 0))
                    f.last_changes = int(saved.get("last_changes", 0))
                    f.expected_checks = int(saved.get("expected_checks", 0))
                    f.conflicts = list(saved.get("conflicts", []))[:20]
                    f.attention = str(saved.get("attention", ""))
                    f.attention_code = str(saved.get("attention_code", ""))
                    f.error = str(saved.get("error", ""))
                    f.error_kind = str(saved.get("error_kind", ""))
                    f.resync_reason = str(saved.get("resync_reason", ""))
                    f.recovery_attempted = bool(saved.get("recovery_attempted"))
                    if saved.get("local_changes"):
                        f.dirty_since = f.last_event = now
                    # Saved by older versions: one digest of filters.txt for every folder
                    f.filters_md5 = str(
                        saved.get("filters_md5") or self._legacy_filters_md5
                    )
                    if self.st.get("filters_changed"):
                        f.filters_md5 = "changed"
                    self._check_filters(f)
                    # Catch up shortly after start, staggered so they don't all list at once
                    f.next_due = now + 5 + len(self.folders) * 2
                    self.folders[fid] = f
                    self._watch_folder(f)
                else:
                    f.paused = spec.get("paused", False)
                    f.label = spec.get("label") or ""
                    excludes = list(spec.get("excludes") or [])
                    if excludes != f.excludes:
                        f.excludes = excludes
                        self._filters_changed(f)
        self.st.pop("filters_changed", None)
        for fid in list(self.folders):
            if fid not in seen:
                self._unwatch_folder(fid)
                self._matchers.pop(fid, None)
                del self.folders[fid]
                self.st["folders"].pop(fid, None)

    @staticmethod
    def _folder_record(f: Folder) -> dict[str, Any]:
        return {
            "initialized": f.initialized,
            "last_sync": f.last_sync,
            "last_changes": f.last_changes,
            "expected_checks": f.expected_checks,
            "conflicts": f.conflicts[:20],
            "attention": f.attention,
            "attention_code": f.attention_code,
            "error": f.error,
            "error_kind": f.error_kind,
            "filters_md5": f.filters_md5,
            "resync_reason": f.resync_reason,
            "recovery_attempted": f.recovery_attempted,
            "local_changes": bool(f.dirty_since and not f.followup_only),
        }

    def _persist_folder(self, f: Folder) -> None:
        if f.id not in self.folders:
            return
        self.st["folders"][f.id] = self._folder_record(f)
        config.save_state(self.st)

    def _persist_all_folders(self) -> None:
        for f in self.folders.values():
            self.st["folders"][f.id] = self._folder_record(f)
        config.save_state(self.st)

    def _sync_held(self, f: Folder) -> bool:
        """Only the user can start this folder syncing again."""
        return f.paused or self.cfg["work_offline"]

    def _folder_blocked(self, f: Folder) -> bool:
        return bool(self._sync_held(f) or f.job_id or f.attention)

    def _folder_due(self, f: Folder, now: float) -> bool:
        if self._folder_blocked(f):
            return False
        if f.retry_at > now:
            return False
        if f.dirty_since:
            # Local edits coming in hold back any sync, even one that fell due or is a retry,
            # until they settle: a file saved mid-copy would fail it
            return now >= self._settled_at(f)
        if not f.initialized or f.resync_reason or f.force_next:
            return True
        return now >= f.next_due

    def _folder_due_at(self, f: Folder, now: float) -> float:
        """When _folder_due turns true for f if nothing else changes (inf: not by itself)."""
        if self._folder_blocked(f) or f.remote not in self.remotes:
            return float("inf")
        if f.dirty_since:
            at = self._settled_at(f)
        elif not f.initialized or f.resync_reason or f.force_next:
            at = now
        else:
            at = f.next_due
        return max(at, f.retry_at)

    @staticmethod
    def _settled_at(f: Folder) -> float:
        """When f's local edits count as settled: DEBOUNCE after the last one, and never more
        than MAX_DIRTY_WAIT after they began, or after the retry they waited for fell due."""
        return min(
            f.last_event + DEBOUNCE, max(f.dirty_since, f.retry_at) + MAX_DIRTY_WAIT
        )

    @staticmethod
    def _skip_settling(f: Folder) -> None:
        """The user asked for this sync: it doesn't wait for local edits to settle."""
        if f.dirty_since:
            f.last_event = min(f.last_event, time.time() - DEBOUNCE)

    def _scheduler_sleep(self, now: float) -> float:
        """How long the scheduler can sleep before a folder is due. Folders due but held back
        (all sync slots busy) are looked at again every second."""
        due_at = min(
            (self._folder_due_at(f, now) for f in self.folders.values()),
            default=float("inf"),
        )
        if due_at <= now:
            return 1.0
        return min(max(due_at - now, 0.05), SCHEDULER_MAX_SLEEP)

    async def _scheduler(self: "Daemon") -> None:
        sleep = SCHEDULER_MAX_SLEEP
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._wake.wait(), sleep)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()
            sleep = SCHEDULER_MAX_SLEEP
            if self.engine_state != "running":
                continue
            await self._start_due_folders()
            sleep = self._scheduler_sleep(time.time())

    async def _start_due_folders(self: "Daemon") -> None:
        now = time.time()
        # Kept folders never overlap (see _validate_local) and each sync has its own rclone
        # process, so folders of the same drive sync side by side
        running = [f for f in self.folders.values() if f.job_id]
        # Local edits first, then never-synced folders, then routine checks
        order = sorted(
            self.folders.values(),
            key=lambda f: (not f.dirty_since, f.initialized, f.next_due),
        )
        for f in order:
            if len(running) >= MAX_SYNC_JOBS:
                break
            if not self._folder_due(f, now) or f.remote not in self.remotes:
                continue
            try:
                started = await self._start_sync(f)
            except Exception as e:
                log.exception("could not start sync of %s", f.id)
                # Shown on the folder, and retried soon: most causes are passing
                if isinstance(e, OSError):
                    f.error = f"Can't use {e.filename or f.local}: {e.strerror or e}"
                elif isinstance(e, asyncio.TimeoutError):
                    f.error = f"{f.local} did not respond"
                else:
                    f.error = f"Could not start the sync: {util.clean_error(str(e)) or type(e).__name__}"
                f.error_kind = "other"
                f.retry_at = now + 15
                self.mark()
                started = False
            if started:
                running.append(f)

    async def _start_sync(self: "Daemon", f: Folder) -> bool:
        now = time.time()
        try:
            exists = await self.fs(os.path.isdir, f.local, timeout=5)
        except asyncio.TimeoutError:
            exists = False
        if not exists:
            if f.initialized:
                self._folder_attention(
                    f,
                    "missing_local",
                    f"The local folder {f.local} is missing. Restore it, or re-download with Resync.",
                )
                return False
            await self.fs(lambda p: os.makedirs(p, exist_ok=True), f.local, timeout=10)
        rtype = self.remotes.get(f.remote, {}).get("type", "")
        link = await self.fs(_ensure_link, f.id, f.local, timeout=5)
        filters_path, filters_text = self._filters_of(f)
        if f.excludes:
            await self.fs(_write_filters, filters_path, filters_text, timeout=5)
        f.run_filters_md5 = filters.digest(filters_text)
        params: dict[str, Any] = {
            "path1": providers.bisync_remote_spec(f.remote, rtype, f.path),
            "path2": link,
            "workdir": str(paths.ensure_private_dir(paths.bisync_dir(f.id))),
            "filtersFile": str(filters_path),
            "createEmptySrcDirs": True,
            "compare": "size,modtime",
            # Conflicts never lose data: the newer file wins, the other is kept as name.conflictN
            "conflictResolve": "newer",
            "conflictLoser": "num",
            "conflictSuffix": "conflict",
            "resilient": True,
            "recover": True,
            "maxLock": "5m",
            # bisync's command-line default; through rc it would otherwise abort on any deletion
            "maxDelete": 50,
            # Local files a sync overwrites or deletes are moved here instead of being lost
            "backupDir2": str(paths.backup_dir(f.id) / time.strftime("%Y-%m-%d")),
            "_async": True,
            "_group": SYNC_STATS_GROUP,
            "_config": {
                # notes.conflict1.md rather than notes.md.conflict1, so it still opens in the
                # right app
                "SuffixKeepExtension": True,
                # A file saved while it was copied is copied again within the same sync, once
                # it settles (--resilient)
                "Retries": BISYNC_RETRIES,
                "RetriesInterval": f"{BISYNC_RETRY_SLEEP}s",
            },
        }
        if not f.initialized or f.resync_reason:
            params["resync"] = True
            params["resyncMode"] = "newer"
        if f.force_next:
            params["force"] = True
        f.run_resync = bool(params.get("resync"))
        f.run_forced = bool(params.get("force"))
        if f.run_resync and f.resync_reason == "recover":
            # Survives an interruption or restart between the repair and the next sync.
            f.recovery_attempted = True
            self._persist_folder(f)
        worker = await self._start_worker(f)
        try:
            res = await self.rc("sync/bisync", params, timeout=30, client=worker.rcc)
        except Exception:
            await self._stop_worker(f.id)
            raise
        f.job_id = int(res.get("jobid", 0))
        f.job_started = now
        f.progress = {}
        f.run_had_changes = bool(f.dirty_since and not f.followup_only)
        f.dirty_since = 0
        f.dirty_during_run = False
        f.followup_only = False
        f.force_next = False
        log.info(
            "sync %s (%s:%s) started%s",
            f.id,
            f.remote,
            f.path,
            " [resync]" if params.get("resync") else "",
        )
        # Most syncs finish within milliseconds: look again soon rather than on the next tick
        loop = asyncio.get_running_loop()
        for delay in (0.0, 0.3, 1.0):
            loop.call_later(delay, self._tick_now.set)
        self.mark()
        return bool(f.job_id)

    async def _poll_job(self: "Daemon", f: Folder) -> None:
        if f.stopping:
            return
        group = SYNC_STATS_GROUP
        job = f.job_id
        w = self.workers.get(f.id)
        lost = w is None or w.proc.returncode is not None
        if w is not None and not lost:
            try:
                js = await self.rc(
                    "job/status", {"jobid": f.job_id}, timeout=5, client=w.rcc
                )
            except RcError as e:
                lost = "not found" in str(e).lower() or isinstance(e, RcUnavailable)
                if not lost:
                    return
        if f.job_id != job or f.stopping:
            return  # cancelled meanwhile (removed, offline, or shutting down)
        if lost or w is None:
            log.warning("sync %s lost its rclone process; retrying", f.id)
            await self._stop_worker(f.id)
            f.job_id, f.progress, f.moving = 0, {}, []
            f.backoff = min(max(f.backoff * 2, 5.0), 300.0)
            f.retry_at = time.time() + f.backoff
            if f.backoff > 5:
                # Once can be a kill from outside; again and again is worth showing
                f.error = "rclone keeps stopping during this sync; see the log"
                f.error_kind = "other"
            self._keep_changes_waiting(f)
            self.mark()
            return
        if not js.get("finished"):
            try:
                stats = await self.rc(
                    "core/stats", {"group": group}, timeout=5, client=w.rcc
                )
            except RcError:
                return
            f.moving = [str(t.get("name", "")) for t in stats.get("transferring") or []]
            current = (stats.get("transferring") or [{}])[0]
            progress = {
                "bytes": int(stats.get("bytes", 0)),
                "totalBytes": int(stats.get("totalBytes", 0)),
                "transfers": int(stats.get("transfers", 0)),
                "totalTransfers": int(stats.get("totalTransfers", 0)),
                "checks": int(stats.get("checks", 0)),
                "expectedChecks": f.expected_checks,
                "current": util.neutralize_controls(
                    os.path.basename(str(current.get("name", "")))
                ),
                "speed": _stats_speed(stats),
            }
            if progress != f.progress:
                f.progress = progress
                self.mark()
            return
        await self._finish_sync(f, js)

    async def _finish_sync(self: "Daemon", f: Folder, js: dict[str, Any]) -> None:
        group = SYNC_STATS_GROUP
        changes = checks = 0
        w = self.workers.get(f.id)
        try:
            if w is not None:
                stats = await self.rc(
                    "core/stats",
                    {"group": group, "short": True},
                    timeout=5,
                    client=w.rcc,
                )
                changes = (
                    int(stats.get("transfers", 0))
                    + int(stats.get("deletes", 0))
                    + int(stats.get("renames", 0))
                )
                checks = int(stats.get("checks", 0))
        except RcError:
            pass
        await self._stop_worker(f.id)
        f.moving = []
        out = js.get("output")
        text = str(out.get("output", "")) if isinstance(out, dict) else ""
        err = str(js.get("error") or "")
        now = time.time()
        was_resync = f.run_resync
        rerun, f.rerun = f.rerun, False
        f.job_id, f.progress = 0, {}
        conflicts = _parse_conflicts(text)
        # A later error doesn't undo conflict copies made earlier in this run.
        if conflicts:
            f.conflicts = (conflicts + [c for c in f.conflicts if c not in conflicts])[
                :20
            ]
            self.notify(
                f"conflict:{f.id}",
                "Sync conflict",
                "Kept both versions of "
                + (f"{len(conflicts)} files" if len(conflicts) > 1 else "a file")
                + ". Open Clouds Guacamole to see which.",
            )
        if js.get("success"):
            f.initialized, f.resync_reason = True, ""
            if not was_resync:
                f.recovery_attempted = False
            # Rules changed while this sync ran: one more resync, with the new ones
            f.filters_md5 = f.run_filters_md5
            self._check_filters(f)
            f.last_sync, f.last_changes = now, changes
            f.expected_checks = checks or f.expected_checks
            f.error = f.error_kind = f.attention = f.attention_code = ""
            f.backoff = 0
            f.next_due = now if rerun else now + self.cfg["sync_interval_min"] * 60
            if f.dirty_during_run:
                f.dirty_since = now
                f.last_event = now + FOLLOWUP_DEBOUNCE - DEBOUNCE
                f.followup_only = True
            if rerun:
                self._skip_settling(f)
            self._ensure_watching(f)
            log.info(
                "sync %s done: %d change(s)%s",
                f.id,
                changes,
                f" [{len(conflicts)} conflict(s)]" if conflicts else "",
            )
        else:
            critical = next(
                (
                    line
                    for line in (err + "\n" + text).splitlines()
                    if "critical error:" in line.lower()
                ),
                "",
            )
            detail = util.clean_error(critical or err or text)
            blob = (err + "\n" + critical + "\n" + text[-6000:]).lower()
            transient = _transient_failure(blob)
            # The whole output: the cause often comes long before the critical line
            # Without the tries bisync made again: an error a retry fixed isn't why it stopped
            last = bisync.drop_retried(text)
            changed = bisync.changed_under_sync(last, err)
            other = bisync.other_sync_error(last, err)
            if changed is None and not other:
                # A last try that only repeats the consequence ("not deleting files as there
                # were IO errors": bisync's retries through rc before the stats group fix).
                # Then the earlier tries are all there is to go by, for either kind of error
                changed = bisync.changed_under_sync(text, err)
                other = bisync.other_sync_error(text, err)
            # The file changing is the cause only when nothing else failed too
            if other:
                changed = None
            log.warning(
                "sync %s failed: %s%s",
                f.id,
                detail,
                f" ({transient})"
                if transient
                else (
                    " (a file changed while it was copied)"
                    if changed is not None
                    else ""
                ),
            )
            if (
                "run with --force" in blob
                or "too many deletes" in blob
                or "safety abort" in blob
            ):
                self._folder_attention(
                    f,
                    "safety",
                    "Safety stop: most files changed or were deleted on one side. "
                    + (
                        "Check both copies, then choose Resync (restores, never deletes)."
                        if f.resync_reason or not f.initialized
                        else "Check both copies, then choose Sync anyway (applies it) or Resync (restores, never deletes)."
                    ),
                )
            elif "cannot sync to an empty directory" in blob:
                self._folder_attention(
                    f,
                    "empty",
                    "One side is empty, so nothing was synced. "
                    "Resync restores files to the empty side."
                    + (
                        ""
                        if f.resync_reason or not f.initialized
                        else " Sync anyway would empty the other side too."
                    ),
                )
            elif "file name too long" in blob:
                self._folder_attention(
                    f,
                    "too_long",
                    "The paths are too long for bisync's state files. "
                    "Keep a folder higher up, or use a shorter local path.",
                )
            elif "prior lock file found" in blob:
                f.retry_at = now + 90
                f.error, f.error_kind = (
                    "Waiting for a previous sync to release its lock",
                    "lock",
                )
            elif "directory not found" in blob and f.path and f.remote.lower() in blob:
                self._folder_attention(
                    f,
                    "remote_missing",
                    f"The cloud folder '{f.path}' was not found. It may have been moved or deleted.",
                )
            else:
                kind = transient or util.classify_error(blob)
                if kind == "auth":
                    self._folder_attention(
                        f,
                        "auth",
                        "Sign-in expired or was revoked. Reconnect this account.",
                    )
                    if "must run --resync" in blob:
                        f.resync_reason = f.resync_reason or "recover"
                elif kind not in ("network", "rate") and changed is not None:
                    # A file saved again every time this sync copied it. Nothing is broken:
                    # once the edits settle, an ordinary sync takes the newer copy over, from
                    # the listings this one began with. A resync now would meet the same edits
                    # mid-copy and fail as a repair. A resync that met them stays pending.
                    if not was_resync:
                        self._record_stopped_sync(f, text)
                    # Counted by its own kind: a backoff left by a network outage isn't a streak
                    streak = f.error_kind in ("busy", "changing")
                    stuck = streak and f.backoff >= CHANGED_MAX_BACKOFF
                    # "Sync anyway" still applies once the edits settle, for one retry: after
                    # that, what the user agreed to may no longer be what it would apply
                    f.force_next = f.force_next or (f.run_forced and not streak)
                    if streak:
                        # A restart or a resume forgets the backoff, not the streak
                        f.backoff = min(
                            max(f.backoff * 2, CHANGED_RETRY), CHANGED_MAX_BACKOFF
                        )
                    else:
                        f.backoff = CHANGED_RETRY
                    f.retry_at = now + f.backoff
                    name = f" ({util.neutralize_controls(changed)})" if changed else ""
                    if stuck:
                        # Still at the longest wait, some ten minutes on: a file never quiet, or
                        # a cloud that changes what it stores. Waiting won't fix either
                        f.error = (
                            f"A file never matches its copy in the cloud{name}: it keeps "
                            "changing, or the cloud changes it on upload. "
                            "Retrying every 5 minutes."
                        )
                        f.error_kind = "changing"
                    elif streak:
                        f.error = (
                            f"A file keeps changing while it syncs{name}. "
                            "Trying again once it settles."
                        )
                        f.error_kind = "busy"
                    else:
                        # Once is an edit landing mid-upload: not worth showing
                        f.error, f.error_kind = "", "busy"
                elif kind not in ("network", "rate") and (
                    was_resync
                    or "must run --resync" in blob
                    or "cannot find prior" in blob
                    # --recover found the listings set aside and their backups don't match each
                    # other. bisync calls it retryable, but every retry reads the same backups:
                    # a name stored NFC in the cloud and NFD on disk fails this check for ever.
                    or "path1 and path2 are out of sync" in blob
                    or "md5 hash not found" in blob
                ):
                    if was_resync or f.recovery_attempted:
                        self._folder_attention(
                            f,
                            "resync_failed",
                            "Could not repair the sync state: "
                            + detail
                            + ". Check both copies, then choose Resync to try again. Nothing will be deleted.",
                        )
                    else:
                        f.resync_reason, f.retry_at = "recover", now + 2
                        f.error = f.error_kind = ""
                else:
                    # Never a resync, even after "must run --resync": a connection lost during
                    # a transfer sets the listings aside, and --recover puts them back on the
                    # next ordinary sync. A resync would bring back files deleted since the
                    # last sync. Should the backups be gone, that sync says so and repairs.
                    if not was_resync:
                        self._record_stopped_sync(f, text)
                    if f.error_kind in ("busy", "changing"):
                        # The waits for a changing file aren't this error's to double
                        f.backoff = 0
                    if kind == "rate":
                        f.backoff = min(max(f.backoff * 2, 120.0), 1800.0)
                        detail = self._shared_client_note(f.remote) or detail
                    elif kind == "network":
                        # Without a route no quick retry can work, and it coming back wakes
                        # the folder. Never stop trying: the route check can be wrong.
                        f.backoff = (
                            min(max(f.backoff * 2, 30.0), NETWORK_MAX_BACKOFF)
                            if self.online
                            else NETWORK_MAX_BACKOFF
                        )
                    elif "retryable" in blob or "please try again" in blob:
                        f.backoff = 30.0
                    else:
                        f.backoff = min(max(f.backoff * 2, 60.0), 1800.0)
                    f.retry_at = now + f.backoff
                    f.error, f.error_kind = detail, kind
            # Whatever started this sync, it is tried again then and not on the next timer
            if f.retry_at > now:
                f.next_due = min(f.next_due, f.retry_at)
            self._keep_changes_waiting(f)
        self._persist_folder(f)
        # A sync that copied nothing changed no file: most of them, every few minutes
        if changes or not js.get("success"):
            self._recent_changed(f"folder:{f.id}", 1)
            self._backups_due = True
        self.mark()
        self.wake()

    def _record_stopped_sync(self, f: Folder, output: str) -> None:
        """Have the next sync carry on from what a sync that stopped did: put back the listings
        it set aside, and record in them what it copied (bisync.restore_listings,
        bisync.record_copies). Not awaited: until this result is recorded, nothing may start
        another sync of the folder, which would read the listings."""
        workdir = paths.bisync_dir(f.id)
        try:
            if bisync.restore_listings(workdir):
                log.info("sync %s: the next one carries on from where it began", f.id)
            if copied := bisync.record_copies(workdir, output):
                log.info(
                    "sync %s: recorded %d file(s) it had copied", f.id, len(copied)
                )
        except Exception:
            log.exception("sync %s: could not record where it stopped", f.id)

    def _keep_changes_waiting(self, f: Folder) -> None:
        """A sync that didn't finish may not have carried the edits it set out with."""
        if not (f.run_had_changes or f.dirty_during_run):
            return
        now = time.time()
        f.dirty_since = f.dirty_since or now
        f.last_event = now
        f.followup_only = not f.run_had_changes
        f.run_had_changes = False

    def _folder_attention(self, f: Folder, code: str, message: str) -> None:
        f.attention, f.attention_code = message, code
        self._persist_folder(f)
        self.notify(
            f"attention:{f.id}:{code}",
            "A synced folder needs attention",
            "Open Clouds Guacamole for details.",
            "critical",
        )
        self.mark()
