"""The end-to-end sandbox: guacd against two local rclone alias remotes in throwaway
directories, and the helpers its scenarios share.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.dont_write_bytecode = True


REPO = Path(__file__).resolve().parents[1]


class Sandbox:
    def __init__(self) -> None:
        uid = os.getuid()
        self.tmp = Path(tempfile.mkdtemp(prefix="guac-test-"))
        # Sockets and bisync's session names need short paths: keep those in the runtime dir
        base = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}")
        self.run = Path(tempfile.mkdtemp(prefix="gt", dir=base))
        for name in ("remoteA", "remoteB", "state", "mnt"):
            (self.tmp / name).mkdir()
        (self.run / "st").symlink_to(self.tmp / "state")
        (self.run / "mn").symlink_to(self.tmp / "mnt")
        self.remote_a = self.tmp / "remoteA"
        self.remote_b = self.tmp / "remoteB"
        self.local_root = self.tmp / "local"
        self.mnt = self.run / "mn"
        (self.run / "rA").symlink_to(self.remote_a)
        (self.run / "rB").symlink_to(self.remote_b)
        (self.remote_a / "Photos").mkdir()
        (self.remote_a / "a.txt").write_text("hello A\n")
        (self.remote_a / "Photos" / "p.jpg").write_text("pic\n")
        (self.remote_b / "docs" / "sub").mkdir(parents=True)
        (self.remote_b / "docs" / "one.md").write_text("doc one\n")
        (self.remote_b / "docs" / "sub" / "two.md").write_text("deep\n")
        (self.remote_b / "docs" / "sub" / "three.md").write_text("three\n")
        conf = self.tmp / "rclone.conf"
        conf.write_text(
            f"[CloudA]\ntype = alias\nremote = {self.run}/rA\n\n[CloudB]\ntype = alias\nremote = {self.run}/rB\n"
        )
        cfg_dir = self.tmp / "cfg" / "guacamole"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "config.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "mount_root": str(self.mnt),
                    "local_root": str(self.local_root),
                    "notifications": False,
                    "remotes": {},
                }
            )
        )
        self.env = dict(os.environ)
        self.env.update(
            {
                "XDG_CONFIG_HOME": str(self.tmp / "cfg"),
                "XDG_STATE_HOME": str(self.run / "st"),
                "XDG_CACHE_HOME": str(self.tmp / "cache"),
                "XDG_RUNTIME_DIR": str(self.run),
                "RCLONE_CONFIG": str(conf),
            }
        )
        os.environ.update(self.env)
        sys.path.insert(0, str(REPO / "lib"))
        self.proc = None
        self._fid = (
            ""  # the folder test_keep_local_sync keeps, for the scenarios after it
        )

    def start(self) -> None:
        # The daemon keeps its own copy of the descriptor
        with open(self.tmp / "daemon.out", "ab") as log:
            self.proc = subprocess.Popen(
                [sys.executable, str(REPO / "bin" / "guac"), "daemon", "-v"],
                env=self.env,
                stdout=log,
                stderr=log,
                start_new_session=True,
            )
        wait(lambda: self.state()["engine"]["state"] == "running", 20, "daemon ready")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                self.request("shutdown")
            except Exception:  # noqa: BLE001
                self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(30)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def cleanup(self, keep: bool = False) -> None:
        self.stop()
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            mp = line.split()[4]
            if mp.startswith((str(self.tmp), str(self.run))):
                subprocess.run(
                    ["fusermount3", "-uz", mp], capture_output=True, check=False
                )
        shutil.rmtree(self.run, ignore_errors=True)
        if not keep:
            shutil.rmtree(self.tmp, ignore_errors=True)

    def conn(self):
        from guac import client

        return client.Connection(timeout=30)

    def state(self) -> dict:
        try:
            c = self.conn()
        except Exception:  # noqa: BLE001
            return {"engine": {"state": "down"}, "drives": []}
        try:
            return c.first_state()
        finally:
            c.close()

    def request(self, cmd: str, **args) -> dict:
        c = self.conn()
        try:
            return c.request(cmd, args, timeout=120)
        finally:
            c.close()

    def ok(self, cmd: str, **args) -> dict:
        reply = self.request(cmd, **args)
        assert reply.get("ok"), f"{cmd} failed: {reply.get('error')}"
        return reply.get("data") or {}

    def drive(self, name: str) -> dict:
        return next(d for d in self.state()["drives"] if d["name"] == name)

    def folder(self, fid: str) -> dict:
        for d in self.state()["drives"]:
            for f in d["folders"]:
                if f["id"] == fid:
                    return f
        raise KeyError(fid)


def wait(cond, timeout: float, what: str, interval: float = 0.2):
    deadline = time.monotonic() + timeout
    last_err = None
    while time.monotonic() < deadline:
        try:
            value = cond()
            if value:
                return value
        except Exception as e:  # noqa: BLE001
            last_err = e
        time.sleep(interval)
    raise AssertionError(
        f"timed out waiting for {what}" + (f" ({last_err})" if last_err else "")
    )


def guac_cli(sb: Sandbox, *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(REPO / "bin" / "guac"), *argv],
        env=sb.env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def sync_running(sb: Sandbox, fid: str) -> bool:
    return (sb.run / "guacamole" / f"sync-{fid}.sock").exists()


def settle(sb: Sandbox, fid: str, quiet: float = 12.0) -> None:
    """Wait out the follow-up check a sync's own downloads schedule, so the next scenario
    doesn't race it."""
    log = sb.tmp / "state" / "guacamole" / "daemon.log"

    def lines() -> int:
        return log.read_text(errors="replace").count(f"sync {fid} ")

    seen, since = lines(), time.monotonic()
    deadline = since + 60
    while time.monotonic() - since < quiet or sync_running(sb, fid):
        assert time.monotonic() < deadline, "folder never went quiet"
        time.sleep(0.3)
        if (n := lines()) != seen:
            seen, since = n, time.monotonic()
