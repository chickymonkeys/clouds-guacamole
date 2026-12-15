"""Ask Google Drive or Dropbox whether anything changed since a cursor, without rclone.

rclone offers no change feed (no rc command, no backend command), so this calls the providers'
own change APIs with the remote's OAuth client and token from rclone.conf: on Dropbox a cursor
for one folder and everything under it, on Drive a page token for the whole account. rclone.conf
is only ever read: an access token that expired is refreshed in memory. No error raised here
carries a token, a secret or anything the cloud answered, and nothing here logs.
"""

import configparser
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any

# For each socket operation, not the whole call: a refresh and then a call can take twice that.
# guacd's own wait (probing.CLOUD_TIMEOUT) bounds the whole; this frees the thread soon after
HTTP_TIMEOUT = 8.0
# A remote with any other option (team_drive, root_folder_id, scope, root namespace, ...) may
# see the cloud differently from the one feed asked here: it keeps its timed full checks
_PLAIN_KEYS = {"type", "client_id", "client_secret", "token"}
_TOKEN_URLS = {
    "drive": "https://oauth2.googleapis.com/token",
    "dropbox": "https://api.dropboxapi.com/oauth2/token",
}
_DRIVE = "https://www.googleapis.com/drive/v3/changes"
_DROPBOX = "https://api.dropboxapi.com/2/files/list_folder/"
# Every change the account can see, wherever it is: a shortcut's target may be elsewhere
_DRIVE_SCOPE = {
    "includeItemsFromAllDrives": "true",
    "supportsAllDrives": "true",
    "restrictToMyDrive": "false",
    "includeRemoved": "true",
}
# Go's time format, as rclone saves a token's expiry: up to 9 decimals, Z or an offset
_EXPIRY_RE = re.compile(
    r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)$"
)
_EARLY = 60.0  # an access token this close to expiring is refreshed first


class CloudError(Exception):
    """The cloud couldn't say. The message is only a status or a kind of failure."""


class Account:
    """One rclone remote of Google Drive or Dropbox, for change checks. Safe across threads."""

    def __init__(self, conf_path: str, remote: str):
        self.conf_path, self.remote = conf_path, remote
        # Held only briefly: supported() is asked from guacd's event loop
        self._lock = threading.Lock()
        # One refresh at a time, held over the network
        self._refreshing = threading.Lock()
        self._sig: tuple[int, int] | None = None
        self._conf: dict[str, Any] | None = None
        self._access = ""
        self._expires = 0.0

    def supported(self) -> bool:
        with self._lock:
            self._reload()
            return self._conf is not None

    def take(self, path: str) -> str:
        """A cursor for the cloud as it is now: on Dropbox for path and below, on Drive for
        the whole account."""
        kind, bearer, ident = self._session()
        if kind == "dropbox":
            ans = _call(
                _DROPBOX + "get_latest_cursor",
                bearer,
                {
                    "path": f"/{path}" if path else "",
                    "recursive": True,
                    "include_deleted": True,
                    "include_mounted_folders": True,
                },
            )
            cursor = ans.get("cursor")
        else:
            query = urllib.parse.urlencode({"supportsAllDrives": "true"})
            cursor = _call(f"{_DRIVE}/startPageToken?{query}", bearer).get(
                "startPageToken"
            )
        if not isinstance(cursor, str) or not cursor:
            raise CloudError("no cursor in the answer")
        return f"{ident}:{cursor}"

    def probe(self, cursor: str) -> str | None:
        """The cursor to keep if nothing changed since cursor, None if something did.
        CloudError when the cloud can't tell, for whatever reason."""
        kind, bearer, ident = self._session()
        own, _, value = cursor.partition(":")
        if own != ident:
            # Signed in again, perhaps as someone else: this cursor says nothing about it
            raise CloudError("the account changed")
        try:
            if kind == "dropbox":
                new = _dropbox_since(bearer, value)
            else:
                new = _drive_since(bearer, value)
        except CloudError as e:
            if str(e) == "HTTP 401":
                self._forget_access(bearer)
            raise
        return None if new is None else f"{ident}:{new}"

    def _session(self) -> tuple[str, str, str]:
        """The remote's type, a valid access token, and who it signs in as."""
        with self._refreshing:
            with self._lock:
                self._reload()
                conf, access = self._conf, self._access
                if conf is None:
                    raise CloudError("not a remote this can check")
                if access and self._expires - _EARLY > time.time():
                    return conf["type"], access, conf["ident"]
            access, expires = _refresh(conf)
            with self._lock:
                if self._conf is conf:
                    self._access, self._expires = access, expires
            return conf["type"], access, conf["ident"]

    def _forget_access(self, bearer: str) -> None:
        with self._lock:
            if self._access == bearer:
                self._access, self._expires = "", 0.0

    def _reload(self) -> None:
        """Read the remote's section again whenever rclone.conf changed: rclone saves each
        token it refreshes, and signing in again replaces the client or the account."""
        try:
            st = os.stat(self.conf_path)
            sig: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
        except OSError:
            sig = None
        if sig == self._sig:
            return
        self._sig = sig
        self._conf = _read_remote(self.conf_path, self.remote) if sig else None
        self._access = self._conf["access"] if self._conf else ""
        self._expires = self._conf["expires"] if self._conf else 0.0


def _read_remote(path: str, remote: str) -> dict[str, Any] | None:
    """The remote's client and token, if it is a plain Drive or Dropbox remote."""
    parser = configparser.RawConfigParser()  # tokens may hold "%"
    try:
        with open(path, encoding="utf-8") as fh:
            parser.read_file(fh)
        section = dict(parser.items(remote))
        token = json.loads(section.get("token", ""))
    except (OSError, UnicodeError, ValueError, configparser.Error):
        return None  # also an encrypted rclone.conf, which has no sections
    kind = section.get("type", "")
    if (
        set(section) - _PLAIN_KEYS
        or kind not in _TOKEN_URLS
        or _set_from_environment(remote, kind)
        or not isinstance(token, dict)
    ):
        return None
    client_id, secret = section.get("client_id", ""), section.get("client_secret", "")
    refresh = token.get("refresh_token")
    if not (client_id and secret and isinstance(refresh, str) and refresh):
        return None
    access = token.get("access_token")
    return {
        "type": kind,
        "client_id": client_id,
        "client_secret": secret,
        "refresh_token": refresh,
        "access": access if isinstance(access, str) else "",
        "expires": _expiry(token.get("expiry")),
        "ident": hashlib.sha256(f"{kind}\0{client_id}\0{refresh}".encode()).hexdigest()[
            :16
        ],
    }


def _refresh(conf: dict[str, Any]) -> tuple[str, float]:
    """A new access token, and when it expires."""
    body = urllib.parse.urlencode(
        {
            "grant_type": "refresh_token",
            "refresh_token": conf["refresh_token"],
            "client_id": conf["client_id"],
            "client_secret": conf["client_secret"],
        }
    ).encode()
    ans = _request(
        urllib.request.Request(
            _TOKEN_URLS[conf["type"]],
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    )
    access, lifetime = ans.get("access_token"), ans.get("expires_in")
    if not isinstance(access, str) or not access:
        raise CloudError("no access token in the answer")
    lifetime = float(lifetime) if isinstance(lifetime, (int, float)) else 0.0
    return access, time.time() + lifetime


def _set_from_environment(remote: str, kind: str) -> bool:
    """rclone also takes a remote's options from the environment, unseen in rclone.conf."""
    prefixes = (f"RCLONE_CONFIG_{remote.upper()}_", f"RCLONE_{kind.upper()}_")
    return any(name.startswith(prefixes) for name in os.environ)


def _expiry(text: Any) -> float:
    """When an access token expires, from Go's time format; 0 (expired) if unreadable."""
    m = _EXPIRY_RE.match(str(text or ""))
    if not m:
        return 0.0
    fraction = f".{m[2][:6].ljust(6, '0')}" if m[2] else ""
    zone = "+00:00" if m[3] == "Z" else m[3]
    try:
        return datetime.fromisoformat(m[1] + fraction + zone).timestamp()
    except (ValueError, OverflowError):
        return 0.0


def _dropbox_since(bearer: str, cursor: str) -> str | None:
    ans = _call(_DROPBOX + "continue", bearer, {"cursor": cursor})
    entries, new = ans.get("entries"), ans.get("cursor")
    if not isinstance(entries, list):
        raise CloudError("unexpected answer")
    if entries:
        return None
    if ans.get("has_more") is not False or not isinstance(new, str) or not new:
        raise CloudError("unexpected answer")
    return new


def _drive_since(bearer: str, token: str) -> str | None:
    query = urllib.parse.urlencode(
        {
            "pageToken": token,
            "pageSize": "1",
            "fields": "nextPageToken,newStartPageToken,changes(fileId)",
            **_DRIVE_SCOPE,
        }
    )
    ans = _call(f"{_DRIVE}?{query}", bearer)
    changes, new = ans.get("changes", []), ans.get("newStartPageToken")
    if not isinstance(changes, list):
        raise CloudError("unexpected answer")
    if changes:
        return None
    if not isinstance(new, str) or not new:
        raise CloudError("unexpected answer")  # an empty page with more to come
    return new


def _call(url: str, bearer: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {bearer}"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    return _request(urllib.request.Request(url, data=data, headers=headers))


def _request(req: urllib.request.Request) -> dict[str, Any]:
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            raw = resp.read(1 << 20)
    except urllib.error.HTTPError as e:
        e.close()
        raise CloudError(f"HTTP {e.code}") from None
    except (urllib.error.URLError, OSError) as e:
        reason = getattr(e, "reason", e)
        raise CloudError(f"no answer ({type(reason).__name__})") from None
    try:
        ans = json.loads(raw)
    except ValueError:
        raise CloudError("unexpected answer") from None
    if not isinstance(ans, dict):
        raise CloudError("unexpected answer")
    return ans
