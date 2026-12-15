"""Ask Google Drive or Dropbox whether anything changed since a cursor, without rclone.

rclone offers no change feed (no rc command, no backend command), so this calls the providers'
own change APIs with the remote's OAuth client and token from rclone.conf: on Dropbox a cursor
for one folder and everything under it, on Drive a page token for the whole account, read for
one folder with the IDs listed under it (folder_ids). rclone.conf
is only ever read, and only for the client and the refresh token: the access token used is
this module's own, kept in memory and refreshed when it expires (about hourly). No error raised
here carries a token, a secret or anything the cloud answered, and nothing here logs.
"""

import configparser
import hashlib
import http.client
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import partial
from typing import Any

# For each socket operation, not the whole call, which may also refresh the token and, on
# Dropbox, first ask whose space it is: several times that. guacd's own wait
# (probing.CLOUD_TIMEOUT) bounds the whole; this keeps a call given up on from holding its
# thread for long
HTTP_TIMEOUT = 8.0
# A remote with any other option (team_drive, root_folder_id, another scope, root namespace,
# ...) may see the cloud differently from the one feed asked here: it keeps its timed full
# checks. scope = drive is rclone's default, and what guac writes for every Drive it adds
_PLAIN_KEYS = {"type", "client_id", "client_secret", "token"}
_PLAIN_VALUES = {("drive", "scope"): "drive"}
_TOKEN_URLS = {
    "drive": "https://oauth2.googleapis.com/token",
    "dropbox": "https://api.dropboxapi.com/oauth2/token",
}
KINDS = frozenset(_TOKEN_URLS)  # the rclone remote types asked here
_DRIVE = "https://www.googleapis.com/drive/v3/changes"
_FILES = "https://www.googleapis.com/drive/v3/files"
_FOLDER = "application/vnd.google-apps.folder"
_SHORTCUT = "application/vnd.google-apps.shortcut"
MAX_IDS = 200_000  # a folder with more items keeps the account-wide rule
_GROUP = 50  # folders listed in one question, as rclone's --fast-list asks
_CHANGE_PAGES = (
    10  # of 1000 changes: more since a folder's cursor count as a change to it
)
_DROPBOX = "https://api.dropboxapi.com/2/files/list_folder/"
_DROPBOX_ACCOUNT = "https://api.dropboxapi.com/2/users/get_current_account"
_GET: Any = object()  # a call with no body
# (url, body=_GET) -> the cloud's answer, asked with the access token
Ask = Callable[..., dict[str, Any]]
# Every change the account can see, wherever it is: a shortcut's target may be elsewhere
_DRIVE_SCOPE = {
    "includeItemsFromAllDrives": "true",
    "supportsAllDrives": "true",
    "restrictToMyDrive": "false",
    "includeRemoved": "true",
}
_EARLY = 60.0  # an access token this close to expiring is refreshed first


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """The bearer token would go along to wherever a redirect points: any 3xx is an error."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirects)


class CloudError(Exception):
    """The cloud couldn't say. The message is only a status or a kind of failure."""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status  # the HTTP status the cloud refused with, if it did


@dataclass(frozen=True)
class FolderIds:
    """A Drive folder as listed, to tell its changes from the rest of the account's."""

    inside: frozenset[str]  # the folder itself and every item under it
    above: frozenset[str]  # the folders its path goes through, but My Drive itself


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
        self._access = ""  # never rclone's: refreshed here, kept for this sign-in
        self._expires = 0.0
        # Dropbox, per sign-in: whether paths name the user's own space (asked once)
        self._home: dict[str, bool] = {}

    def supported(self) -> bool:
        with self._lock:
            self._reload()
            conf = self._conf
            return conf is not None and self._home.get(conf["ident"]) is not False

    def take(self, path: str) -> str:
        """A cursor for the cloud as it is now: on Dropbox for path and below, on Drive for
        the whole account."""
        kind, ask, ident = self._session()
        if kind == "dropbox":
            ans = ask(
                _DROPBOX + "get_latest_cursor",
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
            cursor = ask(f"{_DRIVE}/startPageToken?{query}").get("startPageToken")
        if not isinstance(cursor, str) or not cursor:
            raise CloudError("no cursor in the answer")
        return f"{ident}:{cursor}"

    def probe(self, cursor: str, folder: FolderIds | None = None) -> str | None:
        """The cursor to keep if nothing changed since cursor, None if something did: on
        Drive, given the folder's IDs as listed after cursor was taken, in that folder only.
        CloudError when the cloud can't tell, for whatever reason."""
        kind, ask, ident = self._session()
        own, _, value = cursor.partition(":")
        if own != ident:
            # Signed in again, perhaps as someone else: this cursor says nothing about it
            raise CloudError("the account changed")
        if kind == "dropbox":
            new = _dropbox_since(ask, value)
        elif folder is None:
            new = _drive_since(ask, value)
        else:
            new = _drive_since_in(ask, value, folder)
        return None if new is None else f"{ident}:{new}"

    def folder_ids(self, path: str, give_up: Callable[[], bool]) -> FolderIds | None:
        """The Drive folder at path as rclone sees it, listed in full. None where its IDs
        would not tell its changes apart: My Drive itself, a path rclone may resolve otherwise
        (a name not unique, a shortcut), a shortcut inside (rclone follows it, and its
        target's changes carry the target's ID), or too many items. give_up() is asked
        between pages: True ends it with CloudError."""
        kind, ask, _ = self._session()
        if kind != "drive":
            raise CloudError("not a Drive")
        return _drive_folder(ask, path, give_up)

    def _session(self) -> tuple[str, Ask, str]:
        """The remote's type, how to ask it, and who it signs in as."""
        kind, bearer, ident = self._token()
        ask = partial(self._ask, bearer)
        if kind == "dropbox":
            self._check_home(ask, ident)
        return kind, ask, ident

    def _check_home(self, ask: Ask, ident: str) -> None:
        """Paths sent here name the user's own Dropbox. In a team space rclone works from the
        team's root instead, where the same path can be another folder: no feed then. Asked
        once per sign-in; a failure says nothing yet, and the check runs in full."""
        with self._lock:
            home = self._home.get(ident)
        if home is None:
            root = ask(_DROPBOX_ACCOUNT, None).get("root_info")
            if not isinstance(root, dict) or not root.get("root_namespace_id"):
                raise CloudError("unexpected answer")
            home = root["root_namespace_id"] == root.get("home_namespace_id")
            with self._lock:
                self._home[ident] = home
        if not home:
            raise CloudError("a Dropbox team space")

    def _ask(self, bearer: str, url: str, body: Any = _GET) -> dict[str, Any]:
        """One call, body sent as JSON in a POST (None as null, as Dropbox wants for no
        arguments). An access token the cloud refuses isn't used again."""
        headers = {"Authorization": f"Bearer {bearer}"}
        data = None
        if body is not _GET:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        try:
            return _request(urllib.request.Request(url, data=data, headers=headers))
        except CloudError as e:
            if e.status == 401:
                self._forget_access(bearer)
            raise

    def _token(self) -> tuple[str, str, str]:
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
        old = self._conf
        self._conf = _read_remote(self.conf_path, self.remote) if sig else None
        if not (old and self._conf and old["ident"] == self._conf["ident"]):
            self._access, self._expires = "", 0.0  # signed in anew, or not at all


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
        any(
            k not in _PLAIN_KEYS and _PLAIN_VALUES.get((kind, k)) != v
            for k, v in section.items()
        )
        or kind not in _TOKEN_URLS
        or _set_from_environment(remote, kind)
        or not isinstance(token, dict)
    ):
        return None
    client_id, secret = section.get("client_id", ""), section.get("client_secret", "")
    refresh = token.get("refresh_token")
    if not (client_id and secret and isinstance(refresh, str) and refresh):
        return None
    ident = hashlib.sha256(f"{kind}\0{client_id}\0{refresh}".encode()).hexdigest()
    return {
        "type": kind,
        "client_id": client_id,
        "client_secret": secret,
        "refresh_token": refresh,
        "ident": ident[:16],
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


def _dropbox_since(ask: Ask, cursor: str) -> str | None:
    ans = ask(_DROPBOX + "continue", {"cursor": cursor})
    entries, new = ans.get("entries"), ans.get("cursor")
    if not isinstance(entries, list):
        raise CloudError("unexpected answer")
    if entries:
        return None
    if ans.get("has_more") is not False or not isinstance(new, str) or not new:
        raise CloudError("unexpected answer")
    return new


def _drive_since(ask: Ask, token: str) -> str | None:
    query = urllib.parse.urlencode(
        {
            "pageToken": token,
            "pageSize": "1",
            "fields": "newStartPageToken,changes(fileId)",
            **_DRIVE_SCOPE,
        }
    )
    ans = ask(f"{_DRIVE}?{query}")
    changes, new = ans.get("changes", []), ans.get("newStartPageToken")
    if not isinstance(changes, list):
        raise CloudError("unexpected answer")
    if changes:
        return None
    if not isinstance(new, str) or not new:
        raise CloudError("unexpected answer")  # an empty page with more to come
    return new


def _drive_since_in(ask: Ask, token: str, folder: FolderIds) -> str | None:
    """Drive's changes since token, as _drive_since, but only those to folder count."""
    query = {
        "pageToken": token,
        "pageSize": "1000",
        "fields": "nextPageToken,newStartPageToken,"
        "changes(changeType,fileId,removed,file(parents))",
        **_DRIVE_SCOPE,
    }
    for _ in range(_CHANGE_PAGES):
        ans = ask(f"{_DRIVE}?{urllib.parse.urlencode(query)}")
        changes = ans.get("changes")
        if not isinstance(changes, list):
            raise CloudError("unexpected answer")
        if any(_touches(c, folder) for c in changes):
            return None
        new, more = ans.get("newStartPageToken"), ans.get("nextPageToken")
        if isinstance(new, str) and new:
            return new
        if not isinstance(more, str) or not more:
            raise CloudError("unexpected answer")
        query["pageToken"] = more
    return None  # too many to read: as good as one in the folder


def _touches(change: Any, folder: FolderIds) -> bool:
    """Whether a change may be to folder: an item in it as listed, or one now in a folder
    in it. Anything new under it is either, through its topmost new folder. Anything that
    left it before it was listed, the sync after listed gone. A change it can't read counts."""
    if not isinstance(change, dict) or change.get("changeType") != "file":
        return True
    fid, removed = change.get("fileId"), change.get("removed")
    if not isinstance(fid, str) or fid in folder.inside or fid in folder.above:
        return True
    if removed is True:
        return False  # gone, or no longer shared: what it was, only its ID says
    file = change.get("file")
    parents = file.get("parents") if isinstance(file, dict) else None
    if removed is not False or not isinstance(parents, list) or not parents:
        return True
    return not folder.inside.isdisjoint(parents)


def _drive_folder(ask: Ask, path: str, give_up: Callable[[], bool]) -> FolderIds | None:
    """folder_ids: the path walked down from My Drive, then everything under it, a level at
    a time, as rclone lists with --fast-list."""
    path_ids: list[str] = []  # each folder of the path, from the top
    parent = "root"
    for name in path.split("/") if path else []:
        found = [
            item
            for item in _drive_list(
                ask, f"'{parent}' in parents and name = '{_quoted(name)}'", give_up
            )
            if item.get("name") == name
        ]
        if len(found) != 1 or found[0].get("mimeType") != _FOLDER:
            return None
        parent = found[0]["id"]
        path_ids.append(parent)
    if not path_ids:
        return None  # My Drive itself: every change in it is under it
    inside, todo = {parent}, [parent]
    while todo:
        group, todo = todo[:_GROUP], todo[_GROUP:]
        q = " or ".join(f"'{i}' in parents" for i in group)
        items = list(_drive_list(ask, f"({q})", give_up))
        if not items and len(group) > 1:
            # Drive sometimes answers "a in parents or b in parents" with nothing (rclone
            # #3114, #4289): only a folder asked alone is believed empty
            items = [
                i
                for one in group
                for i in _drive_list(ask, f"'{one}' in parents", give_up)
            ]
        for item in items:
            # A resource key: an old link-shared item, listed only with it, as rclone does
            if item.get("mimeType") == _SHORTCUT or item.get("resourceKey"):
                return None
            inside.add(item["id"])
            if item.get("mimeType") == _FOLDER:
                todo.append(item["id"])
        if len(inside) > MAX_IDS:
            return None
    return FolderIds(frozenset(inside), frozenset(path_ids[:-1]))


def _drive_list(
    ask: Ask, q: str, give_up: Callable[[], bool]
) -> Iterator[dict[str, Any]]:
    """Every item files.list finds for q, as rclone lists: none in the bin."""
    query = {
        "q": f"{q} and trashed = false",
        "pageSize": "1000",
        "fields": "nextPageToken,incompleteSearch,files(id,name,mimeType,resourceKey)",
        "supportsAllDrives": "true",
        "includeItemsFromAllDrives": "true",
    }
    while True:
        if give_up():
            raise CloudError("given up")
        ans = ask(f"{_FILES}?{urllib.parse.urlencode(query)}")
        files, more = ans.get("files"), ans.get("nextPageToken")
        if not isinstance(files, list) or ans.get("incompleteSearch"):
            raise CloudError("unexpected answer")
        for item in files:
            if not (isinstance(item, dict) and isinstance(item.get("id"), str)):
                raise CloudError("unexpected answer")
            yield item
        if not more:
            return
        if not isinstance(more, str):
            raise CloudError("unexpected answer")
        query["pageToken"] = more


def _quoted(name: str) -> str:
    """name inside '' in a Drive query."""
    return name.replace("\\", "\\\\").replace("'", "\\'")


def _request(req: urllib.request.Request) -> dict[str, Any]:
    try:
        with _OPENER.open(req, timeout=HTTP_TIMEOUT) as resp:
            raw = resp.read(1 << 20)
    except urllib.error.HTTPError as e:
        e.close()
        raise CloudError(f"HTTP {e.code}", e.code) from None
    # A URLError is an OSError; an answer cut short, or garbled, an HTTPException
    except (OSError, http.client.HTTPException) as e:
        reason = getattr(e, "reason", e)
        raise CloudError(f"no answer ({type(reason).__name__})") from None
    try:
        ans = json.loads(raw)
    except ValueError:
        raise CloudError("unexpected answer") from None
    if not isinstance(ans, dict):
        raise CloudError("unexpected answer")
    return ans
