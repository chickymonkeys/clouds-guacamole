"""The state clients are sent."""

import asyncio
import json
import logging
import logging.handlers
import os
import time
from typing import Any

from .. import __version__, config, filters, paths, providers
from .common import _WAITING_KINDS, Drive, Folder
from .core import DaemonCore

log = logging.getLogger("guac")


class StateMixin(DaemonCore):
    # ------------------------------------------------------------------ state for clients

    def _folder_default_name(self, f: Folder) -> str:
        if f.path:
            return os.path.basename(f.path)
        return self.remote_cfg(f.remote).get("label") or f.remote

    def _folder_state(self, f: Folder, now: float) -> dict[str, Any]:
        if f.job_id:
            state = "syncing"  # also while paused: the sync under way still ends
        elif f.paused:
            state = "paused"
        elif self.cfg["work_offline"]:
            state = "offline"
        elif f.attention:
            state = "attention"
        elif f.error and f.error_kind in _WAITING_KINDS:
            state = "waiting"
        elif f.error and f.retry_at > now:
            state = "error"
        elif not f.initialized or f.resync_reason:
            state = "pending"
        elif f.dirty_since and not f.followup_only:
            state = "changes"
        else:
            state = "synced"
        return {
            "id": f.id,
            "remote": f.remote,
            "path": f.path,
            # The alias when set, else the folder's own name
            "name": f.label or self._folder_default_name(f),
            "label": f.label,
            "defaultName": self._folder_default_name(f),
            "local": f.local,
            "state": state,
            "paused": f.paused,
            # Local edits not synced yet: while held back, what catching up will bring
            "localChanges": bool(f.dirty_since and not f.followup_only),
            "initialized": f.initialized,
            "lastSync": int(f.last_sync),
            "lastChanges": f.last_changes,
            "nextSync": int(max(f.next_due, f.retry_at)) if not f.job_id else 0,
            "error": f.error,
            "errorKind": f.error_kind,
            "attention": f.attention,
            "attentionCode": f.attention_code,
            "resync": f.run_resync
            if f.job_id
            else bool(f.resync_reason) or not f.initialized,
            "progress": f.progress,
            "conflicts": f.conflicts[:5],
            "conflictCount": len(f.conflicts),
            "watching": f.watching,
            "watchError": f.watch_error,
            # Its own never-synced patterns; empty: the global list
            "excludes": f.excludes,
        }

    def build_state(self) -> dict[str, Any]:
        now = time.time()
        drives = []
        folder_count = syncing = attention = uploads = mounted = streaming = 0
        waiting_network = local_changes = 0
        for name in sorted(self.remotes, key=str.lower):
            r = self.remotes[name]
            c = self.remote_cfg(name)
            d = self.drives.get(name) or Drive(name)
            prov = r["provider"]
            q = self.st["quota"].get(name) or {}
            total, used = int(q.get("total", 0)), int(q.get("used", 0))
            folders = [
                self._folder_state(f, now)
                for f in self.folders.values()
                if f.remote == name
            ]
            folders.sort(key=lambda x: x["path"].lower())
            folder_count += len(folders)
            syncing += sum(1 for x in folders if x["state"] == "syncing")
            waiting_network += sum(
                1
                for x in folders
                if x["state"] == "waiting" and x["errorKind"] == "network"
            )
            local_changes += sum(1 for x in folders if x["localChanges"])
            attention += sum(
                1
                for x in folders
                if x["attention"] or x["state"] == "error" or x["conflictCount"]
            )
            attention += 1 if d.mount_state in ("error", "foreign") else 0
            uploads += d.uploads
            mounted += 1 if d.mount_state == "mounted" else 0
            streaming += 1 if c.get("stream") else 0
            drives.append(
                {
                    "name": name,
                    "label": c.get("label") or name,
                    "type": r["type"],
                    "provider": prov["name"],
                    "providerId": prov["id"],
                    "glyph": prov["glyph"],
                    "color": prov["color"],
                    "stream": bool(c.get("stream")),
                    "mountState": "offline"
                    if d.mount_state == "off"
                    and c.get("stream")
                    and self.cfg["work_offline"]
                    else d.mount_state,
                    "mounted": d.mount_state == "mounted",
                    "mountPath": str(self.desired_mount_point(name)),
                    "customPath": bool(c.get("mount_path")),
                    "error": d.error,
                    "errorKind": d.error_kind,
                    "retrying": now < d.retry_at < float("inf"),
                    "quotaKnown": total > 0,
                    "quotaTotal": total,
                    "quotaUsed": used,
                    "quotaFree": int(q.get("free", 0)),
                    "quotaPercent": round(used / total * 100, 1) if total else 0,
                    "uploads": d.uploads,
                    "cacheBytes": d.cache_bytes,
                    "warnings": providers.visible_warnings(
                        r["warnings"], c.get("hidden_hints") or []
                    ),
                    "customClient": r["custom_client"],
                    "canCustomClient": r["type"] in providers.CLIENT_GUIDES,
                    "folders": folders,
                }
            )
        return {
            "version": __version__,
            "engine": {
                "state": self.engine_state,
                "error": self.engine_error,
                "version": self.rclone_version,
            },
            "online": self.online,
            "mountRoot": str(self.mount_root()),
            "localRoot": str(self.local_root()),
            "cloudRoot": str(self.cloud_root()),
            "settings": {k: self.cfg[k] for k in config.SETTABLE},
            "drives": drives,
            "summary": {
                "drives": len(drives),
                "streaming": streaming,
                "mounted": mounted,
                "folders": folder_count,
                "syncing": syncing,
                "waitingNetwork": waiting_network,
                "localChanges": local_changes,
                "attention": attention,
                "uploads": uploads,
            },
            "transfers": self.transfers,
            "recent": self.recent,
            "auth": self.auth,
            "paths": {
                "log": str(paths.daemon_log()),
                "rcloneLog": str(paths.rclone_log()),
                "filters": str(paths.filters_file()),
                "config": str(paths.config_file()),
                "backups": str(paths.backup_root()),
            },
            "backupFiles": self.backup_files,
            # The never-synced patterns in filters.txt, and how many other rules it has
            "filters": {
                "excludes": filters.excludes_of(self._global_filters),
                "otherRules": filters.other_rules(self._global_filters),
            },
        }

    def _state_line(self) -> str:
        return json.dumps(
            {"type": "state", "data": self.build_state()}, separators=(",", ":")
        )

    async def _broadcaster(self) -> None:
        while not self._stop.is_set():
            await self._dirty.wait()
            await asyncio.sleep(0.08)  # coalesce bursts of changes into one update
            self._dirty.clear()
            if not self.clients:
                continue
            line = self._state_line()
            if line == self._last_state_line:
                continue
            self._last_state_line = line
            for c in list(self.clients):
                c.send_line(line)
