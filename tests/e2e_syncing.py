"""End-to-end scenarios: folders kept local, from syncing and excludes to pausing and conflicts."""

import json
import re
import subprocess
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.e2e_sandbox import Sandbox, guac_cli, settle, sync_running, wait


def test_keep_local_sync(sb: Sandbox) -> None:
    # Created by guacd at startup, while it also sets up its private socket
    assert sb.local_root.stat().st_mode & 0o777 == 0o755, "the sync root must be usable"
    data = sb.ok("add_folder", remote="CloudB", path="docs")
    fid, local = data["id"], Path(data["local"])
    wait(lambda: sb.folder(fid)["state"] in ("synced", "changes"), 20, "first sync")
    assert (local / "sub" / "two.md").read_text() == "deep\n"

    # A local edit reaches the cloud within seconds, without asking
    (local / "one.md").write_text("doc one\nedited locally\n")
    (local / "sub" / "four.md").write_text("new local file\n")
    wait(
        lambda: "edited locally" in (sb.remote_b / "docs" / "one.md").read_text(),
        20,
        "local edit uploaded",
    )
    wait(
        lambda: (sb.remote_b / "docs" / "sub" / "four.md").exists(),
        10,
        "new local file uploaded",
    )

    # A cloud edit arrives on the next sync
    (sb.remote_b / "docs" / "sub" / "two.md").write_text("deep\ncloud edit\n")
    time.sleep(1.1)
    sb.ok("sync_now", id=fid)
    wait(
        lambda: "cloud edit" in (local / "sub" / "two.md").read_text(),
        20,
        "cloud edit downloaded",
    )

    # A single deletion propagates (bisync's 50% safety threshold isn't hit)
    time.sleep(1)
    (local / "sub" / "three.md").unlink()
    wait(
        lambda: not (sb.remote_b / "docs" / "sub" / "three.md").exists(),
        20,
        "deletion propagated",
    )
    sb._fid = fid  # for the following scenarios


def test_folder_alias(sb: Sandbox) -> None:
    fid = sb._fid
    f = sb.folder(fid)
    assert f["name"] == f["defaultName"] == "docs" and f["label"] == "", f
    sb.ok("set_folder", id=fid, label="  Team docs  ")
    f = sb.folder(fid)
    assert f["name"] == f["label"] == "Team docs" and f["defaultName"] == "docs", f
    cfg_file = sb.tmp / "cfg" / "guacamole" / "config.json"
    spec = json.loads(cfg_file.read_text())["remotes"]["CloudB"]["folders"][0]
    assert spec["label"] == "Team docs", "the alias is saved"

    # The CLI sets it, finds the folder by it and shows it
    def guac(*argv: str) -> subprocess.CompletedProcess:
        return guac_cli(sb, *argv)

    r = guac("alias", "CloudB:docs", "Shared notes")
    assert r.returncode == 0, r.stderr
    assert sb.folder(fid)["name"] == "Shared notes"
    r = guac("pause", "Shared notes")
    assert r.returncode == 0 and sb.folder(fid)["paused"], r.stderr
    r = guac("resume", "Shared notes")
    assert r.returncode == 0 and not sb.folder(fid)["paused"], r.stderr
    r = guac("status")
    assert r.returncode == 0 and "Shared notes docs → " in r.stdout, r.stdout

    # Empty, or the folder's own name, falls back to the folder's name
    r = guac("alias", "Shared notes")
    assert r.returncode == 0, r.stderr
    f = sb.folder(fid)
    assert f["name"] == "docs" and f["label"] == "", f
    sb.ok("set_folder", id=fid, label="docs")
    assert sb.folder(fid)["label"] == ""
    spec = json.loads(cfg_file.read_text())["remotes"]["CloudB"]["folders"][0]
    assert spec["label"] is None, "a cleared alias isn't saved"
    reply = sb.request("set_folder", id="nope", label="x")
    assert not reply["ok"], "an unknown folder is refused"


def test_excludes(sb: Sandbox) -> None:
    fid = sb._fid
    local = Path(sb.folder(fid)["local"])
    cloud = sb.remote_b / "docs"
    log = sb.tmp / "state" / "guacamole" / "daemon.log"
    filters_txt = sb.tmp / "cfg" / "guacamole" / "filters.txt"
    cfg_file = sb.tmp / "cfg" / "guacamole" / "config.json"
    original = filters_txt.read_text()
    glob = sb.state()["filters"]["excludes"]
    assert "*.tmp" in glob and ".DS_Store" in glob, glob

    def settle() -> None:
        wait(lambda: sb.folder(fid)["state"] == "synced", 40, "settled")

    def resynced(mark: int) -> bool:
        return (
            re.search(rf"sync {fid} \(.*\) started \[resync\]", log.read_text()[mark:])
            is not None
        )

    def stays_quiet(mark: int) -> None:
        time.sleep(7)  # past the 4s debounce
        assert not sb.folder(fid)["localChanges"], "a never-synced file woke the syncer"
        assert f"sync {fid} (" not in log.read_text()[mark:], "a sync started"

    try:
        settle()
        # Global list: saved into filters.txt, comments kept, one safe resync
        mark = len(log.read_text())
        data = sb.ok("set_excludes", patterns=glob + ["*.log"])
        assert data["excludes"][-1] == "*.log"
        assert "# rclone filter syntax" in filters_txt.read_text()
        assert filters_txt.read_text().rstrip().endswith("- *.log")
        wait(lambda: resynced(mark), 20, "resync after a global change")
        settle()

        # Excluded both ways, and never wakes the syncer
        mark = len(log.read_text())
        (local / "debug.log").write_text("local only\n")
        (local / "sub" / "deep.log").write_text("local only\n")
        stays_quiet(mark)
        (cloud / "server.log").write_text("cloud only\n")
        time.sleep(1.1)
        sb.ok("sync_now", id=fid)
        time.sleep(1)
        settle()
        assert (
            not (cloud / "debug.log").exists() and not (local / "server.log").exists()
        )

        # A folder's own list replaces the global one: *.log syncs again, *.bak doesn't
        mark = len(log.read_text())
        assert sb.request("set_excludes", id=fid, patterns=["[oops"])["ok"] is False
        sb.ok("set_excludes", id=fid, patterns=["*.bak", "- *.bak", " *.old "])
        assert sb.folder(fid)["excludes"] == ["*.bak", "*.old"]
        spec = json.loads(cfg_file.read_text())["remotes"]["CloudB"]["folders"][0]
        assert spec["excludes"] == ["*.bak", "*.old"], spec
        wait(lambda: resynced(mark), 20, "resync after the folder's own list")
        wait(lambda: (cloud / "debug.log").exists(), 20, "no longer excluded: uploaded")
        wait(
            lambda: (local / "server.log").exists(),
            20,
            "no longer excluded: downloaded",
        )
        settle()
        mark = len(log.read_text())
        (local / "draft.bak").write_text("local only\n")
        stays_quiet(mark)

        # Empty falls back to global; the resync deletes nothing
        mark = len(log.read_text())
        r = guac_cli(sb, "exclude", fid, "--global")
        assert r.returncode == 0 and "global" in r.stdout, r.stdout + r.stderr
        assert sb.folder(fid)["excludes"] == []
        spec = json.loads(cfg_file.read_text())["remotes"]["CloudB"]["folders"][0]
        assert spec["excludes"] is None, spec
        wait(lambda: resynced(mark), 20, "resync back on the global list")
        settle()
        assert (cloud / "debug.log").exists() and (local / "draft.bak").exists()
        r = guac_cli(sb, "exclude", fid, "--add", "*.psd")
        assert r.returncode == 0, r.stderr
        own = sb.folder(fid)["excludes"]
        assert own[-1] == "*.psd" and "*.log" in own, (
            "a first change starts from global"
        )
        r = guac_cli(sb, "exclude", fid)
        assert r.returncode == 0 and "own list" in r.stdout and "*.psd" in r.stdout
        sb.ok("set_excludes", id=fid, patterns=[])
        settle()

        # filters.txt edited by hand still works
        mark = len(log.read_text())
        filters_txt.write_text(filters_txt.read_text() + "- *.raw\n")
        wait(lambda: "*.raw" in sb.state()["filters"]["excludes"], 20, "hand edit read")
        wait(lambda: resynced(mark), 20, "resync after a hand edit")
        settle()
    finally:
        sb.request("set_excludes", id=fid, patterns=[])
        filters_txt.write_text(original)
        wait(lambda: "*.raw" not in sb.state()["filters"]["excludes"], 20, "restored")
        for p in (
            local / "debug.log",
            local / "sub" / "deep.log",
            local / "server.log",
            local / "draft.bak",
            cloud / "debug.log",
            cloud / "server.log",
            cloud / "draft.bak",
            cloud / "sub" / "deep.log",
        ):
            p.unlink(missing_ok=True)
        time.sleep(1.1)
        sb.request("sync_now", id=fid)
        settle()
        time.sleep(11)  # the follow-up sync after a sync's own writes, then quiet
        settle()


def test_paused_roundtrip(sb: Sandbox) -> None:
    fid = sb._fid
    local = Path(sb.folder(fid)["local"])
    cloud = sb.remote_b / "docs"
    log = sb.tmp / "state" / "guacamole" / "daemon.log"
    wait(lambda: sb.folder(fid)["state"] == "synced", 30, "settled before pausing")

    try:
        r = guac_cli(sb, "pause", fid)
        assert r.returncode == 0 and "Paused" in r.stdout, r.stdout + r.stderr
        f = sb.folder(fid)
        assert f["paused"] and f["state"] == "paused" and not f["localChanges"], f
        mark = log.stat().st_size

        # Offline work: edits on both sides, and every way a sync is usually started
        (local / "one.md").write_text("doc one\nwritten offline\n")
        (local / "offline.md").write_text("new while paused\n")
        (cloud / "sub" / "two.md").write_text("deep\ncloud edit while paused\n")
        (cloud / "cloud-new.md").write_text("new in the cloud\n")
        time.sleep(1.1)
        assert "paused" in sb.request("sync_now")["message"]
        r = guac_cli(sb, "sync", fid)
        assert r.returncode != 0 and "paused" in r.stderr, r.stdout + r.stderr
        wait(lambda: sb.folder(fid)["localChanges"], 10, "local edits noticed")
        deadline = time.monotonic() + 10  # well past the 4s debounce after local edits
        while time.monotonic() < deadline:
            assert not sync_running(sb, fid), "no rclone runs for a paused folder"
            time.sleep(0.2)
        since = log.read_bytes()[mark:].decode(errors="replace")
        assert f"sync {fid} (" not in since, since
        assert "written offline" not in (cloud / "one.md").read_text()
        assert (
            not (cloud / "offline.md").exists()
            and not (local / "cloud-new.md").exists()
        )
        assert "while paused" not in (local / "sub" / "two.md").read_text()
        assert sb.folder(fid)["state"] == "paused"
        r = guac_cli(sb, "status")
        assert "paused, changes waiting" in r.stdout, r.stdout
    except BaseException:
        sb.request("pause_folder", id=fid, paused=False)
        raise

    # Resume: one ordinary bisync (no resync, no force) brings both sides together
    mark = log.stat().st_size
    r = guac_cli(sb, "resume", fid)
    assert r.returncode == 0 and "catching up" in r.stdout, r.stdout + r.stderr

    def since_mark() -> str:
        return log.read_bytes()[mark:].decode(errors="replace")

    wait(lambda: f"sync {fid} done" in since_mark(), 30, "catch-up sync")
    text = since_mark()
    catchup = text[: text.index(f"sync {fid} done")]
    assert catchup.count(f"sync {fid} (") == 1, catchup
    assert "[resync]" not in catchup, "catching up is a normal sync"
    assert (cloud / "one.md").read_text() == "doc one\nwritten offline\n"
    assert (cloud / "offline.md").read_text() == "new while paused\n"
    assert (local / "sub" / "two.md").read_text() == "deep\ncloud edit while paused\n"
    assert (local / "cloud-new.md").read_text() == "new in the cloud\n"
    assert not list(local.rglob("*.conflict*")), "nothing conflicted"
    f = sb.folder(fid)
    assert not f["paused"] and f["state"] in ("synced", "changes", "syncing"), f
    wait(lambda: sb.folder(fid)["state"] == "synced", 40, "settled after catch-up")
    settle(sb, fid)


def test_pause_while_syncing(sb: Sandbox) -> None:
    (sb.remote_b / "bulk").mkdir()
    (sb.remote_b / "bulk" / "seed.md").write_text("seed\n")
    fid = sb.ok("add_folder", remote="CloudB", path="bulk")["id"]
    wait(lambda: sb.folder(fid)["state"] == "synced", 30, "first sync")
    local = Path(sb.folder(fid)["local"])
    log = sb.tmp / "state" / "guacamole" / "daemon.log"
    for i in range(3000):
        (sb.remote_b / "bulk" / f"f{i}.txt").write_text(f"{i}\n")
    time.sleep(1.1)
    mark = log.stat().st_size
    sb.ok("sync_now", id=fid)
    wait(lambda: sync_running(sb, fid), 10, "sync started")

    # The sync under way ends normally (stopping bisync part way would force a resync)
    reply = sb.request("pause_folder", id=fid, paused=True)
    assert reply["ok"] and "once the sync under way ends" in reply["message"], reply
    wait(lambda: sb.folder(fid)["state"] == "paused", 60, "sync finished, then paused")
    assert len(list(local.glob("f*.txt"))) == 3000
    (local / "edited-offline.txt").write_text("offline\n")
    time.sleep(8)
    text = log.read_bytes()[mark:].decode(errors="replace")
    assert text.count(f"sync {fid} (") == 1, "nothing starts after pausing"
    assert not sync_running(sb, fid)
    assert not (sb.remote_b / "bulk" / "edited-offline.txt").exists()

    mark = log.stat().st_size
    sb.ok("pause_folder", id=fid, paused=False)
    wait(
        lambda: (sb.remote_b / "bulk" / "edited-offline.txt").exists(),
        30,
        "caught up after resuming",
    )
    wait(lambda: sb.folder(fid)["state"] == "synced", 30, "settled after catch-up")
    text = log.read_bytes()[mark:].decode(errors="replace")
    assert "[resync]" not in text and "failed" not in text, text
    sb.ok("remove_folder", id=fid)


def test_conflict(sb: Sandbox) -> None:
    fid = sb._fid
    local = Path(sb.folder(fid)["local"])
    wait(lambda: sb.folder(fid)["state"] == "synced", 30, "settled before conflict")
    (sb.remote_b / "docs" / "one.md").write_text("cloud version\n")
    time.sleep(1.2)
    (local / "one.md").write_text("local version\n")
    wait(lambda: sb.folder(fid)["conflictCount"] > 0, 30, "conflict detected")
    assert (local / "one.md").read_text() == "local version\n", "the newer side wins"
    loser = local / "one.conflict1.md"
    assert loser.exists() and loser.read_text() == "cloud version\n", (
        "the other version is kept with its extension"
    )
    wait(
        lambda: (sb.remote_b / "docs" / "one.conflict1.md").exists(),
        15,
        "conflict copy synced to the cloud",
    )


def test_safety_stop(sb: Sandbox) -> None:
    fid = sb._fid
    local = Path(sb.folder(fid)["local"])
    wait(lambda: sb.folder(fid)["state"] == "synced", 30, "settled before mass delete")
    before = sorted(p.name for p in (sb.remote_b / "docs").rglob("*") if p.is_file())
    for p in list(local.rglob("*")):
        if p.is_file():
            p.unlink()
    wait(lambda: sb.folder(fid)["state"] == "attention", 30, "safety stop")
    assert sb.folder(fid)["attentionCode"] in ("safety", "empty"), sb.folder(fid)
    after = sorted(p.name for p in (sb.remote_b / "docs").rglob("*") if p.is_file())
    assert after == before, (
        "nothing may be deleted in the cloud by a mass local deletion"
    )
    sb.ok("resolve", id=fid, action="resync")
    wait(
        lambda: sorted(p.name for p in local.rglob("*") if p.is_file()) == before,
        30,
        "resync restored files",
    )


def test_parallel_sync(sb: Sandbox) -> None:
    names = ("par1", "par2")
    for name in names:
        (sb.remote_b / name).mkdir()
        # A few files, so changing one isn't bisync's "all files were changed" safety stop
        for doc in ("shared.md", "a.md", "b.md"):
            (sb.remote_b / name / doc).write_text("start\n")
    ids = [sb.ok("add_folder", remote="CloudB", path=name)["id"] for name in names]
    for fid in ids:
        wait(lambda fid=fid: sb.folder(fid)["state"] == "synced", 30, "first sync")
    locals_ = [Path(sb.folder(fid)["local"]) for fid in ids]

    # Enough new files that each sync is still running when the other starts
    for name in names:
        for i in range(400):
            (sb.remote_b / name / f"f{i}.txt").write_text(f"{name} {i}\n")
    # A conflict in par1 only: it must not be reported on par2
    (sb.remote_b / "par1" / "shared.md").write_text("cloud version\n")
    time.sleep(1.2)
    log = sb.tmp / "state" / "guacamole" / "daemon.log"
    mark = log.stat().st_size
    (locals_[0] / "shared.md").write_text("local version\n")
    sb.ok("sync_now")

    def since_mark() -> str:
        return log.read_bytes()[mark:].decode(errors="replace")

    wait(
        lambda: all(f"sync {fid} done" in since_mark() for fid in ids),
        60,
        "both folders synced",
    )
    text = since_mark()
    first_done = min(text.index(f"sync {fid} done") for fid in ids)
    assert all(text.index(f"sync {fid} (CloudB:") < first_done for fid in ids), (
        "folders of the same drive sync at the same time"
    )
    wait(
        lambda: sb.folder(ids[0])["conflictCount"] > 0, 15, "conflict reported on par1"
    )
    assert sb.folder(ids[1])["conflictCount"] == 0, (
        "par1's conflict must not be reported on par2"
    )
    for local in locals_:
        assert len(list(local.glob("f*.txt"))) == 400, local
    wait(
        lambda: (
            not list((sb.run / "guacamole").glob("sync-*.sock"))
            and subprocess.run(
                [
                    "pgrep",
                    "-f",
                    f"rclone rcd --rc-addr=unix://{sb.run}/guacamole/sync-",
                ],
                capture_output=True,
                check=False,
            ).returncode
            != 0
        ),
        30,
        "each sync's rclone process ends with it",
    )
    for fid in ids:
        sb.ok("remove_folder", id=fid)


def test_remove_folder_keeps_files(sb: Sandbox) -> None:
    fid = sb._fid
    local = Path(sb.folder(fid)["local"])
    sb.ok("remove_folder", id=fid)
    assert local.is_dir() and any(local.rglob("*.md")), (
        "local files stay when a folder stops syncing"
    )
    assert all(f["id"] != fid for d in sb.state()["drives"] for f in d["folders"])
