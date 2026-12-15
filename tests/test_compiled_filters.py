#!/usr/bin/env python3
"""The compiled filters rclone syncs with select exactly what the user's rules select.

The judge is rclone itself: `rclone lsf -R --filter-from` on a scratch tree, files and
directories, for the user's text and for its compiled copy. guacd's Matcher is a second check.

python3 tests/test_compiled_filters.py
"""

import os
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

from guac import config, filters
from guac.compiled_filters import MAX_LINE_BYTES, compile_rules, compiled_digest

# Names chosen to sit on the edges of the rules below: directories named like file patterns,
# the same name at the top and deeper, case, spaces, commas, braces and other characters
# rclone escapes.
FILES = [
    "a.tmp",
    "x/a.tmp",
    "x.tmp/inner.txt",
    "Thumbs.db",
    "THUMBS.DB",
    "sub/Thumbs.db/inside.txt",
    ".DS_Store",
    "._foo",
    "~$doc.docx",
    ".~lock.file.odt#",
    "notes~",
    "b.swp",
    ".goutputstream-ABC",
    ".obsidian/workspace.json",
    ".obsidian/workspace-mobile.json",
    ".obsidian/app.json",
    "deep/.obsidian/workspace.json",
    ".Trash-1000/files/a.txt",
    "sub/.Trash-1000/info/b",
    "docs/readme.md",
    "a/docs/readme.md",
    "top.txt",
    "a/top.txt",
    "dir/file",
    "a/dir/file",
    "keep/x.md",
    "keep/y.bak",
    "with space/file name.md",
    "comma,name.txt",
    "brace{1}.md",
    "paper.synctex(busy)",
    "hash#.txt",
    "doc.md",
    "y.bak",
    "z.TXT",
    "z.txt",
    " lead",
    "trail ",
    "café/ü.tmp",
    "a/b/c/d.tmp",
    "a/x/c/e.txt",
    ".claude/settings.json",
    "proj/.claude/x",
    ".git/config",
    "node_modules/p/index.js",
    "main1.pdf",
    "slides/main.pdf",
    "draft/report_1.pdf",
    "paper.aux",
    "paper.log",
    "AGENTS.md",
    "sub/AGENTS.md",
    "only-excluded/a.tmp",
    "dollar$.txt",
    "plus+caret^.txt",
]
EMPTY_DIRS = ["empty", "empty.tmp", "keep/empty", "docs/empty", ".claude/empty"]

# The per-folder lists people keep: the defaults plus their tools' leftovers
FOLDER_PATTERNS = filters.excludes_of(config.DEFAULT_FILTERS) + [
    "*.aux",
    "*.fdb_latexmk",
    "*.fls",
    "*.log",
    "*.out",
    "*.blg",
    "*.bcf",
    "*.bbl",
    "*.run.xml",
    "*.synctex.gz",
    "*.synctex(busy)",
    "*.xdv",
    "*.toc",
    "*.nav",
    "*.snm",
    "*.lof",
    "*.lot",
    "*-SAVE-ERROR",
    "AGENTS.md",
    "CLAUDE.md",
    ".claude/**",
    ".agents/**",
    "/docs/**",
    "draft/report_*.pdf",
    "slides/main.pdf",
    ".codex/**",
    "*.bak*",
    "/main[0-9]*.pdf",
]

ADVERSARIAL = {
    "interleaved": "- *.tmp\n+ x/a.tmp\n- *.swp\n- a.tmp\n+ keep/**\n- *.md\n- *.bak\n",
    "includes then exclude all": "+ *.md\n+ docs/\n- *\n- *.tmp\n",
    "bare star among others": "- *.tmp\n- *\n- *.swp\n",
    "dir rules": "- x.tmp/\n- *.tmp\n- Thumbs.db/\n- Thumbs.db\n- docs/\n- .claude/**\n",
    "anchors": "- /top.txt\n- /docs/**\n- /dir/\n- top.txt\n- /keep/*.md\n- /a/docs/**\n",
    "double stars": "- a/**/c/**\n- **/*.tmp\n- **\n- *.swp\n",
    "only double star first": "- /**\n- *.tmp\n",
    "braces and escapes": "- brace{1,2}.md\n- *.tmp\n- comma\\,name.txt\n- \\{x\n- *.swp\n",
    "brackets": "- [Tt]humbs.db\n- *.tmp\n- /main[0-9]*.pdf\n- [!a]*.md\n- *.log\n",
    "reset": "- *.tmp\n- *.md\n!\n- *.swp\n- *.bak\n",
    "comments and spacing": (
        "# a comment\n  - *.tmp  \n; another\n\n\t- *.swp\r\n-  lead\n- trail \n- *.md\n"
    ),
    "error line": "- *.tmp\nnot a rule\n- *.swp\n",
    "regex section": "- *.tmp\n- {{.*\\.bak}}\n- *.md\n",
    "duplicates": "- *.tmp\n- *.md\n- *.tmp\n- *.tmp\n",
    "case": "- *.TXT\n- THUMBS.DB\n- *.md\n",
    "include dirs": "+ keep/\n- *.md\n- *.bak\n+ /docs/**\n- *.tmp\n- docs/\n",
}

# Building blocks for random lists
GLOBS = [
    "*.tmp", "*.md", "*.bak", "*.swp", "*.TXT", "Thumbs.db", ".DS_Store", "._*", "~$*",
    ".~lock.*#", "*~", "*", "**", "/**", "x/", "x.tmp/", "Thumbs.db/", "docs/", "/docs/**",
    "docs/**", "/top.txt", "top.txt", "a/*/c/**", ".Trash-*/**", ".obsidian/workspace*.json",
    "keep/**", "/keep/", "with space/", "file name.md", "comma,name.txt", "comma\\,name.txt",
    "brace{1,2}.md", "{a,b}.tmp", "[Tt]humbs.db", "*.synctex(busy)", "hash#.txt", "*/**",
    "dollar$.txt", "plus+caret^.txt", "//x", "a//", "café/", "*.log", "/main[0-9]*.pdf",
    "**/*.tmp", "dir/", "/dir/", ".claude/**", "AGENTS.md", "only-excluded/**", "empty/",
]  # fmt: skip
ODD_LINES = ["!", "# comment", "; comment", "", "   ", "-  lead", "- \x0bvt", "+ docs/"]


def build_tree(root: Path) -> list[str]:
    """The tree on disk, and every path in it as rclone names them (directories with a /)."""
    every = set()
    for rel in FILES:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(rel)
        every.add(rel)
    for rel in EMPTY_DIRS:
        (root / rel).mkdir(parents=True, exist_ok=True)
        every.add(rel + "/")
    for rel in list(every):
        parts = rel.rstrip("/").split("/")
        every.update("/".join(parts[:i]) + "/" for i in range(1, len(parts)))
    return sorted(every)


def random_list(rng: random.Random, includes: bool = True) -> str:
    lines = []
    for _ in range(rng.randint(2, 14)):
        if includes and rng.random() < 0.08:
            lines.append(rng.choice(ODD_LINES))
        else:
            sign = "+" if includes and rng.random() < 0.2 else "-"
            lines.append(f"{sign} {rng.choice(GLOBS)}")
    return "\n".join(lines) + "\n"


def rule_lines(text: str) -> int:
    return sum(1 for line in text.split("\n") if line.lstrip().startswith(("- ", "+ ")))


class CompileTests(unittest.TestCase):
    def test_default_list_merges_to_two_rules(self) -> None:
        out = compile_rules(config.DEFAULT_FILTERS)
        self.assertEqual(rule_lines(config.DEFAULT_FILTERS), 19)
        self.assertEqual(rule_lines(out), 2)
        self.assertIn("- .Trash-*/**\n", out)

    def test_folder_list_merges_by_shape(self) -> None:
        out = compile_rules(filters.override_text(FOLDER_PATTERNS))
        self.assertEqual(rule_lines(out), 4)
        self.assertIn("- {.Trash-*,.claude,.agents,.codex}/**\n", out)
        self.assertIn("- /docs/**\n", out)
        self.assertIn("- /main[0-9]*.pdf\n", out)
        self.assertNotIn("- *.bak*\n", out, "merged with the other names")

    def test_never_merges_across_includes_resets_or_unknown_lines(self) -> None:
        for sep in ("+ keep/**", "!", "not a rule", "\x0b- *.bak"):
            with self.subTest(sep=sep):
                out = compile_rules(f"- *.tmp\n{sep}\n- *.swp\n")
                self.assertEqual(out.split("\n")[2:], ["- *.tmp", sep, "- *.swp", ""])

    def test_same_rules_same_text(self) -> None:
        text = filters.override_text(FOLDER_PATTERNS)
        self.assertEqual(compile_rules(text), compile_rules(text))
        self.assertEqual(compiled_digest(compile_rules(text)), filters.digest(text))
        self.assertEqual(compiled_digest(text), "", "not compiled")
        self.assertNotEqual(
            compile_rules(text), compile_rules(text + "- *.new\n"), "an edit shows"
        )

    def test_long_runs_stay_under_rclones_line_limit(self) -> None:
        patterns = [f"*.{'x' * 290}{i}" for i in range(filters.MAX_PATTERNS)]
        out = compile_rules(filters.override_text(patterns))
        self.assertGreater(rule_lines(out), 1)
        self.assertTrue(all(len(x.encode()) < 64 * 1024 for x in out.splitlines()))
        self.assertTrue(
            all(len(x.encode()) <= MAX_LINE_BYTES + 8 for x in out.splitlines())
        )


class MatcherAgrees(unittest.TestCase):
    """guacd's own reading of both texts: a second check, without rclone.

    Only for excludes, the rules the panel manages: the Matcher reads `+ dir/` as a file rule
    and stops at a rule it can't read, where rclone does neither."""

    @classmethod
    def setUpClass(cls) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cls.paths = build_tree(Path(tmp))

    def check(self, text: str) -> None:
        user, compiled = filters.Matcher(text), filters.Matcher(compile_rules(text))
        for rel in self.paths:
            is_dir = rel.endswith("/")
            self.assertEqual(
                user.ignored(rel.rstrip("/"), is_dir),
                compiled.ignored(rel.rstrip("/"), is_dir),
                f"{rel!r} with\n{text}",
            )

    def test_lists(self) -> None:
        self.check(config.DEFAULT_FILTERS)
        self.check(filters.override_text(FOLDER_PATTERNS))
        rng = random.Random(7)
        for _ in range(2000):
            self.check(random_list(rng, includes=False))


@unittest.skipUnless(shutil.which("rclone"), "the equivalence check needs rclone")
class RcloneAgrees(unittest.TestCase):
    """rclone lists the same files and directories with the user's rules and the compiled ones."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory(prefix="gcf-")
        root = Path(cls.tmp.name)
        cls.tree = root / "tree"
        build_tree(cls.tree)
        (root / "rclone.conf").touch()
        # Nothing of the user's rclone setup is read
        cls.env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(root),
            "RCLONE_CONFIG": str(root / "rclone.conf"),
        }

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def lsf(self, text: str) -> tuple[bool, list[str]]:
        with tempfile.NamedTemporaryFile(
            "w", dir=self.tmp.name, suffix=".txt"
        ) as rules:
            rules.write(text)
            rules.flush()
            run = subprocess.run(
                ["rclone", "lsf", "-R", "--filter-from", rules.name, str(self.tree)],
                capture_output=True,
                text=True,
                check=False,
                env=self.env,
                timeout=30,
            )
        return run.returncode == 0, sorted(run.stdout.splitlines())

    def check(self, *texts: str) -> None:
        # rclone starts in about 0.1 s: run the pairs side by side
        with ThreadPoolExecutor(8) as pool:
            user = pool.map(self.lsf, texts)
            compiled = pool.map(self.lsf, map(compile_rules, texts))
            for text, u, c in zip(texts, user, compiled):
                self.assertEqual(u, c, text)

    def test_the_tree_is_listed_whole_without_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.lsf(""), (True, build_tree(Path(tmp))))

    def test_default_list(self) -> None:
        self.check(config.DEFAULT_FILTERS)
        ok, listing = self.lsf(config.DEFAULT_FILTERS)
        self.assertTrue(ok)
        self.assertNotIn("a.tmp", listing, "the rules do exclude")

    def test_folder_list(self) -> None:
        self.check(filters.override_text(FOLDER_PATTERNS))

    def test_adversarial_lists(self) -> None:
        self.check(*ADVERSARIAL.values())

    def test_random_lists(self) -> None:
        rng = random.Random(11)
        self.check(*(random_list(rng) for _ in range(300)))


if __name__ == "__main__":
    unittest.main()
