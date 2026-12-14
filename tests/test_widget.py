#!/usr/bin/env python3
"""The widget's recovery controls, read from source and run off-screen in Quickshell.

python3 tests/test_widget.py
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.recovery_sandbox import (
    OMARCHY_SHELL,
    REPO,
)


class WidgetSource(unittest.TestCase):
    def test_theme_colors_never_use_the_bare_name(self) -> None:
        # QtQuick has its own Color singleton since Qt 6.12, which hides the shell's: under a
        # plain import every theme color is undefined, and the panel loses them silently
        bare = re.compile(r"(?<![\w.])Color\.[a-z]")
        files = [*(REPO / "ui").glob("*.qml"), REPO / "docs/screenshots/shots.qml"]
        for path in files:
            for number, line in enumerate(path.read_text().splitlines(), 1):
                self.assertIsNone(bare.search(line), f"{path.name}:{number}: {line}")

    def test_the_shared_service_reloads_with_the_plugin(self) -> None:
        # Omarchy keeps a keepLoaded service across plugin reloads: after an update, the new
        # widget would talk to the old Service.qml until the shell restarts
        manifest = json.loads((REPO / "manifest.json").read_text())
        self.assertIn("service", manifest["kinds"])
        self.assertNotIn("keepLoaded", manifest)


@unittest.skipUnless(
    shutil.which("qs") and OMARCHY_SHELL.is_dir(),
    "widget coverage needs Quickshell and the Omarchy shell",
)
class WidgetRecovery(unittest.TestCase):
    def test_existing_controls_and_visibility(self) -> None:
        self._run_offscreen("recovery_widget.qml", "RECOVERY_WIDGET")

    def test_bar_widget_shares_one_connection(self) -> None:
        self._run_offscreen("panel_widget.qml", "PANEL_WIDGET")

    def _run_offscreen(self, qml: str, marker: str) -> None:
        with tempfile.TemporaryDirectory(prefix="gw-") as directory:
            root = Path(directory)
            shell = root / "shell"
            shell.mkdir()
            shutil.copy(REPO / "tests" / qml, shell / "shell.qml")
            (shell / "Commons").symlink_to(OMARCHY_SHELL / "Commons")
            # Omarchy's own kit, but for the panel, which needs layer shell: a stand-in
            ui = shell / "Ui"
            ui.mkdir()
            for path in (OMARCHY_SHELL / "Ui").iterdir():
                stub = REPO / "tests" / "stub_ui" / path.name
                (ui / path.name).symlink_to(stub if stub.exists() else path)
            (shell / "gui").symlink_to(REPO / "ui")
            runtime = root / "run"
            runtime.mkdir(mode=0o700)
            env = dict(os.environ)
            original_runtime = env.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
            # Quickshell requires a visible Wayland socket even with Qt's offscreen platform.
            env["WAYLAND_DISPLAY"] = str(
                Path(original_runtime) / env.get("WAYLAND_DISPLAY", "wayland-1")
            )
            env.update(
                {
                    "XDG_RUNTIME_DIR": str(runtime),
                    "XDG_CONFIG_HOME": str(root / "cfg"),
                    "XDG_STATE_HOME": str(root / "state"),
                    "XDG_CACHE_HOME": str(root / "cache"),
                    "QT_QPA_PLATFORM": "offscreen",
                }
            )
            result = subprocess.run(
                ["qs", "-p", str(shell / "shell.qml")],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, output)
            self.assertIn(f"{marker}_PASS", output, output)
            self.assertNotIn(f"{marker}_FAIL", output, output)


if __name__ == "__main__":
    unittest.main(verbosity=2)
