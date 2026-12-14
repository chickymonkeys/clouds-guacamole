#!/usr/bin/env python3
"""End-to-end test of guacd against local rclone "alias" remotes.

Everything runs in throwaway directories with its own rclone config, so your real drives,
~/Cloud and rclone.conf are never touched. Needs rclone and FUSE (fusermount3).

    tests/test_daemon.py            # run all scenarios
    tests/test_daemon.py -k sync    # only scenarios whose name contains "sync"
"""

import argparse
import shutil
import sys
import time
import traceback
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.e2e_misc import (
    test_commands,
    test_move_roots,
    test_terminal_security,
    test_validation,
    test_work_offline_roundtrip,
)
from tests.e2e_sandbox import Sandbox
from tests.e2e_streaming import (
    test_busy_unmount,
    test_engine_recovery,
    test_recent,
    test_shutdown_unmounts,
    test_stream,
    test_takeover,
)
from tests.e2e_syncing import (
    test_conflict,
    test_excludes,
    test_folder_alias,
    test_keep_local_sync,
    test_parallel_sync,
    test_pause_while_syncing,
    test_paused_roundtrip,
    test_remove_folder_keeps_files,
    test_safety_stop,
)

SCENARIOS = [
    test_stream,
    test_busy_unmount,
    test_keep_local_sync,
    test_folder_alias,
    test_excludes,
    test_paused_roundtrip,
    test_pause_while_syncing,
    test_work_offline_roundtrip,
    test_conflict,
    test_safety_stop,
    test_recent,
    test_engine_recovery,
    test_takeover,
    test_parallel_sync,
    test_remove_folder_keeps_files,
    test_validation,
    test_terminal_security,
    test_move_roots,
    test_commands,
    test_shutdown_unmounts,
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "-k", default="", help="only run scenarios whose name contains this"
    )
    args = ap.parse_args()
    if not shutil.which("rclone") or not shutil.which("fusermount3"):
        print("SKIP: needs rclone and fusermount3")
        return 0
    sb = Sandbox()
    failed = 0
    try:
        sb.start()
        for scenario in SCENARIOS:
            name = scenario.__name__
            if args.k and not any(k in name for k in args.k.split(",")):
                continue
            t0 = time.monotonic()
            try:
                scenario(sb)
                print(f"PASS {name} ({time.monotonic() - t0:.1f}s)")
            except Exception:  # noqa: BLE001
                failed += 1
                print(f"FAIL {name}")
                traceback.print_exc()
    finally:
        if failed:
            print(f"logs kept in {sb.tmp}/state/guacamole/ (daemon.log, rclone.log)")
        sb.cleanup(keep=bool(failed))
    print("OK" if not failed else f"{failed} FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
