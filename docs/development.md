# Development

Install from a checkout with a symlink, so the shell loads your working tree:

```bash
./install.sh --link
```

Daemon changes need `systemctl --user restart guacamole.service`; widget (QML) changes need `omarchy restart shell`.

## Tests

```bash
tests/test_config.py   # settings, provider guides and client checks, path rules
python3 tests/test_install.py  # local installer lifecycle, ownership checks, retained user data
tests/test_daemon.py   # end-to-end: real FUSE mounts and bisync on throwaway local remotes (scenarios in tests/e2e_*.py)
python3 tests/test_recovery.py  # how a failed sync is read, and what the folder does next
python3 tests/test_scheduler.py  # when folders sync: settling edits, retries, sync now, pausing
python3 tests/test_offline.py  # working offline and coming back
python3 tests/test_real_bisync.py  # real local bisync jobs: files saved mid-upload, stopped syncs, a lost connection
python3 tests/test_widget.py  # the widget off-screen: recovery controls, the bar icon, one shared connection
python3 tests/test_bisync.py  # what guacd reads from bisync's output and listings
python3 tests/test_compiled_filters.py  # the merged rules rclone gets select what the user's rules select (real rclone lsf)
python3 tests/test_rclone_filters.py  # the compiled rules handed to bisync, and its md5 for them without a resync
python3 tests/test_sync_failure.py  # what a failed sync means, from its error and output
python3 tests/test_idle.py  # the work skipped while nothing changes
python3 tests/test_probing.py  # timed checks left out when neither the cloud nor this device changed
python3 tests/test_cloud_changes.py  # asking Drive and Dropbox what changed, with rclone.conf's tokens (no network)
python3 tests/test_drive_changes.py  # Drive's change feed, for the account or one folder
python3 tests/test_watching.py  # whether every directory of a kept folder is watched
python3 tests/test_ipc.py  # runtime ownership, daemon authentication, credential non-delivery and widget reconnects
python3 tests/test_security.py  # hostile terminal text, JSON preservation and atomic-write safety
```

The end-to-end suite runs `guacd` against two local rclone `alias` remotes in temporary directories, with its own rclone config. It covers:

- streaming and write-through, busy unmount, cleanup of empty mount folders;
- keeping folders local: syncing in both directions, deletions, conflicts, the safety stop and resync, and folders of one drive syncing in parallel;
- pausing a folder: no rclone runs while paused, edits on both sides wait, and resuming catches up with one normal sync;
- working offline: a drive waits for its uploads, then disconnects and keeps its own switch; no rclone runs for any folder, also after a restart; a new folder waits for its first sync; turning it off brings back only the drives that were on, catches up with one normal sync, lists nothing again after a quick trip, and leaves a paused folder paused;
- recent files;
- moving the stream and sync roots;
- recovery from an rclone crash, and taking over a foreign mount;
- path and client validation, logs, hostile cloud folder names on terminal and redirected output, and clean shutdown.

The recovery suite needs no FUSE mounts. It covers stopping a sync mid-transfer without losing its listings, also with the network gone or while shutting down, safety-stop Resync and Sync anyway, missing listings, failed and repeated repairs across restart, transient backoff, conflicts from failed jobs, working offline, a real HTTP remote losing its connection, keeping deletions and whole files after a transfer is cut, and the widget's controls, theme colors, offline switch and visibility while folder lists are closed. Real-job tests need rclone; the widget check needs Quickshell and `/usr/share/omarchy/shell`. Those sections are reported as skipped if their dependencies are unavailable.

## Formatting and checks

The Python code is formatted and checked with [ruff](https://docs.astral.sh/ruff/) and [ty](https://docs.astral.sh/ty/) (`uv tool install ruff ty`; settings in `pyproject.toml`):

```bash
ruff format && ruff check && ty check
```

## Screenshots

The screenshots in `docs/images` come from `docs/screenshots/render.py`, which runs the real widget off-screen against a demo `guacd` with made-up drives and folders (it needs Quickshell and the Omarchy shell).
