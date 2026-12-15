"""What guacd reads from rclone bisync: the errors of a failed sync, and the listings it keeps.

bisync keeps one listing per side in its work directory: <name>.path1.lst (the cloud) and
<name>.path2.lst (this device), the state both sides agreed on after the last sync. A sync
lists both sides into *.lst-new first, and replaces the listings only once it has finished.
A sync that aborts renames the listings to *.lst-err, so the next one can't run on them.
"""

import os
import re
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from .config import atomic_writer

# The log level opens the line, after the date and time if any: a file name can say anything
_ERROR_LINE_RE = re.compile(r"^[\d/:. ]*ERROR\s*:\s*(.*)$", re.MULTILINE)
# Each ends there, or goes on with ": " or " (": in a file name, the same words may go on
_CHANGED = (
    r"(?:corrupted on transfer|can't copy - source file is being updated)(?=$|:| \()"
)
# Where rclone puts these: after the file's name (which may hold ": " itself), or as the cause
# bisync gives for aborting. Never just anywhere: a name can hold the same words. rclone may
# wrap them in the errors of the calls that failed, each up to a colon, URLs quoted:
# 'Post "https://…": googleapi: Copy failed: ', 'multi-thread copy: failed to write chunk: '
_CALL = r'(?:(?:[^:"\n]|"[^"\n]*")+: )*'
_CHANGED_FILE_RE = re.compile(
    rf"^(?-i:(?!Bisync critical error: ))(\S(?:(?!: Failed to copy: ).)*?): "
    rf"(?:Failed to copy: {_CALL})?{_CHANGED}",
    re.IGNORECASE,
)
_CHANGED_CAUSE_RE = re.compile(
    rf"^Bisync critical error: {_CALL}{_CHANGED}", re.IGNORECASE
)
_IO_ERRORS_RE = re.compile(
    r"(?:^|: )not deleting (?:files|directories) as there were IO errors$"
)
_PARTIAL_SUFFIX_RE = re.compile(r"\.[0-9a-f]{8}\.partial$")


# bisync's own lines: a copy queue starting, and one of its tries failing before the next. The
# second quotes the error, which may run over several lines: it ends where bisync's words do
_QUEUE_RE = re.compile(
    r"^[\d/:. ]*INFO\s*: - Path[12] +Do queued copies to +- Path[12]$"
)
_RETRY_START_RE = re.compile(r"^[\d/:. ]*NOTICE\s*: copy[12]to[12]: Received error: ")
_RETRY_END_RE = re.compile(r" - retrying as --resilient is set\. Retry \d+/\d+$")
_LOG_LINE_RE = re.compile(
    r"^[\d/:. ]*(?:DEBUG|INFO|NOTICE|WARNING|ERROR|CRITICAL|ALERT|EMERGENCY)\s*:"
)


def _retry_notice_end(lines: list[str], i: int) -> int | None:
    """The last line of bisync's notice that a try failed and is made again, when one starts
    at line i; None when none does."""
    if not _RETRY_START_RE.match(lines[i]):
        return None
    for j in range(i, len(lines)):
        bare = lines[j].rstrip("\r\n")
        if j > i and _LOG_LINE_RE.match(bare):
            return None
        if _RETRY_END_RE.search(bare):
            return j
    return None


def drop_retried(text: str) -> str:
    """A sync's output without the tries at its copies that bisync made again: an error such a
    try met was fixed by the next, or met again there. Everything else stays, errors from
    listing the files included: bisync doesn't retry those.

    A try runs from its queue's start, or from the try before it, to the line saying it is
    tried again. Should that start be missing, everything before the line goes: an error
    hidden that way comes back on the next sync, which lists the files again."""
    lines = text.splitlines(keepends=True)
    kept: list[str] = []
    start = i = 0
    while i < len(lines):
        if (end := _retry_notice_end(lines, i)) is not None:
            del kept[start:]
            start, i = len(kept), end + 1
            continue
        kept.append(lines[i])
        if _QUEUE_RE.match(lines[i].rstrip("\r\n")):
            start = len(kept)
        i += 1
    return "".join(kept)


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
    for e in errors:
        if m := _CHANGED_FILE_RE.match(e):
            return _PARTIAL_SUFFIX_RE.sub("", m.group(1).strip())
    return "" if any(_CHANGED_CAUSE_RE.match(e) for e in errors) else None


def other_sync_error(text: str, err: str = "") -> str:
    """The first error of a failed sync that isn't a file changing under it, nor what follows
    from one ("" when there is none): a file that couldn't be read fails the same sync."""
    for e in sync_errors(text, err):
        if (
            _CHANGED_FILE_RE.match(e)
            or _CHANGED_CAUSE_RE.match(e)
            or _IO_ERRORS_RE.search(e)
            or e.lower().startswith("bisync aborted")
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
    if "\\" not in quoted:
        return quoted[1:-1]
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


class _Listing(NamedTuple):
    head: list[str]  # the comment lines bisync starts a listing with
    lines: dict[str, str]  # each entry's line, by its name as bisync quotes it
    other: list[str]  # lines read as neither, kept as they are


def _read(path: Path) -> _Listing:
    """A listing, its lines only split at the name: the rest is read as needed (_entry)."""
    head: list[str] = []
    lines: dict[str, str] = {}
    other: list[str] = []
    with open(path, encoding="utf-8", errors="surrogateescape") as fh:
        for raw in fh:
            text = raw.rstrip("\n")
            if text.startswith("#"):
                head.append(text)
            elif (i := text.find(' "')) > 0:
                lines[text[i + 1 :]] = text
            elif text:
                other.append(text)
    return _Listing(head, lines, other)


def _entry(text: str | None) -> Entry | None:
    """A listing line's file size and modification time; None for a directory, or a line
    bisync wouldn't read either."""
    m = _LINE_RE.match(text or "")
    if not m or m.group(1) == "d":
        return None
    try:
        when = datetime.strptime(m.group(5) + m.group(7), "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return None
    return Entry(int(m.group(2)), int(when.timestamp()) * 10**9 + int(m.group(6)))


def _write(path: Path, listing: _Listing) -> None:
    """Lines keep their order, new ones last: bisync reads a listing into a map. So does the
    file's time: restore_listings and record_copies tell bisync's own writes apart by it."""
    st = path.stat()
    text = "".join(
        line + "\n" for line in (*listing.head, *listing.lines.values(), *listing.other)
    )
    with atomic_writer(path, "wb") as fh:
        fh.write(text.encode("utf-8", "surrogateescape"))
        fh.flush()
        os.utime(fh.fileno(), ns=(st.st_atime_ns, st.st_mtime_ns))


def read_listing(path: Path) -> dict[str, Entry]:
    """The files of a bisync listing (directories left out), by name. Lines it can't read are
    left out too."""
    files = {}
    for q, text in _read(path).lines.items():
        if (e := _entry(text)) is not None:
            files[_go_unquote(q)] = e
    return files


# What rclone did with a file, in rclone's own spacing: the name starts after exactly ": ",
# and may end in spaces
_FILE_EVENT_RE = re.compile(
    r"^[\d/:. ]*INFO +: (.+): (Copied|Moved|Deleted|Removing failed copy)"
    r"(?: \([A-Za-z ,-]+\))?$",
    re.MULTILINE,
)
# A line break in a name as Go quotes it: \n or \r after an even run of backslashes
_LINE_BREAK_RE = re.compile(r"(?<!\\)(?:\\\\)*\\[nr]")
# A name that holds what follows a name in a notice: rclone prints a folder named
# `a: Copied (x` made as `a: Copied (x: Made directory ...)`, which reads as a copied
_EVENT_IN_NAME_RE = re.compile(r": (?:Copied|Moved|Deleted|Removing failed copy)")


def _file_events(output: str) -> dict[str, list[str]]:
    """What the output says rclone did with each file, in order, by name."""
    events: dict[str, list[str]] = {}
    for m in _FILE_EVENT_RE.finditer(output):
        name, what = m.group(1), m.group(2)
        if what == "Removing failed copy":
            name = _PARTIAL_SUFFIX_RE.sub("", name)
        events.setdefault(name, []).append(what)
    return events


def _ends_copied(events: list[str], replaced: bool) -> bool:
    """Whether a file's events end with it copied: a "Copied" no failed copy came after. A
    download that replaced a file of this device's comes after that file went into the
    backups, which says "Moved", or across filesystems "Copied" then "Deleted". A "Deleted"
    before then is the day's older backup of it making room."""
    backed_up, copied = not replaced, False
    for k, what in enumerate(events):
        if what == "Moved":
            backed_up = True
        elif what == "Copied" and backed_up:
            copied = True
        elif what == "Copied" and events[k + 1 : k + 2] == ["Deleted"]:
            backed_up = True  # the backup's copy, its original then removed
        elif what == "Removing failed copy":
            copied = False
    return copied


def _line(q: str, entry_line: str) -> str:
    """A listing line for this file's version, as either side may list it: without the hash
    or ID one side's listing has and the other's may not."""
    m = _LINE_RE.match(entry_line)
    assert m is not None
    return f"- {int(m.group(2)):8d} - - {m.group(5)}.{m.group(6)}{m.group(7)} {q}"


def record_copies(workdir: Path, output: str) -> list[str]:
    """Write into the listings what a sync that stopped had already copied, as bisync would
    have done had it finished. What it recorded, by name.

    Without it, the next sync compares with the listings from before the stopped one, finds
    such a file changed on both sides, and keeps both versions once the file is saved again,
    one as a conflict copy, though one is only this device's own earlier version. Recorded, a
    later save is a change on one side only; a change on both sides (another device saved the
    file meanwhile) is still a conflict, as it should be.

    A file counts as copied when the stopped sync had it to copy (changed on one side only,
    from its own listings: the *.lst-new it leaves behind) and its output ends with it copied
    (_ends_copied). The version recorded on both sides is the one the sync listed then on the
    side it copied from. Nothing here reads the synced folder, which may sit on a mount that
    stopped answering.
    """
    current, began = _pairs(workdir, ".lst"), _pairs(workdir, ".lst-new")
    names = set(current) & set(began)
    if len(names) != 1:
        return []
    name = names.pop()
    (l1_path, l2_path), (n1_path, n2_path) = current[name], began[name]
    if max(n1_path.stat().st_mtime, n2_path.stat().st_mtime) <= max(
        l1_path.stat().st_mtime, l2_path.stat().st_mtime
    ):
        return []  # left over from before the last sync that finished
    events = _file_events(output)
    if not events:
        return []
    l1, l2, n1, n2 = (_read(p) for p in (l1_path, l2_path, n1_path, n2_path))
    if any(
        _LINE_BREAK_RE.search(q) or _EVENT_IN_NAME_RE.search(q)
        for q in (*n1.lines, *n2.lines)
    ):
        return []  # a name that could pass for a line of the output, or end one
    forms: dict[int, dict[str, set[str]]] = {}

    def other_form(listings: tuple[_Listing, ...], q: str) -> bool:
        """Whether one side holds this file under a name of another Unicode form or case
        (NFD on disk and NFC in the cloud, or a cloud that ignores case), and not under this
        one: recorded under this one, it would be a file that isn't there."""
        key = id(listings[0])
        if key not in forms:
            forms[key] = {}
            for k in (k for listing in listings for k in listing.lines):
                forms[key].setdefault(_fold(_go_unquote(k)), set()).add(k)
        held = forms[key].setdefault(_fold(_go_unquote(q)), {q})
        return q not in held

    done = []
    for q in sorted(set(n1.lines) | set(n2.lines)):
        try:
            name = _go_unquote(q)
        except (ValueError, IndexError):
            continue
        if name not in events:
            continue
        now1, now2 = _entry(n1.lines.get(q)), _entry(n2.lines.get(q))
        cloud_changed = now1 != _entry(l1.lines.get(q))
        local_changed = now2 != _entry(l2.lines.get(q))
        if cloud_changed == local_changed:
            continue  # unchanged, or a conflict already
        if not _ends_copied(events[name], replaced=cloud_changed and now2 is not None):
            continue
        if (now1 if cloud_changed else now2) is None:
            continue  # a deletion, or a directory
        if other_form((l2, n2) if cloud_changed else (l1, n1), q):
            continue
        line = _line(q, (n1 if cloud_changed else n2).lines[q])
        # In the new listings too, which bisync replaces when it next lists: recorded twice,
        # the old version would otherwise look like the change, and be recorded back
        l1.lines[q] = l2.lines[q] = n1.lines[q] = n2.lines[q] = line
        done.append(name)
    if done:
        for path, listing in (
            (l1_path, l1),
            (l2_path, l2),
            (n1_path, n1),
            (n2_path, n2),
        ):
            _write(path, listing)
    return done


def _fold(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()
