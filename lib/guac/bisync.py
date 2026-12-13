"""What guacd reads from rclone bisync: the errors of a failed sync, and the listings it keeps.

bisync keeps one listing per side in its work directory: <name>.path1.lst (the cloud) and
<name>.path2.lst (this device), the state both sides agreed on after the last sync. A sync
lists both sides into *.lst-new first, and replaces the listings only once it has finished.
A sync that aborts renames the listings to *.lst-err, so the next one can't run on them.
"""

import os
import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

from .rc import RcError

# The log level opens the line, after the date and time if any: a file name can say anything
_ERROR_LINE_RE = re.compile(r"^[\d/:. ]*ERROR\s*:\s*(.*)$", re.MULTILINE)
_CHANGED_PHRASES = ("corrupted on transfer", "source file is being updated")
_CHANGED_FILE_RE = re.compile(
    r"(?!Bisync )(\S.*?): (?:Failed to copy: )?"
    r"(?:corrupted on transfer|can't copy - source file is being updated)"
)
_PARTIAL_SUFFIX_RE = re.compile(r"\.[0-9a-f]{8}\.partial$")


def sync_errors(text: str, err: str = "") -> list[str]:
    """What a failed sync's errors say: its job's error, then the ERROR lines of its output
    without their prefix. The other lines list file names, which can hold any words."""
    lines = [line.strip() for line in err.splitlines() if line.strip()]
    return lines + [m.group(1).strip() for m in _ERROR_LINE_RE.finditer(text)]


def changed_under_sync(text: str, err: str = "") -> str | None:
    """The file a sync failed on because it was saved again while being copied: "" when the
    output doesn't name it, None when no file changed that way.

    rclone checks each copy against its source once written, so a file saved meanwhile (an
    editor's autosave, a plugin storing its settings) fails as "corrupted on transfer", or as
    "source file is being updated" when caught while still being read. Nothing is broken:
    bisync retries the copy within the sync, and aborts only when every retry meets a save.
    """
    errors = sync_errors(text, err)
    if not any(p in e.lower() for e in errors for p in _CHANGED_PHRASES):
        return None
    for e in errors:
        if m := _CHANGED_FILE_RE.match(e):
            return _PARTIAL_SUFFIX_RE.sub("", m.group(1).strip())
    return ""


def other_sync_error(text: str, err: str = "") -> str:
    """The first error of a failed sync that isn't a file changing under it, nor what follows
    from one ("" when there is none): a file that couldn't be read fails the same sync."""
    for e in sync_errors(text, err):
        low = e.lower()
        if (
            any(p in low for p in _CHANGED_PHRASES)
            or "as there were io errors" in low
            or low.startswith("bisync aborted")
        ):
            continue
        return e
    return ""


def _pairs(workdir: Path, suffix: str) -> dict[str, tuple[Path, Path]]:
    """The listing pairs in workdir with this suffix, by name."""
    found: dict[str, tuple[Path, Path]] = {}
    for p1 in workdir.glob(f"*.path1{suffix}"):
        name = p1.name.removesuffix(f".path1{suffix}")
        p2 = workdir / f"{name}.path2{suffix}"
        if p2.is_file():
            found[name] = (p1, p2)
    return found


def restore_listings(workdir: Path) -> bool:
    """Put back the listings an aborted sync set aside, when they are still the ones it began
    with. True when it did.

    They then are the last state both sides agreed on, so the next ordinary sync carries on
    from there, files deleted meanwhile staying deleted. bisync's own --recover goes back to
    its backup instead, which is the state one sync earlier: every file that sync changed
    looks changed again, and one edited since on either side becomes a conflict copy.

    Only when the sync's new listings are still there, newer than those it set aside: bisync
    removes them once it has rewritten the listings, before checking that those agree, and a
    sync that stopped before listing hardly set anything aside. Anything else is left to
    --recover.
    """
    if _pairs(workdir, ".lst"):
        return False
    aside = _pairs(workdir, ".lst-err")
    if len(aside) != 1:
        return False
    name, pair = next(iter(aside.items()))
    began = _pairs(workdir, ".lst-new").get(name)
    if not began or max(p.stat().st_mtime for p in pair) >= min(
        p.stat().st_mtime for p in began
    ):
        return False
    for err in pair:
        os.replace(err, err.with_name(err.name.removesuffix("-err")))
    return True


class Entry(NamedTuple):
    size: int
    mtime_ns: int


class Echo(NamedTuple):
    """A file a sync that didn't finish set out to copy (upload: from this device to the
    cloud), and how its source was when that sync listed it."""

    name: str
    upload: bool
    entry: Entry


_LINE_RE = re.compile(
    r'^(\S) +(-?\d+) (\S+) (\S+) (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)\.(\d{9})([+-]\d{4}) (".+")$'
)
_ESCAPES = {
    "a": 7,
    "b": 8,
    "f": 12,
    "n": 10,
    "r": 13,
    "t": 9,
    "v": 11,
    "\\": 92,
    "'": 39,
    '"': 34,
}


def _go_unquote(quoted: str) -> str:
    """A file name as Go's %q wrote it into a listing. Bytes that aren't UTF-8 come back as
    the surrogates Python uses for such names on Linux."""
    out = bytearray()
    s = quoted[1:-1]
    i = 0
    while i < len(s):
        c = s[i]
        if c != "\\":
            out += c.encode("utf-8", "surrogateescape")
            i += 1
            continue
        k = s[i + 1]
        if k in _ESCAPES:
            out.append(_ESCAPES[k])
            i += 2
        elif k == "x":
            out.append(int(s[i + 2 : i + 4], 16))
            i += 4
        elif k in "uU":
            n = 4 if k == "u" else 8
            out += chr(int(s[i + 2 : i + 2 + n], 16)).encode("utf-8")
            i += 2 + n
        elif k in "01234567":
            out.append(int(s[i + 1 : i + 4], 8))
            i += 4
        else:
            raise ValueError(f"unknown escape in {quoted}")
    return out.decode("utf-8", "surrogateescape")


def read_listing(path: Path) -> dict[str, Entry]:
    """The files of a bisync listing (directories left out), by name. Lines it can't read are
    left out too: those files are left to bisync."""
    files: dict[str, Entry] = {}
    with open(path, encoding="utf-8", errors="surrogateescape") as fh:
        for line in fh:
            m = _LINE_RE.match(line.rstrip("\n"))
            if not m or m.group(1) == "d":
                continue
            try:
                when = datetime.strptime(m.group(5) + m.group(7), "%Y-%m-%dT%H:%M:%S%z")
                name = _go_unquote(m.group(8))
            except ValueError:
                continue
            files[name] = Entry(
                int(m.group(2)), int(when.timestamp()) * 10**9 + int(m.group(6))
            )
    return files


def unfinished_copies(workdir: Path, limit: int = 200) -> list[Echo]:
    """What a sync that didn't finish set out to copy, from the listings it began with.

    Such a sync leaves its new listings behind (a finished one removes them), newer than the
    listings it started from. Every file changed on one side only between the two was to be
    copied to the other side. Those it did copy now look changed on both sides to the next
    sync, and become a conflict copy once saved again: see finish_copies. Files
    changed on both sides were conflicts already, and are left to bisync.
    """
    current, began = _pairs(workdir, ".lst"), _pairs(workdir, ".lst-new")
    names = set(current) & set(began)
    if len(names) != 1:
        return []
    name = names.pop()
    (l1, l2), (n1, n2) = current[name], began[name]
    if max(n1.stat().st_mtime, n2.stat().st_mtime) <= max(
        l1.stat().st_mtime, l2.stat().st_mtime
    ):
        return []  # left over from before the last sync that finished
    cloud, local = read_listing(l1), read_listing(l2)
    cloud_then, local_then = read_listing(n1), read_listing(n2)
    copies = []
    for f in sorted(set(cloud_then) | set(local_then)):
        cloud_changed = cloud_then.get(f) != cloud.get(f)
        local_changed = local_then.get(f) != local.get(f)
        if local_changed and not cloud_changed and f in local_then:
            copies.append(Echo(f, True, local_then[f]))
        elif cloud_changed and not local_changed and f in cloud_then:
            copies.append(Echo(f, False, cloud_then[f]))
    return copies[:limit]


def same_version(a: Entry | None, b: Entry | None, window_ns: int) -> bool:
    """Whether two files are the same version, as bisync compares them: size and modification
    time, within the coarser side's precision."""
    return (
        a is not None
        and b is not None
        and a.size == b.size
        and abs(a.mtime_ns - b.mtime_ns) <= window_ns
    )


def stat_entry(path: str) -> Entry | None:
    """A local file's size and modification time, as bisync lists them; None for anything
    but a file."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return Entry(st.st_size, st.st_mtime_ns) if os.path.isfile(path) else None


_RFC3339_RE = re.compile(r"^(.{19})(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)$")


def rc_entry(res: dict[str, Any]) -> Entry | None:
    """A cloud file's size and modification time from operations/stat; None for anything but
    a file, or a time that doesn't read."""
    item = res.get("item")
    if not isinstance(item, dict) or item.get("IsDir"):
        return None
    m = _RFC3339_RE.match(str(item.get("ModTime", "")))
    if not m:
        return None
    zone = "+00:00" if m.group(3) == "Z" else m.group(3)
    try:
        when = datetime.fromisoformat(m.group(1) + zone)
    except ValueError:
        return None
    frac = int((m.group(2) or "0").ljust(9, "0"))
    return Entry(int(item.get("Size", -1)), int(when.timestamp()) * 10**9 + frac)


FINISH_COPY_MAX_SIZE = 64 << 20  # larger files a stopped sync copied are left to bisync


async def finish_copies(
    workdir: Path,
    cloud: str,
    local: str,
    local_backup: str,
    rc: Callable[[str, dict[str, Any], float], Awaitable[dict[str, Any]]],
    in_thread: Callable[..., Awaitable[Any]],
) -> list[str]:
    """Finish what a sync that stopped had copied, wherever the file was saved again since on
    the side it came from. What it copied, by name.

    The next sync compares with the listings from before the stopped one, so it finds such a
    file changed on both sides and keeps both versions, one as a conflict copy, though one is
    only this device's own earlier version. Copied over first, both sides are the same, which
    bisync takes as agreed. Only while the other side still holds exactly what was copied:
    changed in any other way (another device saved the file meanwhile) it's a real conflict,
    and bisync keeps both. A local file replaced goes to local_backup, as in a sync. A copy
    that fails is left to bisync.
    """
    copies = await in_thread(unfinished_copies, workdir)
    if not copies:
        return []
    # A cloud keeping no modification times (or keeping them coarsely) can't tell this
    # device's copy from another's
    window = int(
        (await rc("operations/fsinfo", {"fs": cloud}, 30)).get("Precision") or 0
    )
    if not 0 < window <= 10**9:
        return []
    done = []
    for c in copies:
        if c.entry.size > FINISH_COPY_MAX_SIZE:
            continue
        here = await in_thread(stat_entry, os.path.join(local, c.name))
        there = rc_entry(
            await rc("operations/stat", {"fs": cloud, "remote": c.name}, 30)
        )
        src, dst = (here, there) if c.upload else (there, here)
        if src is None or same_version(src, c.entry, window):
            continue  # not saved again since
        if not same_version(dst, c.entry, window):
            continue  # not copied, or changed since by someone else
        params: dict[str, Any] = {"srcFs": local, "dstFs": cloud}
        if not c.upload:
            params = {
                "srcFs": cloud,
                "dstFs": local,
                "_config": {"BackupDir": local_backup},
            }
        try:
            await rc(
                "operations/copyfile",
                {**params, "srcRemote": c.name, "dstRemote": c.name},
                300,
            )
        except RcError:
            continue  # saved yet again mid-copy, most likely
        done.append(c.name)
    return done
