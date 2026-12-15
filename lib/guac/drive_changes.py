"""Drive's change feed: where it stands, and what changed since, in the account or in one folder.

The feed is for the whole account: a change anywhere in it (a note in one kept
folder, an app rewriting a file elsewhere every few minutes) would wake every Drive folder.
So a folder is listed as rclone sees it, right after its page token is taken and before the
sync lists it, and the feed read since that token counts only changes that may be to it:

- an item listed (fileId in it), whatever happened to it: edited, moved out, binned, gone;
- an item now in a folder listed: anything new under the folder is that, through its topmost
  new folder;
- a folder of its path renamed, moved or binned: the path now names another folder;
- an item, new or renamed, named like a folder of the path (the folder itself included) and
  beside it, whatever its kind: rclone takes the first of that name Drive answers with.

Anything that left the folder between the token and the listing, the sync after listed gone.
An item that came after the listing, and left before the next probe, reads as no change: what
vouches for it is the daemon's, not this module's. If the sync saw it, it wrote it here, and
that write forgets the cursor (probing, watching): bisync's own writes must stay watched. One
made here, that the sync uploads, marks the folder changed, and that drops the listing.
And the listing is taken to be up to date, as bisync's own is: a folder made just before the
token that files.list didn't show yet would be missed, and what is written into it after read
as no change until the 6-hour full check. No such lag was seen (none in two live checks).
"""

import urllib.parse
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from .cloud_api import Ask, CloudError

_CHANGES = "https://www.googleapis.com/drive/v3/changes"
_FILES = "https://www.googleapis.com/drive/v3/files"
# Every change the account can see, wherever it is: a shortcut's target may be elsewhere
_FEED_SCOPE = {
    "includeItemsFromAllDrives": "true",
    "supportsAllDrives": "true",
    "restrictToMyDrive": "false",
    "includeRemoved": "true",
}
_FOLDER = "application/vnd.google-apps.folder"
_SHORTCUT = "application/vnd.google-apps.shortcut"
_GROUP = 50  # folders listed in one question, as rclone's --fast-list asks
# Pages of 1000 changes: more since a cursor count as a change to the folder
_CHANGE_PAGES = 10
# What a change says: all that tells whether it is to a folder, or only that it is one
_FOLDER_FIELDS = "changes(changeType,fileId,removed,file(name,parents,trashed))"
_ANY_FIELDS = "changes(fileId)"


@dataclass(frozen=True)
class FolderIds:
    """A Drive folder as listed, to tell its changes from the rest of the account's."""

    inside: frozenset[str]  # the folder itself and every item under it
    # The folders its path goes through, but My Drive itself: ID -> name and parents
    above: Mapping[str, tuple[str, frozenset[str]]]
    # Where each folder of the path is, and by what name, the folder itself and its place in
    # My Drive included: (parent ID, name casefolded, as Drive's name = ignores case)
    names: frozenset[tuple[str, str]]


def listed(ask: Ask, path: str, give_up: Callable[[], bool]) -> FolderIds | None:
    """The folder at path as rclone sees it: its path walked down from My Drive, then
    everything under it, a level at a time, as rclone lists with --fast-list. None where its
    IDs would not tell its changes apart: My Drive itself, a path rclone may resolve otherwise
    (a name not unique, a shortcut), a shortcut inside (rclone follows it, and its target's
    changes carry the target's ID), an item listed only with its resource key, as rclone
    lists those. give_up() is asked before each page: True ends it with CloudError, and so
    bounds the listing's size: no count does."""
    levels: list[
        tuple[str, str, frozenset[str]]
    ] = []  # ID, name, parents; the folder last
    parent = "root"
    for name in path.split("/") if path else []:
        found = [
            item
            for item in _list(
                ask,
                f"'{_quoted(parent)}' in parents and name = '{_quoted(name)}'",
                "id,name,mimeType,parents,resourceKey",
                give_up,
            )
            if item.get("name") == name
        ]
        # One folder of that name, and where it is: else rclone may find another
        parents = _ids(found[0].get("parents")) if len(found) == 1 else None
        if not (parents and _plain(found[0], _FOLDER)):
            return None
        parent = found[0]["id"]
        levels.append((parent, name, frozenset(parents)))
    if not levels:
        return None  # My Drive itself: every change in it is under it
    inside, todo, group_size = {parent}, [parent], _GROUP
    while todo:
        group, todo = todo[:group_size], todo[group_size:]
        q = " or ".join(f"'{_quoted(i)}' in parents" for i in group)
        fields = "id,mimeType,resourceKey"
        items = list(_list(ask, f"({q})", fields, give_up))
        if not items and len(group) > 1:
            # Drive sometimes answers "a in parents or b in parents" with nothing (rclone
            # #3114, #4289): only a folder asked alone is believed empty
            items = [
                i
                for one in group
                for i in _list(ask, f"'{_quoted(one)}' in parents", fields, give_up)
            ]
            if items:
                # Not just empty folders, then, but the bug: as rclone does, every
                # folder left is asked alone
                group_size = 1
        for item in items:
            if not _plain(item):
                return None
            inside.add(item["id"])
            if item.get("mimeType") == _FOLDER:
                todo.append(item["id"])
    return FolderIds(
        frozenset(inside),
        MappingProxyType({i: (n, ps) for i, n, ps in levels[:-1]}),
        frozenset((p, n.casefold()) for _, n, ps in levels for p in ps),
    )


def start(ask: Ask) -> str:
    """A page token for the feed as it is now."""
    token = ask(f"{_CHANGES}/startPageToken?supportsAllDrives=true").get(
        "startPageToken"
    )
    if not isinstance(token, str) or not token:
        raise CloudError("no cursor in the answer")
    return token


def since(
    ask: Ask,
    token: str,
    folder: FolderIds | None = None,
    give_up: Callable[[], bool] | None = None,
) -> str | None:
    """The token to keep if no change since token may be to folder (or is in the account,
    without one), None if one may. give_up() is asked before each page after the first:
    True, and the rest unread count as a change."""
    query = {
        "pageToken": token,
        "pageSize": "1000" if folder else "1",  # any change answers for the account
        "fields": "nextPageToken,newStartPageToken,"
        + (_FOLDER_FIELDS if folder else _ANY_FIELDS),
        **_FEED_SCOPE,
    }
    for _ in range(_CHANGE_PAGES):
        ans = ask(f"{_CHANGES}?{urllib.parse.urlencode(query)}")
        changes = ans.get("changes", [])
        if not isinstance(changes, list):
            raise CloudError("unexpected answer")
        if changes and (not folder or any(_touches(c, folder) for c in changes)):
            return None
        # Pages to come first: a new token with some unread would skip them
        more, new = ans.get("nextPageToken"), ans.get("newStartPageToken")
        if more is None and isinstance(new, str) and new:
            return new
        if not isinstance(more, str) or not more:
            raise CloudError("unexpected answer")
        query["pageToken"] = more
        if give_up is not None and give_up():
            return None
    return None  # too many to read: as good as one in the folder


def _touches(change: Any, folder: FolderIds) -> bool:
    """Whether a change may be to folder. One it can't read counts."""
    if not isinstance(change, dict) or change.get("changeType") != "file":
        return True
    fid, removed, file = change.get("fileId"), change.get("removed"), change.get("file")
    if not isinstance(fid, str) or fid in folder.inside:
        return True
    if fid in folder.above:
        # Only a rename, a move or the bin changes what the path names. A child added
        # beside the path, say, changes nothing of it
        return removed is not False or _as_listed(file) != folder.above[fid]
    if removed is True:
        return False  # gone, or no longer shared: what it was, only its ID says
    if removed is not False or not isinstance(file, dict):
        return True
    # No parents (Drive leaves the key out, never sends []): shared with this account and
    # not in its Drive, or My Drive itself. Under no kept folder either way
    parents, name = _ids(file.get("parents", [])), file.get("name")
    if parents is None or not isinstance(name, str):
        return True
    # Named like a folder of the path, beside it: rclone may find this one now
    if any((p, name.casefold()) in folder.names for p in parents):
        return True
    return not folder.inside.isdisjoint(parents)


def _as_listed(file: Any) -> tuple[str, frozenset[str]] | None:
    """A folder of the path, as listed: name and parents, out of the bin."""
    if not isinstance(file, dict) or file.get("trashed") is not False:
        return None
    name, parents = file.get("name"), _ids(file.get("parents"))
    return (name, frozenset(parents)) if isinstance(name, str) and parents else None


def _ids(parents: Any) -> list[str] | None:
    """parents as Drive gives them, if a list of IDs."""
    if isinstance(parents, list) and all(isinstance(p, str) for p in parents):
        return parents
    return None


def _plain(item: dict[str, Any], mime: str | None = None) -> bool:
    """Not a shortcut, nor listed only with its resource key (an old link-shared item);
    of type mime, if given."""
    kind = item.get("mimeType")
    return kind != _SHORTCUT and not item.get("resourceKey") and mime in (None, kind)


def _list(
    ask: Ask, q: str, fields: str, give_up: Callable[[], bool]
) -> Iterator[dict[str, Any]]:
    """Every item files.list finds for q, as rclone lists: none in the bin."""
    query = {
        "q": f"{q} and trashed = false",
        "pageSize": "1000",
        "fields": f"nextPageToken,incompleteSearch,files({fields})",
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
