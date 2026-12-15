"""Timed checks skipped when nothing changed: the cloud's change feed says so for the cloud,
inotify for this device. A check costs a full listing of both sides; asking costs one call."""

import asyncio
import logging
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any

from .. import cloud_changes, drive_changes
from .common import Cursor, Folder
from .core import DaemonCore
from .fsops import _watches_see_all

if TYPE_CHECKING:
    from . import Daemon

log = logging.getLogger("guac")

# However quiet the probes, a folder is listed in full this often: no feed is trusted forever
FULL_CHECK_MAX = 6 * 3600.0
CLOUD_TIMEOUT = 10.0  # longer, and the check runs in full rather than wait
# A probe reading a busy Drive's pages one after another stops after this, well within
# CLOUD_TIMEOUT: the rest count as a change, and the probes' slot it holds is free again
PROBE_READING = 5.0
# Listing a Drive folder's items, a few seconds per thousand: longer, and its next probe goes
# by the whole Drive. The largest kept so far, about 6000 items, took 16-18 s
LIST_TIMEOUT = 60.0
# How often a listing under way is asked whether it is still wanted: the page it waits for
# may take long, and the sync it holds up need not wait for it
LIST_POLL = 0.25
# Listings under way at once. They hold no sync slot (a sync of local edits never waits for
# one, the folder's own or another's), nor a probe's
MAX_LISTINGS = 2


class ProbingMixin(DaemonCore):
    def _cloud_account(self, remote: str) -> cloud_changes.Account | None:
        """The remote's change feed, if it is a plain Drive or Dropbox remote."""
        rtype = self.remotes.get(remote, {}).get("type")
        if rtype not in cloud_changes.KINDS or not self.rclone_config_path:
            return None
        acct = self._cloud_accounts.get(remote)
        if acct is None or acct.conf_path != self.rclone_config_path:
            acct = cloud_changes.Account(self.rclone_config_path, remote)
            self._cloud_accounts[remote] = acct
        try:
            return acct if acct.supported() else None
        except Exception as e:  # noqa: BLE001 - whatever is in the file, the scheduler lives
            if remote not in self._cloud_unreadable:
                self._cloud_unreadable.add(remote)
                log.info(
                    "%s: rclone.conf can't be read for change checks (%s); "
                    "its folders are checked in full",
                    remote,
                    type(e).__name__,
                )
            return None

    def _may_skip(self: "Daemon", f: Folder, now: float) -> bool:
        """Whether f's check is left out if the cloud reports no change since its last full
        sync. Only a routine check, with nothing waiting, and with every local change seen:
        each directory watched since before that sync began."""
        c = f.cursor
        return bool(
            c
            and c.value
            and 0 < f.watched_since <= c.at
            and 0 < f.modify_since <= c.at
            and f.initialized
            and not (
                self._sync_held(f)
                or f.resync_reason
                or f.force_next
                or f.dirty_since
                or f.dirty_during_run
                or f.job_id
                or f.error
                or f.attention
                or f.backoff
            )
            and f.retry_at <= now
            and 0 <= now - f.full_sync_at < FULL_CHECK_MAX
        )

    def _forget_cursor(self, f: Folder) -> None:
        """Something happened that the cursor can't vouch for (a write, a temp name the
        folder may sync, rules that changed, a sync asked for): the next check runs in full,
        also once a sync under way ends."""
        f.cursor = f.next_cursor = None

    def _wants_cursor(self, f: Folder) -> bool:
        """Whether a cursor is taken before f's next sync. Not for a retry: the cloud may
        well be what failed."""
        return f.next_cursor is None and bool(f.watched_since) and not f.backoff

    def _ask_cloud_first(self: "Daemon", f: Folder, now: float) -> str:
        """For a folder due to sync: "probe" or "cursor" if the cloud is asked first, in the
        background, else "". A probe may make the check unneeded; a cursor taken before a
        sync lets the next check ask. The scheduler is woken when the answer is in."""
        # Without a network the sync just starts, and waits as it does. A folder inotify
        # can't vouch for (local_id None) never skips: nothing to ask either
        if not self.online or f.local_id is None:
            return ""
        if self._may_skip(f, now):
            kind = "probe"
        elif self._wants_cursor(f):
            kind = "cursor"
        else:
            return ""
        acct = self._cloud_account(f.remote)
        if acct is None:
            return ""
        f.asking_cloud = kind
        self._spawn(self._ask_cloud(f, acct))
        return kind

    async def _ask_cloud(
        self: "Daemon", f: Folder, acct: cloud_changes.Account
    ) -> None:
        try:
            if f.asking_cloud == "probe" and await self._probe(f, acct):
                return
            # Removed, paused or offline while the probe was out: nothing more is asked
            if (
                self.folders.get(f.id) is f
                and self.online
                and not self._sync_held(f)
                and self._wants_cursor(f)
            ):
                f.asking_cloud = "cursor"
                # Before `at`: from then on a write forgets it
                self._watch_modify(f, True)
                at = time.monotonic()
                try:
                    f.next_cursor = Cursor(await self._cloud(acct.take, f.path), at)
                except Exception as e:  # noqa: BLE001 - whatever it was, the sync runs
                    log.info(
                        "sync %s: could not note where the cloud stands (%s); "
                        "its next check is in full",
                        f.id,
                        _reason(e),
                    )
                    f.next_cursor = Cursor("", at)
                cursor = f.next_cursor
                if cursor.value and self._will_list(f):
                    f.asking_cloud = "list"  # its sync slot free meanwhile
                    cursor.ids = await self._list_ids(f, cursor, acct)
                    if f.next_cursor is None:
                        # Forgotten while it listed (a write, a sync asked for): the sync
                        # goes now, and its next check in full. Not another cursor, and
                        # another listing, for every write of a file held open
                        f.next_cursor = Cursor("", at)
        finally:
            f.asking_cloud = ""
            self.wake()

    def _will_list(self, f: Folder) -> bool:
        """Whether f's Drive items are listed after its cursor is taken, for its next probe
        to count their changes only, not any in the Drive. That takes seconds: only a routine
        check waits for it, not local edits, a sync asked for, a first sync or a resync.
        Nor more than MAX_LISTINGS at once: the rest keep the account-wide rule, this time.
        Nor a folder whose last listing took too long or was of no use, for FULL_CHECK_MAX:
        each try would cost its sync a wait, and Drive calls, for nothing. A Dropbox cursor
        is for the folder already."""
        return (
            self.remotes.get(f.remote, {}).get("type") == "drive"
            and f.initialized
            and not (f.dirty_since or f.asked_for or f.resync_reason or f.force_next)
            and f.list_again_at <= time.time()
            and sum(g.asking_cloud == "list" for g in self.folders.values())
            < MAX_LISTINGS
        )

    async def _list_ids(
        self: "Daemon", f: Folder, cursor: Cursor, acct: cloud_changes.Account
    ) -> drive_changes.FolderIds | None:
        """f's Drive items, for cursor, or None: its next probe then goes by the whole Drive.
        A local edit or cursor forgotten ends the listing, so that the sync it holds up
        starts, and so does f removed, paused or offline: no sync follows."""
        started = time.monotonic()
        deadline = started + LIST_TIMEOUT

        def unwanted() -> bool:
            return bool(
                f.dirty_since
                or f.next_cursor is not cursor
                or self.folders.get(f.id) is not f
                or self._sync_held(f)
            )

        def give_up() -> bool:  # asked from the listing's thread, between pages
            return unwanted() or time.monotonic() > deadline

        # Not in the probes' two slots either: none waits its turn behind it
        listing = asyncio.ensure_future(
            self._cloud(
                acct.folder_ids, f.path, give_up, timeout=LIST_TIMEOUT, pooled=False
            )
        )
        try:
            # Not waited for once unwanted: its thread ends at the next page
            while not (await asyncio.wait({listing}, timeout=LIST_POLL))[0]:
                if unwanted():
                    return None
            ids = listing.result()
            # Edited in its last wait: what the sync uploads now isn't listed
            if unwanted():
                return None
            if ids is None:  # a shortcut, a name not unique: not for hours, either
                f.list_again_at = time.time() + FULL_CHECK_MAX
        except Exception as e:  # noqa: BLE001 - whatever it was, the sync runs
            if not unwanted():
                too_long = isinstance(e, asyncio.TimeoutError) or (
                    time.monotonic() > deadline
                )
                log.info(
                    "sync %s: could not list its items in Drive (%s); its next check "
                    "runs if anything in the Drive changed%s",
                    f.id,
                    _reason(e, LIST_TIMEOUT),
                    ", and it isn't listed again for 6 h" if too_long else "",
                )
                if too_long:
                    f.list_again_at = time.time() + FULL_CHECK_MAX
            return None
        finally:
            listing.cancel()  # nothing, once it is done
        log.debug(
            "sync %s: Drive items listed in %.1f s: %s",
            f.id,
            time.monotonic() - started,
            len(ids.inside) if ids else "of no use (shortcut, name not unique)",
        )
        return ids

    async def _probe(self: "Daemon", f: Folder, acct: cloud_changes.Account) -> bool:
        """Whether f's check was skipped."""
        cursor = f.cursor
        if cursor is None or not await self._inotify_sees_all(f):
            return False
        started = time.monotonic()
        try:
            new = await self._cloud(
                acct.probe,
                cursor.value,
                cursor.ids,
                lambda: time.monotonic() - started > PROBE_READING,
            )
        except Exception as e:  # noqa: BLE001 - whatever it was, the check runs in full
            log.info(
                "sync %s: the cloud could not say what changed (%s); checking in full",
                f.id,
                _reason(e),
            )
            # Nor would it give a new cursor now: the sync starts without waiting for one
            f.next_cursor = f.next_cursor or Cursor("", time.monotonic())
            new = None
        if f.cursor is not cursor:
            return False  # forgotten meanwhile
        if not new:
            f.cursor = None
            return False
        # It moves on, but keeps when it was first taken: what vouches for the local side
        # must be older than that
        f.cursor = Cursor(new, cursor.at, cursor.ids)
        if not await self._inotify_sees_all(f):  # again, right before skipping
            return False
        now = time.time()
        # Anything may have happened while it waited: an edit, a sync asked for, removal
        if self.folders.get(f.id) is not f or not self._may_skip(f, now):
            return False
        f.next_due = now + self.cfg["sync_interval_min"] * 60
        # What the panel shows: checked, and found nothing to do. The full listing it measures
        # its next forced check from (full_sync_at) stays where it was
        f.last_sync, f.last_changes = now, 0
        log.info(
            "sync %s: no changes in the cloud or on this device, check skipped", f.id
        )
        self.mark()
        return True

    async def _inotify_sees_all(self: "Daemon", f: Folder) -> bool:
        """Whether f's watches still see every change in f.local. If not, the cursor goes.
        If the answer was no, rather than none in time, the folder now at that path is
        watched anew."""
        try:
            if f.local_id and await self.fs(
                _watches_see_all, f.local, f.local_id, timeout=2
            ):
                return True
        except asyncio.TimeoutError:
            f.cursor = None
            return False
        f.cursor = None
        self._unwatch_folder(f.id)
        self._watch_folder(f)
        return False

    async def _cloud(
        self,
        fn: Callable[..., Any],
        *args: Any,
        timeout: float | None = None,
        pooled: bool = True,
    ) -> Any:
        """A call to the cloud on a thread of its own, given up on after CLOUD_TIMEOUT unless
        timeout says otherwise. Pooled, it waits for one of the two slots probes share. The
        thread is in no thread pool: fs_pool's timeouts mean a folder is missing, and Python
        waits for a pool's threads before it exits, so a call that hangs (DNS ignores
        timeouts) would hold up guacd's."""
        loop = asyncio.get_running_loop()
        answer: asyncio.Future[Any] = loop.create_future()

        def settle(result: Any, error: Exception | None) -> None:
            if answer.done():
                return
            if error is None:
                answer.set_result(result)
            else:
                answer.set_exception(error)

        def run() -> None:
            with self._cloud_slots if pooled else nullcontext():
                if answer.done() or self._stop.is_set():
                    return  # given up on while it waited its turn
                try:
                    result, error = fn(*args), None
                except Exception as e:  # noqa: BLE001 - handed to the caller
                    result, error = None, e
            try:
                loop.call_soon_threadsafe(settle, result, error)
            except RuntimeError:
                pass  # the loop is closed: guacd is exiting

        threading.Thread(target=run, name="cloud", daemon=True).start()
        return await asyncio.wait_for(
            answer, CLOUD_TIMEOUT if timeout is None else timeout
        )


def _reason(e: BaseException, timeout: float | None = None) -> str:
    """Safe to log: cloud_changes errors carry no secrets, anything else only its kind. A
    call given up on says after how long: CLOUD_TIMEOUT unless timeout says otherwise."""
    if isinstance(e, cloud_changes.CloudError):
        return str(e)
    if isinstance(e, asyncio.TimeoutError):
        return f"no answer in {CLOUD_TIMEOUT if timeout is None else timeout:.0f} s"
    return type(e).__name__
