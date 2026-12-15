"""What guacd's parts share: settings of its own, what it knows of drives, folders and clients,
and small helpers."""

import asyncio
import fnmatch
import json
import logging
import os
import re
import urllib.request
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .. import util
from ..rc import RcClient, RcError

if TYPE_CHECKING:
    from ..drive_changes import FolderIds

log = logging.getLogger("guac")

TICK_ACTIVE = 1.0  # while anything transfers
TICK_IDLE = 3.0  # the panel was opened lately, nothing moving
TICK_BACKGROUND = 10.0  # nobody looking: the bar's widget is connected all the time
# After the panel opens, or says it still is (every 2 min), someone is taken to be looking
LOOKING = 5 * 60
QUOTA_TTL = 30 * 60
# Every source's recent files are scanned again at least this often: opening a file through
# a mount sends no event, and a folder's events don't cover files sync leaves out
RECENT_TTL = 60
RECENT_FRESH = 10  # scanned this recently, a source isn't scanned again for the panel
# A folder inotify watches in full is scanned when an event says it changed, and this often
# all the same: what no event tells (a write through mmap, a hard link) shows up in time
RECENT_WATCHED_TTL = 30 * 60
RECENT_LIMIT = 12
MAX_SYNC_JOBS = 3  # folders syncing at once, each in its own rclone process
DEBOUNCE = 4.0  # quiet time after a local change before syncing it
FOLLOWUP_DEBOUNCE = 10.0  # changes seen while a sync ran (mostly its own writes)
MAX_DIRTY_WAIT = 30.0  # never hold local changes back longer than this
SCHEDULER_MAX_SLEEP = 30.0  # the scheduler looks this often even with nothing due
NETWORK_MAX_BACKOFF = 600.0  # longest wait between tries without a network
CHANGED_RETRY = 10.0  # first wait after a file was saved again while a sync copied it
CHANGED_MAX_BACKOFF = 300.0  # longest wait while a file keeps changing under every sync
BISYNC_RETRIES = (
    3  # copies bisync tries again within a sync, when a file was saved mid-copy
)
BISYNC_RETRY_SLEEP = 5.0  # and how long it lets the file settle before each
# Each sync runs alone in its own rclone process, and in that process's global stats, as the
# command line does. bisync's retries clear the errors of those stats only (rclone 1.76), while
# a sync checks its own before deleting: in any other group no retry could ever succeed.
SYNC_STATS_GROUP = "global_stats"
MOUNT_TIMEOUT = 90.0
MAX_WATCH_DIRS = 100000
MAX_BROWSE_ENTRIES = 2000
CLIENT_LINE_LIMIT = 1 << 20
CLIENT_MAX_BUFFER = 8 << 20

# Editor and download temp files: never worth waking the syncer for. The default filters leave
# them out of sync, but a folder's own rules may not
_IGNORED_EVENT_NAMES = [
    ".~lock.*#",
    "~$*",
    ".~*",
    "*.tmp",
    "*.temp",
    "*.swp",
    "*.swx",
    "*~",
    "*.part",
    "*.partial",
    "*.crdownload",
    ".goutputstream-*",
    "4913",
    ".DS_Store",
    "*.kate-swp",
]
# One pattern for all of them: matched against every event in a burst of writes
_IGNORED_EVENT_RE = re.compile(
    "|".join(fnmatch.translate(p) for p in _IGNORED_EVENT_NAMES)
)

# Failures that pass by themselves: a folder waits them out, nobody has anything to do
_WAITING_KINDS = ("network", "lock", "busy")

_SYSTEM_DIRS = [
    "/usr",
    "/etc",
    "/bin",
    "/sbin",
    "/lib",
    "/lib64",
    "/boot",
    "/proc",
    "/sys",
    "/dev",
    "/run",
    "/var",
    "/opt",
    "/srv",
    "/root",
]


class UserError(Exception):
    """A failure to show to the user as-is."""

    def __init__(self, message: str, code: str = ""):
        super().__init__(message)
        self.code = code


@dataclass
class Drive:
    name: str
    mount_state: str = (
        "off"  # off | mounting | mounted | unmounting | error | waiting | foreign
    )
    error: str = ""
    error_kind: str = ""
    retry_at: float = 0.0
    backoff: float = 0.0
    mount_point: str = ""
    kernel_path: str = (
        ""  # mount_point with symlinks in its parents resolved, as /proc lists it
    )
    mounted_fs: str = ""
    meta_path: str = ""
    data_path: str = ""
    uploads: int = 0
    cache_bytes: int = 0
    cache_files: int = 0
    quota_busy: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class Cursor:
    """Where a cloud's change feed stood (cloud_changes), and when it was read."""

    value: str  # empty: it couldn't be read
    at: float  # time.monotonic(), as watched_since and modify_since it is compared with
    # On Drive, the folder's items listed after value was read: only their changes count
    ids: "FolderIds | None" = None


@dataclass
class Folder:
    id: str
    remote: str
    path: str
    local: str
    paused: bool = False
    label: str = ""
    # Own never-synced patterns, used instead of filters.txt; empty: the global list
    excludes: list[str] = field(default_factory=list)
    # Digest of the filter rules the last successful sync ran with, and the running one's
    filters_md5: str = ""
    run_filters_md5: str = ""
    job_id: int = 0
    job_started: float = 0.0
    progress: dict[str, Any] = field(default_factory=dict)
    # What its last sync had to check: rclone only counts up, with no total to compare to
    expected_checks: int = 0
    initialized: bool = False
    last_sync: float = 0.0
    last_changes: int = 0
    error: str = ""
    error_kind: str = ""
    attention: str = ""
    attention_code: str = ""
    next_due: float = 0.0
    retry_at: float = 0.0
    backoff: float = 0.0
    dirty_since: float = 0.0
    last_event: float = 0.0
    run_had_changes: bool = False  # the running sync set out with local edits to bring
    dirty_during_run: bool = False
    followup_only: bool = (
        False  # dirty only from events seen during the last run (mostly its own writes)
    )
    resync_reason: str = ""
    run_resync: bool = (
        False  # the running job's mode, independent of later filter edits
    )
    run_forced: bool = False  # the running job applies a safety stop ("Sync anyway")
    recovery_attempted: bool = False  # cleared only after an ordinary sync succeeds
    force_next: bool = False
    conflicts: list[str] = field(default_factory=list)
    watching: bool = False
    watch_error: str = ""
    moving: list[str] = field(
        default_factory=list
    )  # files the running sync is transferring
    rerun: bool = False  # "sync now" was asked while a sync was already running
    asked_for: bool = (
        False  # its next sync was asked for: it waits for nothing it needn't
    )
    stopping: bool = (
        False  # its running sync is winding down, and has no result to read
    )
    # Watches (watching.py): none missed, unless watch_pending passes are still adding them,
    # and since when every local change is seen (0: not now). Only a folder watched in full
    # may skip a timed check (probing.py)
    watch_complete: bool = False
    watch_pending: int = 0
    watched_since: float = 0.0  # time.monotonic(), as Cursor.at
    watch_retry_at: float = 0.0  # when to walk a folder watched only in part again
    # local's device and inode as last watched; None if its watches can't see every change
    local_id: tuple[int, int] | None = None
    # time.monotonic() since every watch also reports IN_MODIFY, only while a cursor is held
    modify_since: float = 0.0
    # The cloud's change cursor, in memory only: after a restart the first check is full, as
    # inotify saw nothing while guacd was down. next_cursor is taken for the next sync (empty
    # value: it couldn't be) and carried by it while it runs; cursor, once that one succeeded
    next_cursor: Cursor | None = None
    cursor: Cursor | None = None
    # The last sync that succeeded: last_sync also counts checks skipped since
    full_sync_at: float = 0.0
    # "probe", "cursor" or "list" (its Drive items, probing.MAX_LISTINGS) while the cloud is
    # asked. Taking a cursor holds a sync slot: the sync follows at once
    asking_cloud: str = ""
    # time.time() before which its Drive items aren't listed again: the last listing took
    # too long or was of no use (probing._will_list)
    list_again_at: float = 0.0


@dataclass
class SyncWorker:
    """The rclone process running one folder's bisync.

    bisync captures its log by redirecting rclone's global logger, so two bisyncs in one process
    mix their output (conflicts and errors land on the wrong folder) and can leave the log file
    pointing at a finished job's buffer. One process per running sync keeps each output its own.
    """

    proc: asyncio.subprocess.Process
    rcc: RcClient


def _resolve_onedrive(token_json: str) -> tuple[str | None, str | None]:
    try:
        token = json.loads(token_json).get("access_token")
        if not token:
            return None, None
        req = urllib.request.Request(
            "https://graph.microsoft.com/v1.0/me/drive",
            headers={"Authorization": f"Bearer {token}"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read(1 << 20).decode())
        return data.get("id"), data.get("driveType", "personal")
    except Exception:  # noqa: BLE001 - any failure means the drive can't be looked up
        return None, None


def _resolve_pcloud_host(token_json: str) -> str | None:
    """pCloud keeps US and EU accounts on different API hosts; find the one that knows the token."""
    try:
        token = json.loads(token_json).get("access_token")
    except (ValueError, AttributeError):
        return None
    if not token:
        return None
    for host in ("api.pcloud.com", "eapi.pcloud.com"):
        try:
            req = urllib.request.Request(
                f"https://{host}/userinfo", headers={"Authorization": f"Bearer {token}"}
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                if json.loads(resp.read(1 << 20).decode()).get("result") == 0:
                    return host
        except Exception:  # noqa: BLE001, S112 - any failure means "not this host"
            continue
    return None


def clean_remote_path(path: Any) -> str:
    parts = [
        p for p in str(path or "").replace("\\", "/").split("/") if p not in ("", ".")
    ]
    if any(p == ".." for p in parts):
        raise UserError("Paths cannot contain '..'")
    return "/".join(parts)


def clean_remote_name(name: Any) -> str:
    clean = "".join(c for c in str(name or "") if c.isalnum() or c in "-_").strip()
    if not clean:
        raise UserError("Give the drive a name (letters, digits, '-' and '_')")
    if clean.startswith("-"):
        raise UserError("Names cannot start with '-'")
    return clean


def _parse_conflicts(text: str) -> list[str]:
    out = []
    for line in text.splitlines():
        if "Renaming Path1 copy" in line or "Renaming Path2 copy" in line:
            target = line.rsplit(" - ", 1)[-1].strip()
            name = os.path.basename(target)
            if name and name not in out:
                out.append(util.neutralize_controls(name))
    return out


def _stats_speed(stats: dict[str, Any]) -> int:
    """Bytes per second of a core/stats answer.

    rclone leaves the per-file speeds empty for transfers driven by sync and bisync, so fall
    back to the group's average while something is moving.
    """
    moving = stats.get("transferring") or []
    per_file = sum(int(t.get("speedAvg") or 0) for t in moving)
    return int(per_file or (float(stats.get("speed") or 0) if moving else 0))


def _batch_result(r: Any) -> dict[str, Any] | RcError:
    """One entry of job/batch's results, as RcClient.call would have returned or raised it."""
    if not isinstance(r, dict):
        return {"result": r}
    if "error" in r and "status" in r:
        return RcError(str(r["error"]), int(r.get("status") or 0))
    return r


class Client:
    def __init__(self, writer: asyncio.StreamWriter):
        self.writer = writer

    def send(self, obj: Any) -> None:
        self.send_line(json.dumps(obj, separators=(",", ":")))

    def send_line(self, text: str) -> None:
        if self.writer.is_closing():
            return
        if self.writer.transport.get_write_buffer_size() > CLIENT_MAX_BUFFER:
            # A client that stopped reading must not grow our memory without bound
            self.writer.close()
            return
        self.writer.write(text.encode() + b"\n")
