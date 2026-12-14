"""End-to-end scenarios: streaming drives, the engine, taking over and shutting down."""

import os
import subprocess
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.e2e_sandbox import Sandbox, wait

# --------------------------------------------------------------------------- scenarios


def test_stream(sb: Sandbox) -> None:
    sb.ok("stream", remote="CloudA", on=True)
    mp = Path(sb.drive("CloudA")["mountPath"])
    assert (mp / "a.txt").read_text() == "hello A\n"
    (mp / "new.txt").write_text("via mount\n")
    wait(lambda: (sb.remote_a / "new.txt").exists(), 15, "write-through upload")
    sb.ok("stream", remote="CloudA", on=False)
    assert not os.path.ismount(mp)
    assert not mp.exists(), "the empty mount folder is removed after unmounting"


def test_busy_unmount(sb: Sandbox) -> None:
    sb.ok("stream", remote="CloudA", on=True)
    mp = sb.drive("CloudA")["mountPath"]
    holder = subprocess.Popen(["sleep", "30"], cwd=mp)
    try:
        reply = sb.request("stream", remote="CloudA", on=False)
        assert not reply["ok"] and reply.get("code") == "busy", reply
        assert sb.drive("CloudA")["mounted"], (
            "a refused unmount must leave the drive mounted"
        )
        assert sb.drive("CloudA")["stream"], (
            "a refused unmount must keep the drive marked as streaming"
        )
        sb.ok("stream", remote="CloudA", on=False, force=True)
    finally:
        holder.kill()
        holder.wait()
    wait(lambda: not os.path.ismount(mp), 10, "lazy unmount")


def test_recent(sb: Sandbox) -> None:
    sb.ok("stream", remote="CloudA", on=True)
    mp = Path(sb.drive("CloudA")["mountPath"])
    (mp / "Photos" / "p.jpg").read_text()
    sb.ok("touch")
    wait(
        lambda: any(
            r["where"] == "stream" and r["name"] == "p.jpg"
            for r in sb.state()["recent"]
        ),
        20,
        "file opened through the mount listed as recent",
    )
    assert any(r["where"] == "local" for r in sb.state()["recent"]), (
        "local folder files listed as recent"
    )


def test_engine_recovery(sb: Sandbox) -> None:
    sb.ok("stream", remote="CloudA", on=True)
    mp = Path(sb.drive("CloudA")["mountPath"])
    subprocess.run(
        ["pkill", "-f", f"rclone rcd --rc-addr=unix://{sb.run}"], check=False
    )
    # Until guacd notices, its last state still says "mounted": judge by the mount itself
    wait(
        lambda: (
            sb.state()["engine"]["state"] != "running"
            or not sb.drive("CloudA")["mounted"]
        ),
        10,
        "crash noticed",
    )
    wait(
        lambda: (
            sb.state()["engine"]["state"] == "running"
            and sb.drive("CloudA")["mounted"]
            and (mp / "a.txt").read_text() == "hello A\n"
        ),
        30,
        "rclone restarted and drive remounted",
    )


def test_takeover(sb: Sandbox) -> None:
    sb.ok("stream", remote="CloudB", on=False)
    mp = Path(sb.drive("CloudB")["mountPath"])
    mp.mkdir(parents=True, exist_ok=True)
    # The resolved path: rclone's own --daemon readiness check doesn't follow symlinks
    subprocess.run(
        ["rclone", "mount", "CloudB:", os.path.realpath(mp), "--daemon"],
        env=sb.env,
        check=True,
    )
    reply = sb.request("stream", remote="CloudB", on=True)
    assert not reply["ok"] and sb.drive("CloudB")["mountState"] == "foreign", reply
    sb.ok("takeover", remote="CloudB")
    assert sb.drive("CloudB")["mounted"]
    wait(
        lambda: (
            subprocess.run(
                ["pgrep", "-f", f"rclone mount CloudB: {os.path.realpath(mp)}"],
                capture_output=True,
                check=False,
            ).returncode
            != 0
        ),
        10,
        "the other rclone mount exited",
    )


def test_shutdown_unmounts(sb: Sandbox) -> None:
    sb.ok("stream", remote="CloudA", on=True)
    mp = sb.drive("CloudA")["mountPath"]
    sb.stop()
    assert not os.path.ismount(mp), "stopping guacd unmounts its drives"
    assert (
        subprocess.run(
            ["pgrep", "-f", f"rclone rcd --rc-addr=unix://{sb.run}"],
            capture_output=True,
            check=False,
        ).returncode
        != 0
    ), "rclone stops with guacd"
    sb.start()
    wait(
        lambda: sb.drive("CloudA")["mounted"],
        20,
        "streaming state restored after restart",
    )
