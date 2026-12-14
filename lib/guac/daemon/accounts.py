"""Commands for adding, reconnecting and removing accounts."""

import asyncio
import logging
import os
import re
import signal
import subprocess
from typing import TYPE_CHECKING, Any

from .. import config, paths, providers, util
from ..rc import RcError
from .common import (
    UserError,
    _resolve_onedrive,
    _resolve_pcloud_host,
    clean_remote_name,
)
from .core import DaemonCore

if TYPE_CHECKING:
    from . import Daemon

log = logging.getLogger("guac")


class AccountsMixin(DaemonCore):
    # --- accounts

    async def cmd_client_guide(self: "Daemon", args: dict[str, Any]) -> dict[str, Any]:
        """Steps to create an own OAuth client, by provider id or by an existing drive's name."""
        rtype = str(args.get("provider") or "")
        if args.get("remote"):
            rtype = self.remotes[self._drive(args).name]["type"]
        guide = providers.client_guide(rtype)
        if guide is None:
            raise UserError("rclone has no own-client setup for this kind of drive")
        return {"guide": guide}

    async def cmd_dismiss_hint(self: "Daemon", args: dict[str, Any]) -> dict[str, Any]:
        d = self._drive(args)
        code = str(args.get("code") or "")
        if not any(
            w["code"] == code and w.get("dismissible")
            for w in self.remotes[d.name]["warnings"]
        ):
            raise UserError("That suggestion can't be hidden")
        rc = self.remote_cfg(d.name)
        rc["hidden_hints"] = sorted(set(rc.get("hidden_hints") or []) | {code})
        self.save_cfg()
        self.mark()
        return {}

    async def _authorize(self, rtype: str, client_id: str, client_secret: str) -> str:
        if not self.rclone_bin:
            raise UserError("rclone is not installed")
        env = os.environ.copy()
        # The environment is private to this user; argv would be visible to everyone
        if client_id:
            env[f"RCLONE_{rtype.upper()}_CLIENT_ID"] = client_id
        if client_secret:
            env[f"RCLONE_{rtype.upper()}_CLIENT_SECRET"] = client_secret
        proc = await asyncio.create_subprocess_exec(
            self.rclone_bin,
            "authorize",
            rtype,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            preexec_fn=util.die_with_parent(),
        )
        self._auth_proc = proc
        out, err = proc.stdout, proc.stderr
        assert out is not None and err is not None  # both are pipes
        stdout = bytearray()
        stderr_tail: list[str] = []

        async def read_out() -> None:
            while True:
                chunk = await out.read(65536)
                if not chunk:
                    return
                if len(stdout) < 1 << 20:
                    stdout.extend(chunk)

        async def read_err() -> None:
            while True:
                line = await err.readline()
                if not line:
                    return
                text = line.decode(errors="replace").strip()
                m = re.search(r"https?://127\.0\.0\.1:\d+/auth\S*", text)
                if m:
                    self.auth["url"] = m.group(0)
                    self.mark()
                stderr_tail.append(text)
                del stderr_tail[:-20]

        try:
            await asyncio.wait_for(
                asyncio.gather(read_out(), read_err(), proc.wait()), timeout=300
            )
        except asyncio.TimeoutError:
            proc.kill()
            raise UserError("Sign-in timed out. Please try again.")
        finally:
            self._auth_proc = None
        if proc.returncode != 0:
            msg = util.redact(util.clean_error("\n".join(stderr_tail)), [client_secret])
            if proc.returncode in (-signal.SIGTERM, -signal.SIGKILL):
                raise UserError("Sign-in cancelled")
            raise UserError(
                f"Sign-in failed: {msg or 'rclone authorize exited with an error'}"
            )
        m = re.search(
            r"\{[\s\S]*\"access_token\"[\s\S]*\}", stdout.decode(errors="replace")
        )
        if not m:
            raise UserError("The browser sign-in did not return a token")
        return m.group(0).strip()

    async def _token_extras(self, rtype: str, token: str) -> dict[str, str]:
        """Settings rclone authorize can't hand back with the token."""
        if rtype == "pcloud":
            # US and EU accounts live on different API hosts; ask pCloud which one this is
            host = await asyncio.get_running_loop().run_in_executor(
                self.rc_pool, _resolve_pcloud_host, token
            )
            if host:
                return {"hostname": host}
        return {}

    def _begin_auth(self, remote: str) -> None:
        if self.auth.get("busy"):
            raise UserError("Another sign-in is already in progress")
        self.auth = {
            "busy": True,
            "waiting": True,
            "url": "",
            "error": "",
            "success": "",
            "remote": remote,
        }
        self.mark()

    def _end_auth(self, error: str = "", success: str = "") -> None:
        self.auth = {
            "busy": False,
            "waiting": False,
            "url": "",
            "error": error,
            "success": success,
            "remote": self.auth.get("remote", ""),
        }
        self.mark()

    async def cmd_cancel_auth(self, args: dict[str, Any]) -> dict[str, Any]:
        if self._auth_proc and self._auth_proc.returncode is None:
            self._auth_proc.terminate()
        return {"message": "Cancelled"}

    async def cmd_dismiss_auth(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self.auth.get("busy"):
            self.auth = {
                "busy": False,
                "waiting": False,
                "url": "",
                "error": "",
                "success": "",
                "remote": "",
            }
        return {}

    def _register_new_remote(self, name: str, stream: bool, mount_path: str) -> None:
        entry = config.normalize_remote(
            {"stream": stream, "mount_path": mount_path or None}
        )
        if (
            entry["mount_path"]
            and paths.expand(entry["mount_path"]) == self.mount_root() / name
        ):
            entry["mount_path"] = None
        self.cfg["remotes"][name] = entry
        self.save_cfg()

    async def cmd_add_oauth(self: "Daemon", args: dict[str, Any]) -> dict[str, Any]:
        self._need_engine()
        provider_id = str(args.get("provider", ""))
        meta = providers.PROVIDERS.get(provider_id)
        if not meta or meta["auth"] != "oauth":
            raise UserError("That provider doesn't use browser sign-in")
        name = clean_remote_name(args.get("name") or meta["name"].replace(" ", ""))
        if name in self.remotes:
            raise UserError(f"A drive named '{name}' already exists")
        client_id = str(args.get("client_id") or "").strip()
        client_secret = str(args.get("client_secret") or "").strip()
        rtype = meta["rclone_type"]
        if client_id or client_secret:
            if rtype not in providers.CLIENT_GUIDES:
                raise UserError("rclone has no own-client setup for this kind of drive")
            problem = providers.check_client(rtype, client_id, client_secret)
            if problem:
                raise UserError(problem, code="bad_client")
        self._begin_auth(name)
        try:
            token = await self._authorize(rtype, client_id, client_secret)
            params: dict[str, Any] = {"token": token, "config_refresh_token": "false"}
            params.update(await self._token_extras(rtype, token))
            if client_id:
                params["client_id"] = client_id
            if client_secret:
                params["client_secret"] = client_secret
            if rtype == "drive":
                params["scope"] = "drive"
            if rtype == "onedrive":
                drive_id, drive_type = await asyncio.get_running_loop().run_in_executor(
                    self.rc_pool, _resolve_onedrive, token
                )
                if drive_id:
                    params["drive_id"], params["drive_type"] = (
                        drive_id,
                        drive_type or "personal",
                    )
            try:
                await self.rc(
                    "config/create",
                    {
                        "name": name,
                        "type": rtype,
                        "parameters": params,
                        "opt": {"nonInteractive": True, "obscure": True},
                    },
                    timeout=60,
                )
            except RcError as e:
                raise UserError(
                    "Could not save the account: "
                    + util.redact(util.clean_error(str(e)), [client_secret, token])
                )
            self._register_new_remote(
                name, bool(args.get("stream", True)), str(args.get("mount_path") or "")
            )
            await self.load_remotes()
            self._spawn(self.reconcile_drive(name, force=True))
            self._end_auth(success=f"Connected {name}")
            return {"remote": name, "message": f"Connected {name}"}
        except UserError as e:
            self._end_auth(error=str(e))
            raise

    async def cmd_add_credentials(
        self: "Daemon", args: dict[str, Any]
    ) -> dict[str, Any]:
        self._need_engine()
        provider_id = str(args.get("provider", ""))
        meta = providers.PROVIDERS.get(provider_id)
        if not meta or meta["auth"] != "credentials":
            raise UserError("That provider doesn't use a login form")
        name = clean_remote_name(args.get("name") or meta["name"].replace(" ", ""))
        if name in self.remotes:
            raise UserError(f"A drive named '{name}' already exists")
        raw = args.get("options")
        opts = raw if isinstance(raw, dict) else {}
        o = {k: str(v).strip() for k, v in opts.items() if v is not None}
        params: dict[str, str] = {}
        rtype = meta["rclone_type"]
        if provider_id in ("nextcloud", "webdav"):
            url = o.get("url", "")
            if not url:
                raise UserError("Server address is required")
            if not url.startswith(("http://", "https://")):
                url = "https://" + url
            if provider_id == "nextcloud":
                if not o.get("user") or not o.get("pass"):
                    raise UserError("Username and app password are required")
                if "/remote.php/" not in url:
                    url = url.rstrip("/") + f"/remote.php/dav/files/{o['user']}"
                params.update(
                    {
                        "url": url,
                        "vendor": "nextcloud",
                        "user": o["user"],
                        "pass": o["pass"],
                    }
                )
            else:
                params["url"] = url
                params["vendor"] = o.get("vendor") or "other"
                for k in ("user", "pass"):
                    if o.get(k):
                        params[k] = o[k]
        elif provider_id == "s3":
            params["provider"] = o.get("provider") or "Other"
            for k in ("endpoint", "access_key_id", "secret_access_key", "region"):
                if o.get(k):
                    params[k] = o[k]
            if not params.get("access_key_id") or not params.get("secret_access_key"):
                raise UserError("Access key and secret are required")
        elif provider_id == "protondrive":
            if not o.get("username") or not o.get("password"):
                raise UserError("Proton email and password are required")
            params.update({"username": o["username"], "password": o["password"]})
            if o.get("2fa"):
                params["2fa"] = o["2fa"]
        secrets = [v for k, v in params.items() if util.is_secret_key(k)]
        self._begin_auth(name)
        self.auth["waiting"] = False
        try:
            try:
                await self.rc(
                    "config/create",
                    {
                        "name": name,
                        "type": rtype,
                        "parameters": params,
                        "opt": {"nonInteractive": True, "obscure": True},
                    },
                    timeout=60,
                )
            except RcError as e:
                raise UserError(
                    "Could not save the account: "
                    + util.redact(util.clean_error(str(e)), secrets)
                )
            try:
                await self.rc(
                    "operations/list",
                    {"fs": f"{name}:", "remote": "", "opt": {"dirsOnly": True}},
                    timeout=30,
                )
            except RcError as e:
                try:
                    await self.rc("config/delete", {"name": name}, timeout=10)
                except RcError:
                    pass
                raise UserError(
                    "Connection failed: "
                    + util.redact(util.clean_error(str(e)), secrets)
                )
            self._register_new_remote(
                name, bool(args.get("stream", True)), str(args.get("mount_path") or "")
            )
            await self.load_remotes()
            self._spawn(self.reconcile_drive(name, force=True))
            self._end_auth(success=f"Connected {name}")
            return {"remote": name, "message": f"Connected {name}"}
        except UserError as e:
            self._end_auth(error=str(e))
            raise

    async def cmd_set_client_id(self: "Daemon", args: dict[str, Any]) -> dict[str, Any]:
        """Re-authorize a drive with the user's own OAuth client (fixes shared-client rate limits)."""
        self._need_engine()
        d = self._drive(args)
        rtype = self.remotes[d.name]["type"]
        if rtype not in providers.CLIENT_GUIDES:
            raise UserError("rclone has no own-client setup for this kind of drive")
        client_id = str(args.get("client_id") or "").strip()
        client_secret = str(args.get("client_secret") or "").strip()
        problem = providers.check_client(rtype, client_id, client_secret)
        if problem:
            raise UserError(problem, code="bad_client")
        self._begin_auth(d.name)
        try:
            token = await self._authorize(rtype, client_id, client_secret)
            try:
                await self.rc(
                    "config/update",
                    {
                        "name": d.name,
                        "parameters": dict(
                            await self._token_extras(rtype, token),
                            client_id=client_id,
                            client_secret=client_secret,
                            token=token,
                        ),
                        "opt": {"nonInteractive": True, "obscure": True},
                    },
                    timeout=60,
                )
                await self.rc("fscache/clear", {}, timeout=10)
            except RcError as e:
                raise UserError(
                    "Could not update the account: "
                    + util.redact(util.clean_error(str(e)), [client_secret, token])
                )
            await self.load_remotes()
            message = f"{d.name} now uses your own client ID"
            if d.mount_state == "mounted":
                try:
                    async with d.lock:
                        await self._unmount(d, force=False)
                    await self.reconcile_drive(d.name, force=True)
                except UserError:
                    message += " (remount it to apply)"
            self._end_auth(success=message)
            return {"message": message}
        except UserError as e:
            self._end_auth(error=str(e))
            raise

    async def cmd_reconnect(self: "Daemon", args: dict[str, Any]) -> dict[str, Any]:
        """Run the browser sign-in again for an existing OAuth drive (expired or revoked token)."""
        self._need_engine()
        d = self._drive(args)
        rtype = self.remotes[d.name]["type"]
        if rtype not in providers.OAUTH_TYPES:
            raise UserError(
                "Reconnect this drive with `rclone config reconnect " + d.name + ":`"
            )
        self._begin_auth(d.name)
        try:
            # Reuses the drive's own client id if it has one
            token = await self._authorize_existing(d.name, rtype)
            try:
                await self.rc(
                    "config/update",
                    {
                        "name": d.name,
                        "parameters": dict(
                            await self._token_extras(rtype, token), token=token
                        ),
                        "opt": {"nonInteractive": True},
                    },
                    timeout=60,
                )
                await self.rc("fscache/clear", {}, timeout=10)
            except RcError as e:
                raise UserError(
                    "Could not update the account: "
                    + util.redact(util.clean_error(str(e)), [token])
                )
            d.retry_at, d.backoff, d.error, d.error_kind = 0, 0, "", ""
            if d.mount_state == "error":
                d.mount_state = "off"
            for f in self.folders.values():
                if f.remote == d.name and f.attention_code == "auth":
                    f.attention = f.attention_code = ""
                    f.retry_at = 0
            await self.load_remotes()
            self._spawn(self.reconcile_drive(d.name, force=True))
            self._end_auth(success=f"Reconnected {d.name}")
            return {"message": f"Reconnected {d.name}"}
        except UserError as e:
            self._end_auth(error=str(e))
            raise

    async def _authorize_existing(self, name: str, rtype: str) -> str:
        try:
            conf = await self.rc("config/get", {"name": name}, timeout=10)
        except RcError:
            conf = {}
        client_id = str(conf.get("client_id", "") or "")
        client_secret = str(conf.get("client_secret", "") or "")
        return await self._authorize(rtype, client_id, client_secret)

    async def cmd_remove_remote(self: "Daemon", args: dict[str, Any]) -> dict[str, Any]:
        self._need_engine()
        d = self._drive(args)
        for f in [f for f in self.folders.values() if f.remote == d.name]:
            await self.cmd_remove_folder({"id": f.id})
        if d.mount_state == "mounted":
            async with d.lock:
                await self._unmount(d, force=bool(args.get("force")))
        try:
            await self.rc("config/delete", {"name": d.name}, timeout=10)
            await self.rc("fscache/clear", {}, timeout=10)
        except RcError as e:
            raise UserError("Could not remove the account: " + util.clean_error(str(e)))
        self.cfg["remotes"].pop(d.name, None)
        self.st["quota"].pop(d.name, None)
        self.save_cfg()
        config.save_state(self.st)
        self.drives.pop(d.name, None)
        await self.load_remotes()
        return {
            "message": f"Removed {d.name}. Local copies of its folders were left in place."
        }
