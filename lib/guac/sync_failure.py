"""What a failed sync means, read from bisync's error and output, with no side effects.

The daemon acts on the answer (guac.daemon.syncing): it asks the user, waits for a lock,
retries once edits settle, repairs the listings with a resync, or tries again later.
"""

from dataclasses import dataclass, replace

from . import bisync, util


@dataclass(frozen=True)
class Run:
    """The sync that failed, and the folder it ran for."""

    remote: str
    path: str
    initialized: bool
    resync_reason: str
    was_resync: bool
    recovery_attempted: bool


@dataclass(frozen=True)
class Diagnosis:
    # attention: the user must act (code, message)
    # lock: another sync holds the folder (message)
    # changed: a file was saved again every time it was copied
    # repair: the listings are broken, so resync
    # retry: anything else, tried again later (kind, quick)
    action: str
    # The error as the user sees it
    detail: str
    # "rate" or "network" when bisync's critical error came from either
    transient: str = ""
    # The file saved while it was copied ("" when unnamed), when that is why it stopped
    changed: str | None = None
    # util.classify_error's network | rate | auth | other, once the specific causes are ruled out
    kind: str = ""
    code: str = ""
    message: str = ""
    # Sign-in expired with the listings set aside: resync once reconnected
    repair_after: bool = False
    # rclone says a retry may work soon
    quick: bool = False


def transient_failure(text: str) -> str:
    """ "rate" or "network" when bisync's critical error came from throttling or the network.

    bisync ends every critical error with "Must run --resync to recover", so that phrase alone
    doesn't mean the sync state is broken: a throttled or dropped listing only needs a retry.
    """
    critical = "\n".join(l for l in text.splitlines() if "critical error" in l.lower())
    kind = util.classify_error(critical) if critical else "other"
    return kind if kind in ("rate", "network") else ""


def changed_file(err: str, text: str) -> str | None:
    """The file saved again while the sync copied it, when that and nothing else stopped it."""
    # Without the tries bisync made again: an error a retry fixed isn't why it stopped
    last = bisync.drop_retried(text)
    changed = bisync.changed_under_sync(last, err)
    other = bisync.other_sync_error(last, err)
    if changed is None and not other:
        # A last try that only repeats the consequence ("not deleting files as there were IO
        # errors": bisync's retries through rc before the stats group fix). Then the earlier
        # tries are all there is to go by, for either kind of error
        changed = bisync.changed_under_sync(text, err)
        other = bisync.other_sync_error(text, err)
    return None if other else changed


def diagnose(err: str, text: str, run: Run) -> Diagnosis:
    """What stopped a sync. err is rclone's job error, text bisync's whole output."""
    critical = next(
        (
            line
            for line in (err + "\n" + text).splitlines()
            if "critical error:" in line.lower()
        ),
        "",
    )
    detail = util.clean_error(critical or err or text)
    blob = (err + "\n" + critical + "\n" + text[-6000:]).lower()
    transient = transient_failure(blob)
    # The whole output: the cause often comes long before the critical line
    changed = changed_file(err, text)
    seen = Diagnosis("", detail, transient, changed)
    repairing = run.resync_reason or not run.initialized

    def attention(code: str, message: str, **more) -> Diagnosis:
        return replace(seen, action="attention", code=code, message=message, **more)

    if (
        "run with --force" in blob
        or "too many deletes" in blob
        or "safety abort" in blob
    ):
        return attention(
            "safety",
            "Safety stop: most files changed or were deleted on one side. "
            + (
                "Check both copies, then choose Resync (restores, never deletes)."
                if repairing
                else "Check both copies, then choose Sync anyway (applies it) or Resync (restores, never deletes)."
            ),
        )
    if "cannot sync to an empty directory" in blob:
        return attention(
            "empty",
            "One side is empty, so nothing was synced. "
            "Resync restores files to the empty side."
            + ("" if repairing else " Sync anyway would empty the other side too."),
        )
    if "file name too long" in blob:
        return attention(
            "too_long",
            "The paths are too long for bisync's state files. "
            "Keep a folder higher up, or use a shorter local path.",
        )
    if "prior lock file found" in blob:
        return replace(
            seen,
            action="lock",
            message="Waiting for a previous sync to release its lock",
        )
    if "directory not found" in blob and run.path and run.remote.lower() in blob:
        return attention(
            "remote_missing",
            f"The cloud folder '{run.path}' was not found. It may have been moved or deleted.",
        )
    kind = transient or util.classify_error(blob)
    seen = replace(seen, kind=kind)
    if kind == "auth":
        return attention(
            "auth",
            "Sign-in expired or was revoked. Reconnect this account.",
            kind=kind,
            repair_after="must run --resync" in blob,
        )
    retried_elsewhere = kind in ("network", "rate")
    if not retried_elsewhere and changed is not None:
        return replace(seen, action="changed")
    if not retried_elsewhere and (
        run.was_resync
        or "must run --resync" in blob
        or "cannot find prior" in blob
        # --recover found the listings set aside and their backups don't match each other.
        # bisync calls it retryable, but every retry reads the same backups: a name stored
        # NFC in the cloud and NFD on disk fails this check for ever.
        or "path1 and path2 are out of sync" in blob
        or "md5 hash not found" in blob
    ):
        if run.was_resync or run.recovery_attempted:
            return attention(
                "resync_failed",
                "Could not repair the sync state: "
                + detail
                + ". Check both copies, then choose Resync to try again. Nothing will be deleted.",
                kind=kind,
            )
        return replace(seen, action="repair")
    return replace(
        seen,
        action="retry",
        quick="retryable" in blob or "please try again" in blob,
    )
