#!/usr/bin/env python3
"""The widget's recovery controls, read from source and run off-screen in Quickshell.

python3 tests/test_widget.py
"""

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


@unittest.skipUnless(
    shutil.which("qs") and OMARCHY_SHELL.is_dir(),
    "widget coverage needs Quickshell and the Omarchy shell",
)
class WidgetRecovery(unittest.TestCase):
    def test_existing_controls_and_visibility(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gw-") as directory:
            root = Path(directory)
            shell = root / "shell"
            shell.mkdir()
            shutil.copy(REPO / "tests" / "recovery_widget.qml", shell / "shell.qml")
            for name in ("Commons", "Ui"):
                (shell / name).symlink_to(OMARCHY_SHELL / name)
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
            self.assertIn("RECOVERY_WIDGET_PASS", output, output)
            self.assertNotIn("RECOVERY_WIDGET_FAIL", output, output)


if __name__ == "__main__":
    unittest.main(verbosity=2)
