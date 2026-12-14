"""End-to-end scenarios: working offline, validation, terminal safety, moving roots, commands."""

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.e2e_sandbox import REPO, Sandbox, guac_cli, settle, sync_running, wait


def test_work_offline_roundtrip(sb: Sandbox) -> None:
    fid = sb._fid
    local = Path(sb.folder(fid)["local"])
    cloud = sb.remote_b / "docs"
    log = sb.tmp / "state" / "guacamole" / "daemon.log"
    wait(
        lambda: sb.folder(fid)["state"] == "synced", 30, "settled before going offline"
    )
    (sb.remote_b / "kept").mkdir()
    (sb.remote_b / "kept" / "seed.md").write_text("seed\n")
    paused = sb.ok("add_folder", remote="CloudB", path="kept")["id"]
    wait(lambda: sb.folder(paused)["state"] == "synced", 30, "second folder synced")
    sb.ok("pause_folder", id=paused, paused=True)
    streamed_b = sb.drive("CloudB")["stream"]
    sb.ok("stream", remote="CloudB", on=False)
    sb.ok("stream", remote="CloudA", on=True)
    mount = Path(sb.drive("CloudA")["mountPath"])

    def since(mark: int) -> str:
        return log.read_bytes()[mark:].decode(errors="replace")

    try:
        # Saved just before: inside the 5s write-back, so an upload holds the drive
        (mount / "last-save.txt").write_text("saved before leaving\n")
        r = guac_cli(sb, "offline", "on")
        assert r.returncode == 0 and "offline" in r.stdout, r.stdout + r.stderr
        assert "is on" in guac_cli(sb, "offline").stdout
        wait(
            lambda: (
                sb.drive("CloudA")["mountState"] == "mounted"
                and "still uploading" in sb.drive("CloudA")["error"]
            ),
            5,
            "the drive waits for its upload",
        )
        wait(lambda: sb.drive("CloudA")["mountState"] == "offline", 15, "disconnected")
        assert (sb.remote_a / "last-save.txt").exists(), "the upload went first"
        assert not os.path.ismount(mount) and not sb.drive("CloudA")["error"]
        assert sb.drive("CloudA")["stream"], "its own switch is kept"
        assert sb.drive("CloudB")["mountState"] == "off", "this one was off already"
        f = sb.folder(fid)
        assert f["state"] == "offline" and not f["paused"], f
        assert sb.folder(paused)["state"] == "paused", "a folder's own pause shows"
        mark = log.stat().st_size

        # Edits on both sides, and every way a sync is usually started
        (local / "one.md").write_text("doc one\nwritten on a plane\n")
        (local / "plane.md").write_text("new on a plane\n")
        (cloud / "cloud-side.md").write_text("new in the cloud\n")
        time.sleep(1.1)
        assert "offline" in sb.request("sync_now")["message"]
        r = guac_cli(sb, "sync", fid)
        assert r.returncode != 0 and "offline" in r.stderr, r.stdout + r.stderr
        wait(lambda: sb.folder(fid)["localChanges"], 10, "local edits noticed")
        deadline = time.monotonic() + 10  # well past the 4s debounce after local edits
        while time.monotonic() < deadline:
            assert not sync_running(sb, fid), "no rclone runs while working offline"
            time.sleep(0.2)
        r = guac_cli(sb, "status")
        assert "working offline" in r.stdout, r.stdout
        assert "offline, changes waiting" in r.stdout, r.stdout
        assert "○ offline" in r.stdout, r.stdout

        # Connecting is refused, and a drive can't be brought back behind the switch's back
        reply = sb.request("stream", remote="CloudB", on=True)
        assert not reply["ok"] and "offline" in reply["error"], reply
        assert not sb.drive("CloudB")["stream"]

        # A folder added now waits too, with nothing downloaded
        (sb.remote_b / "later").mkdir()
        (sb.remote_b / "later" / "file.md").write_text("later\n")
        added = sb.ok("add_folder", remote="CloudB", path="later")
        assert "go back online" in added["message"], added
        assert sb.folder(added["id"])["state"] == "offline"
        time.sleep(1)

        # It all outlives a restart: the switch, and knowing that changes wait
        sb.stop()
        sb.start()
        wait(lambda: sb.folder(fid)["state"] == "offline", 10, "still offline")
        assert sb.folder(fid)["localChanges"], "changes waiting are not forgotten"
        assert sb.folder(paused)["state"] == "paused"
        time.sleep(8)  # past the catch-up every folder gets after a start
        assert f"sync {fid} (" not in since(mark), since(mark)
        assert sb.drive("CloudA")["mountState"] == "offline", "no mount after a start"
        assert not os.path.ismount(mount)
        assert "written on a plane" not in (cloud / "one.md").read_text()
        assert not (cloud / "plane.md").exists()
        assert not (local / "cloud-side.md").exists()
        assert not (Path(added["local"]) / "file.md").exists()
    except BaseException:
        sb.ok("set_setting", key="work_offline", value=False)
        sb.ok("pause_folder", id=paused, paused=False)
        sb.ok("stream", remote="CloudA", on=False, force=True)
        sb.ok("stream", remote="CloudB", on=streamed_b)
        raise

    # Turned off: one ordinary bisync brings both sides together, and the pause stays
    mark = log.stat().st_size
    r = guac_cli(sb, "offline", "off")
    assert r.returncode == 0 and "catching up" in r.stdout, r.stdout + r.stderr
    assert "1 paused" in r.stdout, r.stdout
    try:
        wait(lambda: sb.drive("CloudA")["mounted"], 15, "the drive that was on is back")
        assert (mount / "last-save.txt").read_text() == "saved before leaving\n"
        assert sb.drive("CloudB")["mountState"] == "off", (
            "the one that was off stays off"
        )
        wait(lambda: f"sync {fid} done" in since(mark), 30, "catch-up sync")
        wait(lambda: (Path(added["local"]) / "file.md").exists(), 30, "first download")
        text = since(mark)
        catchup = text[: text.index(f"sync {fid} done")]
        # The new folder's first sync is a resync, as every first sync is
        starts = [l for l in catchup.splitlines() if f"sync {fid} (" in l]
        assert len(starts) == 1, catchup
        assert "[resync]" not in starts[0], "catching up is a normal sync"
        assert (cloud / "one.md").read_text() == "doc one\nwritten on a plane\n"
        assert (cloud / "plane.md").read_text() == "new on a plane\n"
        assert (local / "cloud-side.md").read_text() == "new in the cloud\n"
        assert sb.folder(paused)["state"] == "paused", "turning it off is not a resume"
        assert f"sync {paused} (" not in since(mark), since(mark)
        wait(lambda: sb.folder(fid)["state"] == "synced", 40, "settled after catch-up")
        settle(sb, fid)

        # A quick trip changes nothing, so a folder just synced isn't listed all over again
        mark = log.stat().st_size
        sb.ok("set_setting", key="work_offline", value=True)
        wait(lambda: not sb.drive("CloudA")["mounted"], 15, "offline again")
        sb.ok("set_setting", key="work_offline", value=False)
        wait(lambda: sb.drive("CloudA")["mounted"], 15, "back again")
        time.sleep(2)
        assert f"sync {fid} (" not in since(mark), since(mark)
        assert sb.folder(fid)["state"] == "synced"
    finally:
        # Left behind, they would take sync slots from the scenarios after this one
        sb.ok("remove_folder", id=paused)
        sb.ok("remove_folder", id=added["id"])
        sb.ok("stream", remote="CloudA", on=False, force=True)
        sb.ok("stream", remote="CloudB", on=streamed_b)


def test_validation(sb: Sandbox) -> None:
    for local, why in (
        (str(Path.home()), "whole home"),
        (str(sb.mnt / "x"), "inside the mount root"),
        ("/etc/x", "system"),
    ):
        reply = sb.request("add_folder", remote="CloudA", path="Photos", local=local)
        assert not reply["ok"], f"{why} must be refused"
    reply = sb.request("browse", remote="CloudA", path="../etc")
    assert not reply["ok"], "'..' must be refused"


def test_terminal_security(sb: Sandbox) -> None:
    # Real filesystem -> rclone -> daemon -> CLI, including a terminal stdout.
    from guac import util

    names = (
        "OSC\x1b]52;c;ZmFrZQ==\x07",
        "ST\x1b]52;c;ZmFrZQ==\x1b\\",
        "C1\x9d52;c;ZmFrZQ==\x9c",
        "CSI\x1b[2J\x1b[H",
        "lines\nforged\trow\r\x08\x7f",
        "bidi\u202ereversed\u202c",
        "普通 Résumé",
    )
    # rclone itself maps local C0/DEL names to control pictures. C1 and bidi
    # controls reach the daemon unchanged; the remote/mounted contract test in
    # test_security.py separately covers providers returning raw C0 controls.
    encoding = {code: chr(0x2400 + code) for code in range(32)}
    encoding[127] = "␡"
    remote_names = tuple(name.translate(encoding) for name in names)
    root = sb.remote_a / "security"
    root.mkdir()
    for name in names:
        (root / name / "child").mkdir(parents=True)
    try:
        entries = sb.ok("browse", remote="CloudA", path="security")["dirs"]
        assert {e["path"] for e in entries} == {
            f"security/{n}" for n in remote_names
        }, entries
        assert {e["name"] for e in entries} == {
            util.neutralize_controls(n) for n in names
        }, entries
        # A path containing controls still addresses the original folder.
        nested = sb.ok("browse", remote="CloudA", path=f"security/{names[2]}")["dirs"]
        assert [e["path"] for e in nested] == [f"security/{names[2]}/child"], nested
        expected = {util.neutralize_controls(f"security/{n}") for n in names}
        result = guac_cli(sb, "browse", "CloudA:security")
        assert result.returncode == 0 and set(result.stdout.splitlines()) == expected, (
            result
        )

        master, slave = os.openpty()
        try:
            result = subprocess.run(
                [
                    sys.executable,
                    str(REPO / "bin" / "guac"),
                    "browse",
                    "CloudA:security",
                ],
                env=sb.env,
                stdout=slave,
                stderr=subprocess.PIPE,
                timeout=60,
                check=False,
            )
        finally:
            os.close(slave)
        try:
            chunks = []
            while True:
                try:
                    chunk = os.read(master, 4096)
                except OSError as e:
                    if e.errno != 5:  # EIO: all slave descriptors have closed
                        raise
                    break
                if not chunk:
                    break
                chunks.append(chunk)
            output = b"".join(chunks).decode()
            assert result.returncode == 0 and set(output.splitlines()) == expected, (
                result,
                output,
            )
            assert "\x1b" not in output and "\x9d" not in output, repr(output)
        finally:
            os.close(master)
    finally:
        shutil.rmtree(root)


def test_move_roots(sb: Sandbox) -> None:
    sb.ok("stream", remote="CloudA", on=True)
    old_mp = Path(sb.drive("CloudA")["mountPath"])
    sb.ok("stream", remote="CloudB", on=False)
    stale = Path(sb.drive("CloudB")["mountPath"])  # not streamed: only an empty folder
    stale.mkdir(parents=True, exist_ok=True)
    new_root = sb.tmp / "m2"
    sb.ok("set_setting", key="mount_root", value=str(new_root))
    assert not stale.exists(), (
        "an unmounted drive's empty folder doesn't stay at the old root"
    )
    wait(
        lambda: (
            sb.drive("CloudA")["mounted"]
            and sb.drive("CloudA")["mountPath"] == str(new_root / "CloudA")
            and os.path.ismount(new_root / "CloudA")
        ),
        20,
        "drive moved to the new stream root",
    )
    assert not old_mp.exists(), "the old mount folder is cleaned up"
    assert (new_root / "CloudA" / "a.txt").read_text() == "hello A\n"
    # Stream and sync roots can't nest; siblings share a parent that "open" shows
    for key, value in (
        ("local_root", str(new_root / "x")),
        ("mount_root", str(sb.local_root / "x")),
    ):
        reply = sb.request("set_setting", key=key, value=value)
        assert not reply["ok"] and "separate" in reply["error"], reply
    assert sb.state()["cloudRoot"] == str(sb.tmp), "sibling roots: open their parent"
    sb.ok("set_setting", key="local_root", value=str(sb.tmp / "deeper" / "sync"))
    assert (sb.tmp / "deeper" / "sync").is_dir(), "the sync root is created right away"
    assert sb.state()["cloudRoot"] == str(new_root), (
        "unrelated roots: open the stream root"
    )
    sb.ok("set_setting", key="local_root", value=str(sb.local_root))
    third = sb.tmp / "m3"
    sb.ok("set_setting", key="mount_root", value=str(third))
    wait(
        lambda: sb.drive("CloudA")["mounted"] and os.path.ismount(third / "CloudA"),
        20,
        "drive moved again",
    )
    assert not (new_root / "CloudA").exists()


def test_commands(sb: Sandbox) -> None:
    guide = sb.ok("client_guide", provider="dropbox")["guide"]
    assert guide["provider"] == "dropbox" and guide["steps"] and guide["id"]["pattern"]
    for cmd, args in (
        ("client_guide", {"remote": "CloudA"}),
        ("dismiss_hint", {"remote": "CloudA", "code": "shared_app"}),
        (
            "set_client_id",
            {"remote": "CloudA", "client_id": "a" * 20, "client_secret": "b" * 20},
        ),
    ):
        reply = sb.request(cmd, **args)
        assert not reply["ok"], f"{cmd} must be refused for an alias remote"
    reply = sb.request(
        "add_oauth",
        name="Bad",
        provider="drive",
        client_id="nope",
        client_secret="x" * 20,
    )
    assert not reply["ok"] and reply.get("code") == "bad_client", reply
    assert not sb.state()["auth"]["busy"], "a rejected client never starts a sign-in"
    for source, name in (("daemon", "daemon.log"), ("rclone", "rclone.log")):
        data = sb.ok("log", source=source, lines=20)
        assert data["path"].endswith(name) and (data["lines"] or source == "rclone"), (
            source
        )
    # Replaced files are counted, so the widget can say when there are none
    backups = Path(sb.state()["paths"]["backups"])
    before = sb.state()["backupFiles"]
    (backups / "f0" / "2026-10-04").mkdir(parents=True, exist_ok=True)
    (backups / "f0" / "2026-10-04" / "old.md").write_text("old\n")
    wait(lambda: sb.state()["backupFiles"] == before + 1, 15, "backup counted")
