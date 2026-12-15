"""Commands for browsing clouds and choosing folders kept local."""

import asyncio
import logging
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import config, filters, paths, providers, util
from .common import (
    _SYSTEM_DIRS,
    DEBOUNCE,
    MAX_BROWSE_ENTRIES,
    Folder,
    UserError,
    clean_remote_path,
)
from .core import DaemonCore
from .fsops import (
    _dir_nonempty,
    _list_dirs,
    _session_name_length,
    _write_if_changed,
)

if TYPE_CHECKING:
    from . import Daemon

log = logging.getLogger("guac")


class BrowsingMixin(DaemonCore):
    # --- browsing and folders kept local

    async def cmd_browse(self: "Daemon", args: dict[str, Any]) -> dict[str, Any]:
        self._need_engine()
        d = self._drive(args)
        path = clean_remote_path(args.get("path", ""))
        dirs: list[str] | None = None
        if d.mount_state == "mounted":
            try:
                dirs = await self.fs(
                    _list_dirs,
                    os.path.join(d.mount_point, path),
                    MAX_BROWSE_ENTRIES,
                    timeout=20,
                )
            except (OSError, asyncio.TimeoutError):
                dirs = None
        if dirs is None:
            res = await self.rc(
                "operations/list",
                {
                    "fs": f"{d.name}:",
                    "remote": path,
                    "opt": {"dirsOnly": True, "noModTime": True, "noMimeType": True},
                },
                timeout=60,
            )
            dirs = sorted(
                (
                    str(i.get("Name", ""))
                    for i in res.get("list") or []
                    if i.get("IsDir") and not str(i.get("Name", "")).startswith(".")
                ),
                key=str.lower,
            )
            dirs = dirs[:MAX_BROWSE_ENTRIES]
        kept = {f.path: f.id for f in self.folders.values() if f.remote == d.name}
        entries = []
        for n in dirs:
            p = f"{path}/{n}" if path else n
            inside = next(
                (
                    fid
                    for kp, fid in kept.items()
                    if kp == "" or p == kp or p.startswith(kp + "/")
                ),
                None,
            )
            contains = any(kp.startswith(p + "/") for kp in kept)
            entries.append(
                {
                    "name": util.neutralize_controls(n),
                    "path": p,
                    "kept": inside is not None,
                    "containsKept": contains,
                }
            )
        here = next(
            (
                fid
                for kp, fid in kept.items()
                if kp == "" or path == kp or path.startswith(kp + "/")
            ),
            None,
        )
        return {
            "remote": d.name,
            "path": path,
            "dirs": entries,
            "keptHere": here is not None,
            "containsKept": any(
                kp.startswith(path + "/") or (path == "" and kp) for kp in kept
            ),
            "suggestedLocal": str(paths.expand(self.cfg["local_root"]) / d.name / path)
            if path
            else str(paths.expand(self.cfg["local_root"]) / d.name),
            "truncated": len(dirs) >= MAX_BROWSE_ENTRIES,
        }

    async def cmd_folder_size(self: "Daemon", args: dict[str, Any]) -> dict[str, Any]:
        self._need_engine()
        d = self._drive(args)
        path = clean_remote_path(args.get("path", ""))
        rtype = self.remotes[d.name]["type"]
        res = await self.rc(
            "operations/size",
            {"fs": providers.bisync_remote_spec(d.name, rtype, path)},
            timeout=float(args.get("timeout", 60)),
        )
        return {"count": int(res.get("count", 0)), "bytes": int(res.get("bytes", 0))}

    def _validate_local(
        self, local: Path, remote: str, rpath: str, exclude: str = ""
    ) -> None:
        home = Path.home()
        if str(local) in ("/", str(home)) or any(
            paths.is_within(local, Path(s)) for s in _SYSTEM_DIRS
        ):
            raise UserError(
                "Pick a dedicated folder for this, not your whole home or a system folder"
            )
        if paths.overlaps(local, self.mount_root()):
            raise UserError(
                f"The local copy can't be inside the streaming folder {self.mount_root()}"
            )
        for name in self.drives:
            if paths.overlaps(local, self.desired_mount_point(name)):
                raise UserError(f"The local copy can't overlap where {name} is mounted")
        for p in (paths.state_dir(), paths.config_dir()):
            if paths.overlaps(local, p):
                raise UserError(
                    "The local copy can't be inside Guacamole's own folders"
                )
        for f in self.folders.values():
            if f.id == exclude:
                continue
            if paths.overlaps(local, Path(f.local)):
                raise UserError(f"That overlaps {f.local}, which is already kept local")
            if f.remote == remote and (
                f.path == ""
                or rpath == ""
                or rpath == f.path
                or rpath.startswith(f.path + "/")
                or f.path.startswith(rpath + "/")
            ):
                raise UserError(
                    f"That overlaps '{f.path or '/'}' on {remote}, which is already kept local"
                )

    async def cmd_add_folder(self: "Daemon", args: dict[str, Any]) -> dict[str, Any]:
        d = self._drive(args)
        rpath = clean_remote_path(args.get("path", ""))
        raw_local = str(args.get("local") or "").strip()
        local = (
            paths.expand(raw_local)
            if raw_local
            else paths.expand(self.cfg["local_root"]) / d.name / rpath
        )
        self._validate_local(local, d.name, rpath)
        spec = providers.bisync_remote_spec(d.name, self.remotes[d.name]["type"], rpath)
        if _session_name_length(spec, str(paths.link_dir() / "00000000")) > 250:
            raise UserError(
                "That cloud path is too long for bisync's state files; pick a folder higher up"
            )
        size = int(args.get("size_bytes") or 0)
        if size:
            probe = local
            while not probe.exists() and probe != probe.parent:
                probe = probe.parent
            free = shutil.disk_usage(probe).free
            if size > free - (1 << 30):
                raise UserError(
                    f"Not enough free space: the folder is {util.human_bytes(size)}, "
                    f"{util.human_bytes(free)} is free there"
                )
        fid = config.new_id()
        self.remote_cfg(d.name)["folders"].append(
            {"id": fid, "path": rpath, "local": str(local), "paused": False}
        )
        self.save_cfg()
        self.st["folders"].pop(fid, None)
        self._rebuild_folders()
        f = self.folders[fid]
        f.next_due = 0
        merging = await self.fs(_dir_nonempty, str(local), timeout=5)
        self.wake()
        self.mark()
        msg = f"Keeping {d.name}:{rpath or '/'} on this device at {local}"
        if merging:
            msg += (
                " (existing files there are merged; the newer copy of each file wins)"
            )
        if self.cfg["work_offline"]:
            msg += ". It first syncs when you go back online"
        return {"id": fid, "local": str(local), "message": msg}

    async def cmd_remove_folder(self: "Daemon", args: dict[str, Any]) -> dict[str, Any]:
        f = self._folder(args)
        if f.job_id:
            await self._cancel_sync(f)
        r = self.remote_cfg(f.remote)
        r["folders"] = [x for x in r["folders"] if x["id"] != f.id]
        self.save_cfg()
        self._rebuild_folders()
        config.save_state(self.st)
        shutil.rmtree(paths.bisync_dir(f.id), ignore_errors=True)
        try:
            os.unlink(paths.link_dir() / f.id)
        except OSError:
            pass
        message = f"Stopped keeping {f.remote}:{f.path or '/'} local; the files in {f.local} were left in place"
        if args.get("delete_local"):
            gio = shutil.which("gio")
            if not gio:
                raise UserError(
                    "Stopped syncing, but couldn't move the local copy to the trash (gio missing)"
                )
            proc = await asyncio.create_subprocess_exec(
                gio,
                "trash",
                f.local,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            _, err = await asyncio.wait_for(proc.communicate(), 120)
            if proc.returncode != 0:
                raise UserError(
                    "Stopped syncing, but moving the local copy to the trash failed: "
                    + util.clean_error(err.decode(errors="replace"))
                )
            message = f"Stopped keeping {f.remote}:{f.path or '/'} local and moved {f.local} to the trash"
        self.mark()
        return {"message": message}

    async def cmd_pause_folder(self: "Daemon", args: dict[str, Any]) -> dict[str, Any]:
        """Pause: no rclone runs for the folder until resumed, so it can be worked on offline.

        Local edits are still watched, so resuming knows they wait. Resuming runs one normal
        bisync at once: changes from both sides meet there with the usual safety stop and
        conflict copies, and nothing is forced or resynced.
        """
        f = self._folder(args)
        paused = bool(args.get("paused", True))
        name = f.label or self._folder_default_name(f)
        if paused == f.paused:
            return {"message": f"{name} is already {'paused' if paused else 'syncing'}"}
        for spec in self.remote_cfg(f.remote)["folders"]:
            if spec["id"] == f.id:
                spec["paused"] = paused
        self.save_cfg()
        f.paused = paused
        if paused:
            # A sync under way is left to finish: unlike going offline, a pause is in no hurry
            f.rerun = False
            self._persist_folder(f)
            message = (
                f"Paused {name} once the sync under way ends; nothing else syncs until you resume"
                if f.job_id
                else f"Paused {name}; nothing syncs until you resume"
            )
        else:
            self._catch_up(f)
            self.wake()
            if f.attention:
                message = f"Resumed {name}; it needs attention first"
            elif self.cfg["work_offline"]:
                message = f"Resumed {name}; it syncs when you go back online"
            else:
                message = f"Resumed {name}; catching up now"
        self.mark()
        return {"message": message}

    def _catch_up(self: "Daemon", f: Folder) -> None:
        """Sync at the first chance, whatever error or backoff was pending before, and without
        waiting for local edits to settle."""
        f.retry_at, f.backoff, f.next_due = 0, 0, 0
        f.error = f.error_kind = ""
        f.asked_for = True
        self._forget_cursor(f)
        self._skip_settling(f)
        self._ensure_watching(f)

    def _catch_up_folders(self: "Daemon") -> int:
        """A folder that was failing tries again at once. The others keep their place in the
        schedule: edits go out by themselves, and a check that fell due runs now, but checking
        everything regardless costs a full listing of every folder, minutes on a big one, and
        Dropbox answers a few too many with a five-minute wait. How many are paused."""
        paused = 0
        now = time.time()
        for f in self.folders.values():
            if f.paused:
                paused += 1
            elif f.error or f.retry_at > now:
                self._catch_up(f)
            else:
                self._ensure_watching(f)
        self.wake()
        return paused

    def _stop_syncs_for_offline(self: "Daemon") -> None:
        """Also runs on every tick, for a sync that was still starting as the switch went off."""
        if not self.cfg["work_offline"]:
            return
        for f in self.folders.values():
            if f.job_id and not f.stopping:
                self._spawn(self._stop_sync_for_offline(f))

    async def _stop_sync_for_offline(self: "Daemon", f: Folder) -> None:
        await self._cancel_sync(f)
        self._keep_changes_waiting(f)
        f.next_due = 0  # it never finished looking, whatever the schedule says
        self._persist_folder(f)
        self.mark()
        self.wake()  # back online meanwhile: it's free to start again

    def _back_online(self: "Daemon") -> int:
        """Drives and folders pick up at once, whatever backoff was pending. How many folders
        stay paused."""
        for d in self.drives.values():
            d.retry_at, d.backoff = 0, 0
            if d.mount_state == "mounted":
                d.error = d.error_kind = ""  # what held it up on its way out
            self._spawn(self.reconcile_drive(d.name, force=True))
        return self._catch_up_folders()

    def _work_offline_changed(self: "Daemon", was_offline: bool) -> str:
        """Stops everything that reaches the cloud by itself, until turned off. Each folder's
        own pause and each drive's own switch stay as they are, so exactly what was on comes
        back and nothing about them is rewritten. A running sync winds down at once, since a
        switch that says off should mean it and a sync can take minutes, or longer with the
        network gone. Uploads finish first: only a mounted drive sends them. Streaming stops
        too: with no network a mount has little left to offer, and fails or hangs on whatever
        isn't cached."""
        if self.cfg["work_offline"] == was_offline:
            return f"Work offline is already {'on' if was_offline else 'off'}"
        if self.cfg["work_offline"]:
            log.info("working offline")
            self._persist_all_folders()  # changes waiting from now on may wait for days
            for f in self.folders.values():
                f.rerun = False
            self._stop_syncs_for_offline()
            for d in self.drives.values():
                self._spawn(self.reconcile_drive(d.name, force=True))
            if any(f.job_id for f in self.folders.values()) or any(
                d.uploads for d in self.drives.values()
            ):
                return "Finishing what's under way, then working offline"
            return "Working offline; nothing connects until you go back online"
        log.info("back from working offline")
        paused = self._back_online()
        now = time.time()
        catching_up = any(
            f.job_id or self._folder_due_at(f, now) <= now + DEBOUNCE
            for f in self.folders.values()
        )
        message = "Back online; catching up now" if catching_up else "Back online"
        return message + (f" ({paused} paused)" if paused else "")

    async def cmd_set_folder(self: "Daemon", args: dict[str, Any]) -> dict[str, Any]:
        f = self._folder(args)
        if "label" in args:
            label = str(args.get("label") or "").strip()
            f.label = label if label != self._folder_default_name(f) else ""
            for spec in self.remote_cfg(f.remote)["folders"]:
                if spec["id"] == f.id:
                    spec["label"] = f.label or None
        self.save_cfg()
        self.mark()
        return {"message": "Saved"}

    async def cmd_set_excludes(self: "Daemon", args: dict[str, Any]) -> dict[str, Any]:
        """Never-synced patterns: filters.txt's without an id, else that folder's own list
        (an empty one goes back to filters.txt). Either way the folders whose rules change
        resync once, safely."""
        try:
            patterns = filters.clean_patterns(args.get("patterns") or [])
        except ValueError as e:
            raise UserError(str(e)) from None
        if not args.get("id"):
            text = filters.with_excludes(self._global_filters, patterns)
            if text != self._global_filters:
                await self.fs(
                    _write_if_changed, paths.filters_file(), text.encode(), timeout=5
                )
            self._filters_sig = self._filters_signature()
            self._global_filters_changed()
            self.wake()
            return {
                "message": "Saved; folders using these patterns resync safely",
                "excludes": filters.excludes_of(self._global_filters),
            }
        f = self._folder(args)
        name = f.label or self._folder_default_name(f)
        if patterns != f.excludes:
            for spec in self.remote_cfg(f.remote)["folders"]:
                if spec["id"] == f.id:
                    spec["excludes"] = patterns or None
            self.save_cfg()
            f.excludes = patterns
            self._filters_changed(f)
            self._persist_folder(f)
            self.wake()
        return {
            "message": (
                f"{name} uses its own never-synced patterns"
                if patterns
                else f"{name} uses the global never-synced patterns"
            ),
            "excludes": f.excludes,
        }

    async def cmd_sync_now(self: "Daemon", args: dict[str, Any]) -> dict[str, Any]:
        targets = (
            [self._folder(args)] if args.get("id") else list(self.folders.values())
        )
        if self.cfg["work_offline"]:
            message = "Working offline; nothing syncs until you go back online"
            if args.get("id"):
                raise UserError(message)
            return {"message": message}
        if args.get("id") and targets[0].paused:
            f = targets[0]
            raise UserError(
                f"{f.label or self._folder_default_name(f)} is paused; resume it to sync"
            )
        if args.get("id") and targets[0].attention:
            f = targets[0]
            raise UserError(
                f"{f.label or self._folder_default_name(f)} needs attention first"
            )
        paused = needs_you = 0
        for f in targets:
            if f.paused:
                paused += 1
            elif f.attention:
                needs_you += 1
            else:
                # An explicit ask overrides any waiting, for whatever reason it was waiting
                self._catch_up(f)
                # The running sync may have looked before the change this is asked for
                f.rerun = bool(f.job_id)
        self.wake()
        self.mark()
        if not targets:
            return {"message": "No folders are kept local"}
        if paused == len(targets):
            return {"message": "All folders are paused; nothing to sync"}
        skipped = []
        if paused:
            skipped.append(f"{paused} paused")
        if needs_you:
            skipped.append(
                f"{needs_you} {'needs' if needs_you == 1 else 'need'} attention"
            )
        if paused + needs_you == len(targets):
            return {"message": "Nothing to sync: " + ", ".join(skipped)}
        return {
            "message": "Syncing now" + (f" ({', '.join(skipped)})" if skipped else "")
        }

    async def cmd_resolve(self: "Daemon", args: dict[str, Any]) -> dict[str, Any]:
        """Act on a folder that needs attention: force (apply), resync (restore, never deletes), dismiss."""
        f = self._folder(args)
        action = str(args.get("action", ""))
        if action == "force":
            if (
                f.resync_reason or not f.initialized
            ) and f.attention_code != "missing_local":
                raise UserError(
                    "The sync state needs a Resync first; nothing will be deleted"
                )
            f.force_next = True
        elif action == "resync":
            f.resync_reason = "manual"
            f.force_next = False
            f.recovery_attempted = False
        elif action != "dismiss":
            raise UserError("Unknown action")
        if f.attention_code == "missing_local" and action in ("resync", "force"):
            await self.fs(lambda p: os.makedirs(p, exist_ok=True), f.local, timeout=10)
            f.resync_reason = "manual"
            f.force_next = False
        f.attention = f.attention_code = f.error = f.error_kind = ""
        f.retry_at, f.backoff, f.next_due = 0, 0, 0
        f.asked_for = True
        self._forget_cursor(f)
        self._skip_settling(f)
        self._persist_folder(f)
        self.wake()
        self.mark()
        if action != "dismiss" and self._sync_held(f):
            return {"message": "It runs as soon as this folder syncs again"}
        return {
            "message": {
                "force": "Syncing anyway",
                "resync": "Resyncing (nothing will be deleted)",
                "dismiss": "Dismissed",
            }[action]
        }

    async def cmd_clear_conflicts(
        self: "Daemon", args: dict[str, Any]
    ) -> dict[str, Any]:
        f = self._folder(args)
        f.conflicts = []
        self._persist_folder(f)
        self.mark()
        return {}
