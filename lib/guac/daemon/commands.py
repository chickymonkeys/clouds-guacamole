"""The client protocol: general and streaming commands."""

import asyncio
import json
import logging
import os
import re
import shutil
import socket
import struct
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import __version__, config, paths, util
from ..rc import RcError
from .common import _SYSTEM_DIRS, RECENT_FRESH, Client, Drive, Folder, UserError
from .core import DaemonCore
from .fsops import _kernel_path, _remove_empty_dir

if TYPE_CHECKING:
    from . import Daemon

log = logging.getLogger("guac")


class CommandsMixin(DaemonCore):
    # ------------------------------------------------------------------ client protocol

    async def _handle_client(
        self: "Daemon", reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        sock = writer.get_extra_info("socket")
        try:
            creds = sock.getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
            )
            _, uid, _ = struct.unpack("3i", creds)
            if uid != os.getuid():
                writer.close()
                return
        except OSError:
            writer.close()
            return
        client = Client(writer)
        self.clients.add(client)
        client.send_line(self._state_line())
        try:
            while True:
                try:
                    line = await reader.readline()
                except (ValueError, asyncio.LimitOverrunError, ConnectionError):
                    break
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if isinstance(msg, dict):
                    self._spawn(self._dispatch(client, msg))
        finally:
            self.clients.discard(client)
            writer.close()

    async def _dispatch(self, client: Client, msg: dict[str, Any]) -> None:
        mid = msg.get("id")
        cmd = str(msg.get("cmd", ""))
        args = msg.get("args") if isinstance(msg.get("args"), dict) else {}
        handler = (
            getattr(self, "cmd_" + cmd.replace("-", "_"), None)
            if re.fullmatch(r"[a-z_-]+", cmd)
            else None
        )
        if handler is None:
            client.send(
                {
                    "type": "reply",
                    "id": mid,
                    "ok": False,
                    "error": f"Unknown command: {cmd}",
                }
            )
            return
        try:
            result = await handler(args) or {}
            reply = {
                "type": "reply",
                "id": mid,
                "ok": True,
                "data": result,
                "message": result.get("message", ""),
            }
        except UserError as e:
            reply = {
                "type": "reply",
                "id": mid,
                "ok": False,
                "error": str(e),
                "code": e.code,
            }
        except RcError as e:
            reply = {
                "type": "reply",
                "id": mid,
                "ok": False,
                "error": util.clean_error(str(e)),
            }
        except (KeyError, TypeError, ValueError) as e:
            reply = {
                "type": "reply",
                "id": mid,
                "ok": False,
                "error": f"Bad request: {e}",
            }
        except Exception as e:
            log.exception("command %s failed", cmd)
            reply = {
                "type": "reply",
                "id": mid,
                "ok": False,
                "error": f"Internal error: {e}",
            }
        client.send(reply)
        self.mark()

    def _need_engine(self) -> None:
        if self.engine_state != "running":
            raise UserError(
                self.engine_error or "rclone is starting, try again in a moment"
            )

    def _drive(self, args: dict[str, Any]) -> Drive:
        name = str(args.get("remote", ""))
        if name not in self.remotes or name not in self.drives:
            raise UserError(f"No drive named '{name}'")
        return self.drives[name]

    def _folder(self, args: dict[str, Any]) -> Folder:
        f = self.folders.get(str(args.get("id", "")))
        if f is None:
            raise UserError("That folder is no longer kept local")
        return f

    # --- general

    async def cmd_ping(self, args: dict[str, Any]) -> dict[str, Any]:
        return {"pong": True, "version": __version__}

    async def cmd_state(self: "Daemon", args: dict[str, Any]) -> dict[str, Any]:
        return {"state": self.build_state()}

    async def cmd_touch(self: "Daemon", args: dict[str, Any]) -> dict[str, Any]:
        """The panel opened: freshen cheap things now, stale quotas in the background."""
        self._looked_at = time.monotonic()
        self._tick_now.set()
        now = time.time()
        if now - self._recent_at > RECENT_FRESH:
            # Scan every source now: those scanned in the last few seconds are left out
            self._recent_at = 0.0
        self._backups_stale = True
        for name in self.remotes:
            q = self.st["quota"].get(name)
            if q and now - q.get("at", 0) > 10 * 60 and not q.get("unsupported"):
                q["at"] = 0
        return {}

    async def cmd_shutdown(self, args: dict[str, Any]) -> dict[str, Any]:
        asyncio.get_running_loop().call_later(0.2, self._stop.set)
        return {"message": "Stopping"}

    async def cmd_restart_engine(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.engine and self.engine.returncode is None:
            self.engine.terminate()
        return {"message": "Restarting rclone"}

    async def cmd_log(self, args: dict[str, Any]) -> dict[str, Any]:
        lines = max(10, min(500, int(args.get("lines", 80))))
        source = str(args.get("source") or "rclone")
        if source not in ("rclone", "daemon"):
            raise UserError("The log source is rclone or daemon")
        path = paths.rclone_log() if source == "rclone" else paths.daemon_log()
        tail = await asyncio.get_running_loop().run_in_executor(
            self.rc_pool, util.tail_lines, path, lines
        )
        return {"lines": tail, "path": str(path)}

    async def cmd_set_setting(self: "Daemon", args: dict[str, Any]) -> dict[str, Any]:
        key = str(args.get("key", ""))
        if key not in config.SETTABLE:
            raise UserError(f"Unknown setting '{key}'")
        try:
            value = config.coerce(key, args.get("value"))
        except ValueError as e:
            raise UserError(str(e))
        if key in ("mount_root", "local_root"):
            root = paths.expand(value)
            if str(root) in ("/", str(Path.home())) or any(
                paths.is_within(root, Path(s)) for s in _SYSTEM_DIRS
            ):
                raise UserError("Pick a dedicated folder for that")
            other_key = "local_root" if key == "mount_root" else "mount_root"
            if paths.overlaps(root, paths.expand(self.cfg[other_key])):
                raise UserError(
                    "The stream and sync folders must be separate (neither inside the other)"
                )
            if key == "mount_root":
                for f in self.folders.values():
                    if paths.overlaps(Path(f.local), root):
                        raise UserError(
                            f"{f.local} (kept local) can't be inside the streaming folder"
                        )
        was_offline = self.cfg["work_offline"]
        old_local = str(self.local_root())
        old_points = {
            name: str(self.desired_mount_point(name))
            for name, d in self.drives.items()
            if d.mount_state != "mounted"
        }
        self.cfg[key] = value
        self.save_cfg()
        message = "Saved"
        if key == "mount_root":
            # Mounted drives move (and leave nothing behind); unmounted ones only leave their
            # empty folder at the old location
            for name, old in old_points.items():
                if old != str(self.desired_mount_point(name)):
                    try:
                        await self.fs(_remove_empty_dir, old, timeout=5)
                    except asyncio.TimeoutError:
                        pass
            for name in self.drives:
                self._spawn(self.reconcile_drive(name, force=True))
        elif key == "local_root":
            # Folders already kept stay where they are; an empty old root goes
            if old_local != str(self.local_root()):
                try:
                    await self.fs(_remove_empty_dir, old_local, timeout=5)
                except asyncio.TimeoutError:
                    pass
            await self._ensure_local_root()
        elif key == "sync_interval_min":
            for f in self.folders.values():
                if f.initialized:
                    f.next_due = min(f.next_due, f.last_sync + value * 60)
        elif key.startswith("cache_"):
            message = "Saved; applies the next time each drive is mounted"
        elif key == "work_offline":
            message = self._work_offline_changed(was_offline)
        self.mark()
        return {"message": message}

    # --- streaming

    def _need_online(self) -> None:
        if self.cfg["work_offline"]:
            raise UserError(
                "Working offline; nothing connects until you go back online"
            )

    async def cmd_stream(self: "Daemon", args: dict[str, Any]) -> dict[str, Any]:
        self._need_engine()
        d = self._drive(args)
        on = bool(args.get("on", True))
        if on:
            self._need_online()
        rc = self.remote_cfg(d.name)
        rc["stream"] = on
        self.save_cfg()
        if not on and d.mount_state == "mounted":
            async with d.lock:
                try:
                    await self._unmount(d, force=bool(args.get("force")))
                except UserError:
                    rc["stream"] = True
                    self.save_cfg()
                    raise
            return {"message": f"Stopped streaming {d.name}"}
        if on:
            d.retry_at, d.backoff = 0, 0
        await self.reconcile_drive(d.name, force=True, wait=True)
        if on and d.mount_state != "mounted":
            raise UserError(d.error or f"Could not mount {d.name}", code=d.error_kind)
        return {
            "message": f"Streaming {d.name} at {d.mount_point}"
            if on
            else f"{d.name} is not streaming"
        }

    async def cmd_stream_all(self: "Daemon", args: dict[str, Any]) -> dict[str, Any]:
        self._need_engine()
        on = bool(args.get("on", True))
        if on:
            self._need_online()
        names = list(self.remotes)
        for name in names:
            self.remote_cfg(name)["stream"] = on
            if on:
                self.drives[name].retry_at = 0
        self.save_cfg()
        results = await asyncio.gather(
            *(
                self.cmd_stream({"remote": n, "on": on, "force": args.get("force")})
                for n in names
            ),
            return_exceptions=True,
        )
        failed = [
            f"{n}: {r}" for n, r in zip(names, results) if isinstance(r, Exception)
        ]
        if failed:
            raise UserError("; ".join(failed))
        return {
            "message": (
                "Streaming all drives" if on else "Stopped streaming all drives"
            )
        }

    async def cmd_retry(self: "Daemon", args: dict[str, Any]) -> dict[str, Any]:
        d = self._drive(args)
        d.retry_at, d.backoff = 0, 0
        if d.mount_state in ("error", "waiting"):
            d.mount_state = "off"
        await self.reconcile_drive(d.name, force=True, wait=True)
        return {"message": d.error or f"{d.name}: {d.mount_state}"}

    async def cmd_unmount_anyway(
        self: "Daemon", args: dict[str, Any]
    ) -> dict[str, Any]:
        """For a drive held up on its way offline by open files, or by uploads with no network
        to finish on. Its own switch stays on, so it comes back with the others, and rclone
        keeps what didn't upload and sends it from the cache the next time it mounts."""
        self._need_engine()
        d = self._drive(args)
        if not self.cfg["work_offline"]:
            raise UserError(f"{d.name} isn't on its way offline")
        async with d.lock:
            if d.mount_state == "mounted":
                await self._unmount(d, force=True)
        return {"message": f"Disconnected {d.name}"}

    async def cmd_takeover(self: "Daemon", args: dict[str, Any]) -> dict[str, Any]:
        self._need_engine()
        self._need_online()
        d = self._drive(args)
        mp = await self.fs(
            _kernel_path, str(self.desired_mount_point(d.name)), timeout=5
        )
        fusermount = shutil.which("fusermount3") or shutil.which("fusermount")
        if fusermount:
            proc = await asyncio.create_subprocess_exec(
                fusermount,
                "-u",
                mp,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            await asyncio.wait_for(proc.communicate(), 15)
            if proc.returncode != 0:
                await self._lazy_unmount(mp)
        d.mount_state, d.retry_at = "off", 0
        self.remote_cfg(d.name)["stream"] = True
        self.save_cfg()
        await self.reconcile_drive(d.name, force=True, wait=True)
        if d.mount_state != "mounted":
            raise UserError(d.error or "Could not take over the mount")
        return {"message": f"{d.name} is now streamed by Guacamole"}

    async def cmd_set_drive(self: "Daemon", args: dict[str, Any]) -> dict[str, Any]:
        d = self._drive(args)
        rc = self.remote_cfg(d.name)
        if "label" in args:
            label = str(args.get("label") or "").strip()
            rc["label"] = label if label and label != d.name else None
        if "mount_path" in args:
            raw = str(args.get("mount_path") or "").strip()
            if raw:
                mp = paths.expand(raw)
                if str(mp) in ("/", str(Path.home())) or any(
                    paths.is_within(mp, Path(s)) for s in _SYSTEM_DIRS
                ):
                    raise UserError("Pick a dedicated empty folder to mount into")
                for f in self.folders.values():
                    if paths.overlaps(Path(f.local), mp):
                        raise UserError(
                            f"{f.local} (kept local) can't overlap a mount folder"
                        )
                for other in self.drives:
                    if other != d.name and paths.overlaps(
                        self.desired_mount_point(other), mp
                    ):
                        raise UserError(f"That overlaps where {other} is mounted")
                rc["mount_path"] = None if mp == self.mount_root() / d.name else raw
            else:
                rc["mount_path"] = None
        self.save_cfg()
        if d.mount_state == "mounted" and d.mount_point != str(
            self.desired_mount_point(d.name)
        ):
            async with d.lock:
                await self._unmount(d, force=False)
            await self.reconcile_drive(d.name, force=True)
        self.mark()
        return {"message": "Saved"}
