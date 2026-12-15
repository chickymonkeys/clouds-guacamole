"""guacd: the Clouds Guacamole background service.

One long-running process per user that:
  * runs one `rclone rcd` hosting every mount, plus a short-lived `rclone rcd` per running sync,
    talking to them over private unix sockets (no rclone process is ever spawned for a status
    check);
  * streams drives with a tuned VFS cache and keeps chosen folders on this device with
    `bisync`, triggered by local changes (inotify), a timer, and resume-from-suspend;
  * pushes state to the bar widget over its own unix socket only when something changed.
"""

import asyncio
import copy
import fcntl
import logging
import logging.handlers
import os
import sys

from .. import paths, util
from ..sync_failure import transient_failure as _transient_failure
from .accounts import AccountsMixin
from .browsing import BrowsingMixin
from .commands import CommandsMixin
from .common import (
    CHANGED_MAX_BACKOFF,
    CHANGED_RETRY,
    DEBOUNCE,
    MAX_DIRTY_WAIT,
    Drive,
    Folder,
    SyncWorker,
    UserError,
    _parse_conflicts,
    _stats_speed,
    clean_remote_name,
    clean_remote_path,
)
from .core import DaemonCore
from .engine import EngineMixin
from .mounts import MountsMixin
from .periodic import PeriodicMixin
from .probing import ProbingMixin
from .state import StateMixin
from .syncing import SyncingMixin
from .watching import WatchingMixin

log = logging.getLogger("guac")

__all__ = [
    "CHANGED_MAX_BACKOFF",
    "CHANGED_RETRY",
    "DEBOUNCE",
    "MAX_DIRTY_WAIT",
    "Daemon",
    "Drive",
    "Folder",
    "SyncWorker",
    "UserError",
    "_SafeLogFormatter",
    "_parse_conflicts",
    "_setup_logging",
    "_stats_speed",
    "_transient_failure",
    "clean_remote_name",
    "clean_remote_path",
    "main",
    "util",
]


class Daemon(
    EngineMixin,
    MountsMixin,
    SyncingMixin,
    ProbingMixin,
    WatchingMixin,
    PeriodicMixin,
    StateMixin,
    CommandsMixin,
    BrowsingMixin,
    AccountsMixin,
    DaemonCore,
):
    """guacd: one per user, serving the widget and the CLI over a socket."""


class _SafeLogFormatter(logging.Formatter):
    def formatMessage(self, record: logging.LogRecord) -> str:
        # Keep the entire entry header and message on one physical line.
        return util.neutralize_controls(super().formatMessage(record))

    def format(self, record: logging.LogRecord) -> str:
        # Tracebacks and stack dumps remain readable. Mark every continuation so
        # exception text cannot impersonate a new timestamped entry. Work on a
        # copy: logging caches message/exception text on records shared by handlers.
        text = super().format(copy.copy(record))
        return util.neutralize_controls(text, multiline=True).replace("\n", "\n    | ")


def _setup_logging(verbose: bool) -> None:
    paths.ensure_private_dir(paths.state_dir())
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = _SafeLogFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    fh = logging.handlers.RotatingFileHandler(
        paths.daemon_log(), maxBytes=1 << 20, backupCount=1, encoding="utf-8"
    )
    fh.setFormatter(fmt)
    root.addHandler(fh)
    try:
        os.chmod(paths.daemon_log(), 0o600)
    except OSError:
        pass
    if sys.stderr and (sys.stderr.isatty() or os.environ.get("JOURNAL_STREAM")):
        sh = logging.StreamHandler()
        sh.setFormatter(_SafeLogFormatter("%(levelname)s %(name)s: %(message)s"))
        root.addHandler(sh)


def main(verbose: bool = False) -> int:
    paths.ensure_runtime_dir()
    lock_fd = os.open(paths.daemon_lock(), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("guacd is already running", file=sys.stderr)
        return 0
    _setup_logging(verbose)
    try:
        return asyncio.run(Daemon().run())
    finally:
        os.close(lock_fd)
