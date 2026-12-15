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
    _write_bytes(path, text.encode("utf-8"))


def _rclone_filters(fid: str, rules: str, source: Path) -> Path:
    """Write the filters file rclone syncs folder fid with, and return it.

    It holds a compiled copy of the folder's rules, read from source, the user's file. When
    source can't be read, the sync doesn't start, as when bisync read it itself. When its
    bytes aren't exactly the rules guacd read (a lone CR, bytes that aren't UTF-8, an edit not
    read yet), rclone would read other rules from them, so they're copied unchanged.

    bisync stores the md5 of its filters file at a resync and refuses any other file until the
    next one. That md5 is carried over when it still holds for what is written: the previous
    version's md5 of source, if it is of these very bytes, or the compiled file's own, for the
    same rules compiled anew. Anything else is left for bisync to refuse, unless guacd plans
    the resync itself. The md5 goes first: a crash before the file is written costs nothing."""
    data = source.read_bytes()
    lf = data.replace(b"\r\n", b"\n")
    exact = b"\r" not in lf and lf == rules.encode()
    out = compiled_filters.compile_rules(rules).encode() if exact else data
    path = paths.rclone_filters_file(fid)
    if _stored_later(source, path):
        if _stored_md5(source) == _md5(data):
            # Rewritten even if equal: from now on the md5 stored last is this one
            config.write_bytes_atomic(_md5_file(path), _md5(out).encode())
        else:
            # The previous version resynced other bytes since: this md5 is out of date
            _md5_file(path).unlink(missing_ok=True)
    elif exact and _compiled_rules(path) == filters.digest(rules):
        _write_bytes(_md5_file(path), _md5(out).encode())
    _write_bytes(path, out)
    return path


def _stored_later(a: Path, b: Path) -> bool:
    """Whether bisync stored a's md5 after b's, or only a's."""
    try:
        stored = _md5_file(a).stat().st_mtime_ns
    except OSError:
        return False
    try:
        return stored > _md5_file(b).stat().st_mtime_ns
    except OSError:
        return True


def _compiled_rules(path: Path) -> str:
    """The rules digest of the compiled file at path, if bisync's md5 is still of it."""
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    if _stored_md5(path) != _md5(data):
        return ""
    return compiled_filters.compiled_digest(data.decode("utf-8", "replace"))


def _stored_md5(filters_file: Path) -> str:
    try:
        return _md5_file(filters_file).read_text()
    except OSError:
        return ""


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _write_bytes(path: Path, data: bytes) -> None:
    """Write a file in place of the old one, only when it changed."""
    try:
        if path.read_bytes() == data:
            return
    except OSError:
        pass
    config.write_bytes_atomic(path, data)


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
