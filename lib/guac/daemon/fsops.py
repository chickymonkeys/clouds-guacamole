"""Filesystem work guacd hands to its threads: mount points, folders, filters, backups."""

import hashlib
import logging
import os
import re
import shutil
import time
from collections.abc import Callable
from collections.abc import Set as AbstractSet
from pathlib import Path

from .. import compiled_filters, config, filters, paths, util
from .common import UserError

log = logging.getLogger("guac")


def _prepare_mount_point(path: str) -> None:
    os.makedirs(path, exist_ok=True)
    with os.scandir(path) as it:
        for _ in it:
            raise UserError(
                f"The mount folder {path} is not empty. Move its files away or pick another location."
            )


def _remove_empty_dir(path: str) -> None:
    try:
        os.rmdir(path)
    except OSError:
        pass


def _kernel_path(path: str) -> str:
    """How /proc/self/mountinfo will name a mount at path: resolve the parent, never the mount itself."""
    return os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))


def _probe(path: str) -> bool:
    """True if path answers stat; False if it's a dead mount (ENOTCONN and friends)."""
    try:
        os.stat(path)
        return True
    except OSError:
        return False


def _top_dirs(path: str, limit: int) -> list[str]:
    names = []
    with os.scandir(path) as it:
        for entry in it:
            if entry.name.startswith("."):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    names.append(entry.name)
            except OSError:
                continue
            if len(names) >= limit:
                break
    return names


def _list_dirs(path: str, limit: int) -> list[str]:
    names = []
    with os.scandir(path) as it:
        for entry in it:
            if entry.name.startswith("."):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    names.append(entry.name)
            except OSError:
                continue
            if len(names) >= limit:
                break
    return sorted(names, key=str.lower)


def _child_dirs(d: str, skip: Callable[[str], bool] | None) -> tuple[list[str], bool]:
    """d's subdirectories to watch, and whether d could be read in full (gone counts)."""
    children, read = [], True
    try:
        with os.scandir(d) as it:
            for entry in it:
                try:
                    if entry.is_dir(follow_symlinks=False) and (
                        skip is None or not skip(entry.path)
                    ):
                        children.append(entry.path)
                except OSError:
                    read = False
    except FileNotFoundError:
        pass  # gone meanwhile: nothing left to watch
    except OSError:
        read = False
    return children, read


def _collect_dirs(
    top: str, limit: int, skip: Callable[[str], bool] | None = None
) -> tuple[list[str], bool]:
    """top and the directories below it, parents first, and whether that is all of them."""
    found = []
    stack = [top]
    complete = True
    while stack and len(found) < limit:
        d = stack.pop()
        found.append(d)
        children, read = _child_dirs(d, skip)
        stack.extend(children)
        complete = complete and read
    return found, complete and not stack


def _new_child_dirs(
    dirs: list[str], known: AbstractSet[str], skip: Callable[[str], bool] | None
) -> tuple[list[str], bool]:
    """Subdirectories of dirs not in known, and whether every one of dirs could be read."""
    new, complete = [], True
    for d in dirs:
        children, read = _child_dirs(d, skip)
        new += [c for c in children if c not in known]
        complete = complete and read
    return new, complete


def _dir_id(path: str) -> tuple[int, int]:
    st = os.stat(path)
    return st.st_dev, st.st_ino


# Filesystems only this machine writes to, so inotify hears of every change. Not network or
# FUSE ones, nor 9p or virtiofs: another machine's writes there send no event
_LOCAL_FILESYSTEMS = frozenset(
    {"ext2", "ext3", "ext4", "btrfs", "xfs", "f2fs", "bcachefs", "zfs", "tmpfs"}
)


def _local_id(local: str) -> tuple[int, int] | None:
    """local's device and inode if its watches can see every change in it, else None: on a
    local filesystem, with nothing mounted inside it (no event says one was). OSError if
    local can't be read."""
    dir_id, real = _dir_id(local), os.path.realpath(local)
    mounts = util.read_mountinfo()
    holders = [m for m in mounts if real == m or real.startswith(m.rstrip("/") + "/")]
    if not holders or mounts[max(holders, key=len)]["fstype"] not in _LOCAL_FILESYSTEMS:
        return None
    return None if any(m.startswith(real.rstrip("/") + "/") for m in mounts) else dir_id


def _watches_see_all(local: str, dir_id: tuple[int, int]) -> bool:
    """Whether local's watches still see every change in it: it is still the directory
    watched (a parent renamed, or another directory put in its place, tells them nothing),
    and nothing was mounted in it since."""
    try:
        return _local_id(local) == dir_id
    except OSError:
        return False


def _relative(path: str, top: str) -> str:
    if path.startswith(top + "/"):
        return path[len(top) + 1 :]
    return os.path.relpath(path, top)


def _write_filters(path: Path, text: str) -> None:
    """Write a filter file in place of the old one, only when its rules changed."""
    try:
        if path.read_text(encoding="utf-8") == text:
            return
    except OSError:
        pass
    config.write_text_atomic(path, text)


def _rclone_filters(fid: str, rules: str, source: Path) -> Path:
    """The filters file rclone syncs folder fid with: a compiled copy of its rules.

    source is the user's file with those rules. When it can't be read, the sync doesn't start,
    as when bisync read it itself. When its bytes aren't exactly the rules guacd read (a lone
    CR, bytes that aren't UTF-8, an edit not read yet), rclone would read other rules from
    them, so it gets the file itself.

    bisync stores the md5 of its filters file at a resync and refuses any other file until the
    next one. When the file whose md5 it stored last holds the same rules (the first time, that
    is the source), the compiled copy selects the same paths, so its md5 is stored too: no
    resync. Other rules keep the old md5, so bisync still refuses them without the resync guacd
    plans for them. The md5 goes first: a crash before the file is written costs nothing."""
    lf = source.read_bytes().replace(b"\r\n", b"\n")
    if b"\r" in lf or lf != rules.encode():
        return source
    path = paths.rclone_filters_file(fid)
    text = compiled_filters.compile_rules(rules)
    last, held = _last_stored(path, source)
    if held == filters.digest(rules):
        _write_filters(_md5_file(path), filters.digest(text))
    elif last == source:
        # bisync resynced with the user's file since: the compiled file's md5 is out of date
        _md5_file(path).unlink(missing_ok=True)
    _write_filters(path, text)
    return path


def _last_stored(*files: Path) -> tuple[Path | None, str]:
    """The file bisync stored an md5 for last, and its rules digest if that md5 is its own.

    Only the latest counts: an older md5 of filters.txt can't vouch for rules a later resync
    replaced, even if they're back."""
    stored = []
    for i, p in enumerate(files):
        try:
            when = _md5_file(p).stat().st_mtime_ns
            stored.append((when, -i, p, _md5_file(p).read_text(), p.read_bytes()))
        except OSError:
            continue
    if not stored:
        return None, ""
    _, _, last, md5, data = max(stored)
    if md5 != hashlib.md5(data).hexdigest():
        return last, ""
    # As guacd reads a file: CRLF line ends are the same rules
    text = data.decode("utf-8", "replace").replace("\r\n", "\n")
    return last, compiled_filters.rules_digest(text)


def _md5_file(filters_file: Path) -> Path:
    """Where bisync keeps the md5 of the filters file it last resynced with."""
    return filters_file.with_name(filters_file.name + ".md5")


def _ensure_link(fid: str, target: str) -> str:
    link_dir = paths.ensure_private_dir(paths.link_dir())
    link = link_dir / fid
    try:
        if os.readlink(link) == target:
            return str(link)
        os.unlink(link)
    except FileNotFoundError:
        pass
    except OSError:
        os.unlink(link)
    os.symlink(target, link)
    return str(link)


def _session_name_length(remote_spec: str, link: str) -> int:
    """Length of the file names bisync derives from both sides (see rclone's bilib.SessionName)."""
    canon = lambda s: re.sub(r"[\\/:?*<>|]", "_", s.strip("\\/"))
    return len(canon(remote_spec)) + 2 + len(canon(link)) + len(".path1.lst-dry-new")


def _dir_nonempty(path: str) -> bool:
    try:
        with os.scandir(path) as it:
            for _ in it:
                return True
    except OSError:
        pass
    return False


def _prune_backups(root: str, days: int) -> None:
    cutoff = time.time() - days * 86400
    try:
        folders = list(os.scandir(root))
    except OSError:
        return
    for folder in folders:
        try:
            dated = list(os.scandir(folder.path))
        except OSError:
            continue
        for d in dated:
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d.name):
                try:
                    if time.mktime(time.strptime(d.name, "%Y-%m-%d")) < cutoff:
                        shutil.rmtree(d.path, ignore_errors=True)
                except ValueError:
                    pass


def _count_files(root: str, limit: int = 10000) -> int:
    count = 0
    for _, _, files in os.walk(root):
        count += len(files)
        if count >= limit:
            break
    return count
