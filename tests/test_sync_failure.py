#!/usr/bin/env python3
"""What a failed sync means, decided from bisync's error and output alone.

python3 tests/test_sync_failure.py
"""

import sys
import unittest
from dataclasses import replace
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

from guac.sync_failure import Run, diagnose, transient_failure

ORDINARY = Run(
    remote="Drive",
    path="Notes",
    initialized=True,
    resync_reason="",
    was_resync=False,
    recovery_attempted=False,
)
ABORTED = "ERROR : Bisync aborted. Must run --resync to recover."
QUEUE = (
    "INFO  : - Path2             Do queued copies to                         - Path1"
)


def critical(message: str) -> str:
    return f"ERROR : Bisync critical error: {message}\n{ABORTED}"


class Diagnose(unittest.TestCase):
    def test_what_only_the_user_can_decide(self) -> None:
        cases = {
            "ERROR : Safety abort: too many deletes (>50%). Run with --force if desired.": "safety",
            critical("cannot sync to an empty directory"): "empty",
            critical("open listing: file name too long"): "too_long",
            critical("directory not found: Drive:Notes"): "remote_missing",
            critical("couldn't fetch token: invalid_grant"): "auth",
        }
        for text, code in cases.items():
            d = diagnose("", text, ORDINARY)
            self.assertEqual((d.action, d.code), ("attention", code), text)

    def test_a_safety_stop_offers_sync_anyway_only_to_an_ordinary_sync(self) -> None:
        text = "ERROR : Safety abort: too many deletes. Run with --force if desired."
        self.assertIn("Sync anyway", diagnose("", text, ORDINARY).message)
        repairing = replace(ORDINARY, resync_reason="recover")
        self.assertNotIn("Sync anyway", diagnose("", text, repairing).message)
        first = replace(ORDINARY, initialized=False)
        self.assertNotIn("Sync anyway", diagnose("", text, first).message)

    def test_a_missing_folder_of_another_remote_is_not_this_one(self) -> None:
        d = diagnose("", critical("directory not found: Other:Notes"), ORDINARY)
        self.assertEqual(d.action, "repair")

    def test_the_specific_causes_come_first(self) -> None:
        # A lock held by another sync explains the abort, whatever else the output says
        text = critical("prior lock file found: x.lck") + "\nERROR : invalid_grant"
        d = diagnose("", text, ORDINARY)
        self.assertEqual(
            (d.action, d.message),
            ("lock", "Waiting for a previous sync to release its lock"),
        )

    def test_sign_in_expired_mid_sync_repairs_once_reconnected(self) -> None:
        self.assertTrue(
            diagnose("", critical("oauth2: token expired"), ORDINARY).repair_after
        )
        plain = "ERROR : Bisync critical error: oauth2: token expired"
        self.assertFalse(diagnose("", plain, ORDINARY).repair_after)

    def test_a_file_saved_while_it_was_copied(self) -> None:
        text = (
            f"{QUEUE}\nERROR : a.md: corrupted on transfer: md5 hashes differ\n"
            + critical("corrupted on transfer: md5 hashes differ")
        )
        d = diagnose("", text, ORDINARY)
        self.assertEqual((d.action, d.changed), ("changed", "a.md"))

    def test_another_failure_in_the_same_sync_is_the_cause(self) -> None:
        text = (
            f"{QUEUE}\nERROR : a.md: corrupted on transfer: md5 hashes differ\n"
            "ERROR : b.md: Failed to copy: permission denied\n"
            + critical("corrupted on transfer: md5 hashes differ")
        )
        d = diagnose("", text, ORDINARY)
        self.assertIsNone(d.changed)
        self.assertEqual(
            d.action, "repair", "handled as it would be without the changing file"
        )

    def test_the_network_or_throttling_is_retried_never_repaired(self) -> None:
        offline = critical("dial tcp: lookup www.googleapis.com: no such host")
        throttled = critical("googleapi: Error 403: rateLimitExceeded")
        for text, kind in ((offline, "network"), (throttled, "rate")):
            d = diagnose("", text, ORDINARY)
            self.assertEqual(
                (d.action, d.kind, d.transient), ("retry", kind, kind), text
            )

    def test_broken_listings_are_repaired_once(self) -> None:
        for cause in (
            "cannot find prior Path1 or Path2 listings",
            "path1 and path2 are out of sync, run --resync to recover",
            "md5 hash not found in listing",
            "something odd",
        ):
            text = critical(cause)
            self.assertEqual(diagnose("", text, ORDINARY).action, "repair", cause)
            again = replace(ORDINARY, recovery_attempted=True)
            d = diagnose("", text, again)
            self.assertEqual((d.action, d.code), ("attention", "resync_failed"), cause)
            self.assertIn(d.detail, d.message)

    def test_a_failed_resync_asks_the_user(self) -> None:
        resync = replace(ORDINARY, was_resync=True)
        d = diagnose("", "ERROR : Bisync critical error: permission denied", resync)
        self.assertEqual((d.action, d.code), ("attention", "resync_failed"))

    def test_anything_else_is_tried_again(self) -> None:
        d = diagnose(
            "", "ERROR : Bisync critical error: something unexpected", ORDINARY
        )
        self.assertEqual((d.action, d.kind, d.quick), ("retry", "other", False))
        d = diagnose(
            "", "ERROR : Bisync critical error: upload failed, retryable", ORDINARY
        )
        self.assertTrue(d.quick)

    def test_the_detail_is_the_critical_line(self) -> None:
        text = "INFO  : lots of output\n" + critical("something unexpected")
        d = diagnose("bisync aborted", text, ORDINARY)
        self.assertIn("something unexpected", d.detail)


class TransientFailure(unittest.TestCase):
    def test_only_the_critical_line_counts(self) -> None:
        text = "ERROR : a.md: dial tcp: i/o timeout\n" + critical(
            "cannot find prior listings"
        )
        self.assertEqual(transient_failure(text), "")
        self.assertEqual(
            transient_failure(critical("dial tcp: i/o timeout")), "network"
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
