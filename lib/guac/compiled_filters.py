"""The filter rules rclone syncs with: the user's rules, with excludes merged into fewer lines.

rclone turns every rule into a regular expression and tries the rules in order on every path it
lists, local paths twice. Seventeen file-name rules mean seventeen regex searches per path;
`- {a,b,...}` is one. The user's text stays the source: filters.txt, the panel, the CLI and
guacd's own Matcher all read it unchanged. Only rclone gets this compiled copy.

Why it matches exactly the same paths (rclone v1.76.0, fs/filter/glob.go, rules.go, filter.go):

- rclone reads a filters file line by line (split at \\n, one trailing \\r dropped, then
  trimmed of any Unicode space). Blank lines and lines starting with # or ; are skipped. `!`
  clears the rules, `- glob` and `+ glob` add one, and any other line is an error. Here only
  spaces and tabs are trimmed, so a line is taken for a comment, a blank or an exclude only
  where rclone reads it the same way. Any other line is copied as it is and ends the run of
  excludes: this can merge less than rclone would allow, never differently. (guacd compiles
  only text that is exactly the file's bytes; see daemon/fsops.py _rclone_filters.)
- The first matching rule decides. Inside a run of `-` rules any match excludes, so the order
  inside the run doesn't matter. Members can be regrouped, as long as no other kind of line
  between them is crossed.
- A glob becomes `(^|/)`, or `^` when it starts with /, then each character on its own, then
  `$`. `*` is `[^/]*`, `**` is `.*`, `?` is `[^/]`, and regex characters are escaped. Only `\\`,
  `[...]`, `{`, `}` and `,` depend on their neighbours. So for globs without those,
  `{g1,...,gn}` becomes `(r1|...|rn)`, where ri is what gi alone becomes. `(^|/)(r1|...|rn)$`
  matches a path exactly when some `(^|/)ri$` does, because concatenation distributes over
  alternation. The same holds with a / before the braces or `/**` after them, as long as every
  member has it.
- An exclude is a file rule, and also a directory rule when its glob has `**`. `- g/` is read
  as `- g/**`. A merged group has members that all end in `/**`, so the group goes in both lists
  like each member did, or members with no `**`, so the group is a file rule only. `- *` alone
  also excludes every directory, which `{*,...}` would not, so it's copied as it is.
- `+` rules also choose which directories rclone reads (addDirGlobs, UsesDirectoryFilters), so
  they're copied as they are.
- rclone drops a rule identical to an earlier one. Such a rule can never match first, so this
  changes nothing either way.
- Merged lines stay well under rclone's 64 KiB line limit.

tests/test_compiled_filters.py checks this against real `rclone lsf` listings.
"""

import re

from .filters import digest

HEADER = (
    "# Compiled by Guacamole from rules with md5 {}: the same rules in fewer lines, for rclone.\n"
    "# Edit filters.txt or the folder's own list instead: this file is rewritten from them.\n"
)
_HEADER_DIGEST = re.compile(re.escape(HEADER.split("{}")[0]) + "([0-9a-f]{32})")

# `- glob`, as rclone reads it once the line is trimmed. A glob with other whitespace at an end
# doesn't match and is copied as it is.
_EXCLUDE = re.compile(r"[ \t]*- (\S(?:.*\S)?)[ \t]*")
# Characters whose meaning depends on their neighbours, so they can't go inside braces
_CONTEXTUAL = frozenset("\\[]{},")
MAX_LINE_BYTES = 16 * 1024


class _Group:
    """Excludes of one shape in one run: `- <anchor>{stem,...}<tail>`."""

    def __init__(self, anchor: str, tail: str, line: str) -> None:
        self.anchor, self.tail, self.line = anchor, tail, line
        self.stems: dict[str, None] = {}

    def lines(self) -> list[str]:
        if len(self.stems) == 1:
            return [self.line]
        out: list[list[str]] = [[]]
        size = 0
        for stem in self.stems:
            n = len(stem.encode()) + 1
            if out[-1] and size + n > MAX_LINE_BYTES:
                out.append([])
                size = 0
            out[-1].append(stem)
            size += n
        return [f"- {self.anchor}{{{','.join(stems)}}}{self.tail}" for stems in out]


def _shape(glob: str) -> tuple[str, str, str] | None:
    """(anchor, stem, tail) of an exclude that can join others with the same anchor and tail."""
    if glob == "*":
        return None
    if glob.endswith("/"):
        glob += "**"
    anchor = "/" if glob.startswith("/") else ""
    body = glob[len(anchor) :]
    tail = "/**" if body.endswith("/**") else ""
    stem = body[: len(body) - len(tail)]
    if not stem or "**" in stem or not _CONTEXTUAL.isdisjoint(stem):
        return None
    return anchor, stem, tail


def compile_rules(text: str) -> str:
    """text's rules for rclone, each run of excludes merged by shape where its first member was."""
    out: list[str | _Group] = []
    groups: dict[tuple[str, str], _Group] = {}
    for raw in text.split("\n"):
        line = raw.removesuffix("\r")
        s = line.strip(" \t")
        if not s or s[0] in "#;":
            continue
        m = _EXCLUDE.fullmatch(line)
        shape = _shape(m[1]) if m else None
        if shape is None:
            if not m:
                # An include, a reset, or a line rclone refuses: no exclude may cross it
                groups = {}
            out.append(line)
            continue
        anchor, stem, tail = shape
        group = groups.get((anchor, tail))
        if group is None:
            group = groups[anchor, tail] = _Group(anchor, tail, line)
            out.append(group)
        group.stems[stem] = None
    return HEADER.format(digest(text)) + "".join(
        f"{x}\n"
        for item in out
        for x in (item.lines() if isinstance(item, _Group) else [item])
    )


def rules_digest(text: str) -> str:
    """The digest of the user's rules a filters file holds: its own, unless compiled from them."""
    m = _HEADER_DIGEST.match(text)
    return m[1] if m else digest(text)
