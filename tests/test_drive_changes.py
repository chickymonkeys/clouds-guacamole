#!/usr/bin/env python3
"""Drive's change feed, for the account or one folder told from the rest (no network).

python3 tests/test_drive_changes.py
"""

import sys
import unittest
import urllib.parse
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

from guac import drive_changes
from guac.cloud_api import GET, CloudError
from guac.drive_changes import FolderIds, listed, since, start

FOLDER, SHORTCUT = drive_changes._FOLDER, drive_changes._SHORTCUT
# The folders of the path, as listed: f is in Mine/top, My Drive's ID being "root-id"
ABOVE = {"top": ("top", frozenset({"mine"})), "mine": ("Mine", frozenset({"root-id"}))}
NAMES = frozenset({("root-id", "mine"), ("mine", "top"), ("top", "f")})
F = FolderIds(frozenset({"f", "x", "sub"}), ABOVE, NAMES)


class Ask:
    """The cloud's stand-in: answers in turn, each a dict or an exception to raise."""

    def __init__(self, *answers: object):
        self.answers = list(answers)
        self.urls: list[str] = []

    def __call__(self, url: str, body: Any = GET) -> dict[str, Any]:
        assert body is GET, "Drive is only read"
        self.urls.append(url)
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        assert isinstance(answer, dict)
        return answer

    def query(self, i: int) -> dict[str, str]:
        return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.urls[i]).query))


def item(fid: str, mime: str = "text/plain", **more: object) -> dict[str, object]:
    """An item as files.list gives it, in My Drive unless said otherwise."""
    return {"id": fid, "name": fid, "mimeType": mime, "parents": ["root-id"], **more}


def change(fid: str, **file: object) -> dict[str, object]:
    """A change to fid as the feed gives it: named fid unless said otherwise."""
    file = {"name": fid, **file}
    return {"changeType": "file", "fileId": fid, "removed": False, "file": file}


def as_listed(fid: str) -> dict[str, object]:
    """A change to a folder of the path that leaves it as listed."""
    name, parents = ABOVE[fid]
    return change(fid, name=name, parents=sorted(parents), trashed=False)


def never() -> bool:
    return False


class Listing(unittest.TestCase):
    """The folder's IDs, as rclone sees the folder."""

    def test_the_path_walked_down_then_everything_under_it(self) -> None:
        ask = Ask(
            {"files": [item("w", FOLDER), item("W", FOLDER)]},
            {"files": [item("f", FOLDER, name="It's", parents=["w", "w2"])]},
            {"files": [item("x"), item("sub", FOLDER)], "nextPageToken": "p2"},
            {"files": [item("y")]},
            {"files": [item("z")]},
        )
        ids = listed(ask, "w/It's", never)
        self.assertEqual(
            ids,
            FolderIds(
                frozenset({"f", "x", "sub", "y", "z"}),
                {"w": ("w", frozenset({"root-id"}))},
                # Every place of every folder of the path, by name in any case
                frozenset({("root-id", "w"), ("w", "it's"), ("w2", "it's")}),
            ),
        )
        q = [ask.query(i)["q"] for i in range(5)]
        self.assertEqual(
            q,
            [
                "'root' in parents and name = 'w' and trashed = false",
                "'w' in parents and name = 'It\\'s' and trashed = false",
                "('f' in parents) and trashed = false",
                "('f' in parents) and trashed = false",
                "('sub' in parents) and trashed = false",
            ],
        )
        self.assertEqual(ask.query(3)["pageToken"], "p2")
        common = {
            "pageSize": "1000",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        self.assertEqual(
            {k: v for k, v in ask.query(0).items() if k != "q"},
            {
                **common,
                "fields": "nextPageToken,incompleteSearch,"
                "files(id,name,mimeType,parents,resourceKey)",
            },
        )
        self.assertEqual(
            {k: v for k, v in ask.query(2).items() if k != "q"},
            {
                **common,
                "fields": "nextPageToken,incompleteSearch,files(id,mimeType,resourceKey)",
            },
        )
        for url in ask.urls:
            self.assertTrue(
                url.startswith("https://www.googleapis.com/drive/v3/files?")
            )

    def test_folders_asked_fifty_at_a_time_and_alone_if_none_answers(self) -> None:
        subs = [item(f"s{i}", FOLDER) for i in range(51)]
        ask = Ask(
            {"files": [item("f", FOLDER)]},
            {"files": subs},
            # Nothing in s0..s49 together: Drive's bug, or all empty. Each is asked alone
            {"files": []},
            *[{"files": []}] * 49,
            {"files": [item("deep")]},
            {"files": []},  # s50, alone in its group, is empty
        )
        ids = listed(ask, "f", never)
        assert ids is not None
        self.assertIn("deep", ids.inside)
        self.assertEqual(len(ids.inside), 1 + 51 + 1)
        self.assertEqual(ask.query(2)["q"].count(" in parents"), 50)
        self.assertEqual(ask.query(3)["q"], "'s0' in parents and trashed = false")
        self.assertEqual(ask.query(53)["q"], "('s50' in parents) and trashed = false")
        self.assertEqual(len(ask.urls), 54)

    def test_once_drive_hid_a_folder_s_items_every_folder_left_is_asked_alone(
        self,
    ) -> None:
        subs = [item(f"s{i}", FOLDER) for i in range(50)]
        ask = Ask(
            {"files": [item("f", FOLDER)]},
            {"files": [*subs, item("a", FOLDER), item("b", FOLDER)]},
            {"files": []},  # s0..s49 together: Drive's bug, or all empty
            *[{"files": []}] * 49,  # each alone: s0..s48 empty,
            {"files": [item("s49x")]},  # but not s49: the bug
            {"files": [item("a1")]},  # a, then b: alone too, not together
            {"files": [item("b1")]},
        )
        ids = listed(ask, "f", never)
        assert ids is not None
        self.assertEqual(ask.query(53)["q"], "('a' in parents) and trashed = false")
        self.assertEqual(ask.query(54)["q"], "('b' in parents) and trashed = false")
        self.assertLessEqual({"s49x", "a1", "b1"}, ids.inside)
        self.assertEqual(ask.answers, [])

    def test_fifty_empty_folders_leave_folders_asked_together(self) -> None:
        """As rclone: every folder asked alone was empty, so it was no bug."""
        subs = [item(f"s{i}", FOLDER) for i in range(50)]
        ask = Ask(
            {"files": [item("f", FOLDER)]},
            {"files": [*subs, item("a", FOLDER), item("b", FOLDER)]},
            {"files": []},  # s0..s49 together
            *[{"files": []}] * 50,  # and each alone: all empty
            {"files": [item("a1"), item("b1")]},  # a and b together
        )
        ids = listed(ask, "f", never)
        assert ids is not None
        self.assertEqual(
            ask.query(53)["q"], "('a' in parents or 'b' in parents) and trashed = false"
        )
        self.assertLessEqual({"a1", "b1"}, ids.inside)
        self.assertEqual(ask.answers, [])

    def test_no_ids_where_they_would_not_tell_its_changes_apart(self) -> None:
        top = {"files": [item("f", FOLDER)]}
        for why, path, answers in (
            ("My Drive itself", "", ()),
            ("not there", "f", ({"files": []},)),
            ("not unique", "F", ({"files": [item("F", FOLDER), item("F", FOLDER)]},)),
            ("a shortcut in the path", "F", ({"files": [item("F", SHORTCUT)]},)),
            (
                "a file by that name too",
                "F",
                ({"files": [item("F", FOLDER), item("F")]},),
            ),
            (
                "a resource key on the path",
                "F",
                ({"files": [item("F", FOLDER, resourceKey="k")]},),
            ),
            (
                "no parents said on the path",
                "F",
                ({"files": [item("F", FOLDER, parents=None)]},),
            ),
            ("a shortcut inside", "f", (top, {"files": [item("s", SHORTCUT)]})),
            (
                "a resource key inside",
                "f",
                (top, {"files": [item("x", resourceKey="k")]}),
            ),
        ):
            with self.subTest(why=why):
                ask = Ask(*answers)
                self.assertIsNone(listed(ask, path, never))
                self.assertEqual(ask.answers, [], "asked all it was meant to")

    def test_anything_odd_or_given_up_means_it_cannot_tell(self) -> None:
        top = {"files": [item("f", FOLDER)]}
        for answer in (
            {"files": [], "incompleteSearch": True},
            {"files": [{"name": "no id"}]},
            {"files": "x"},
            {"files": [], "nextPageToken": 5},
            CloudError("HTTP 500"),
        ):
            with self.subTest(answer=answer), self.assertRaises(CloudError):
                listed(Ask(top, answer), "f", never)
        ask = Ask(top, {"files": [item("x")], "nextPageToken": "p"})
        asked = []

        def give_up() -> bool:
            asked.append(1)
            return len(asked) > 2

        with self.assertRaises(CloudError):
            listed(ask, "f", give_up)
        self.assertEqual(len(ask.urls), 2, "no page asked once given up")


class Changes(unittest.TestCase):
    """The feed since a token, read for one folder: only changes that may be to it count."""

    def since(self, *changes: object) -> str | None:
        return since(
            Ask({"changes": list(changes), "newStartPageToken": "101"}), "100", F
        )

    def test_the_feed_read(self) -> None:
        ask = Ask({"changes": [], "newStartPageToken": "101"})
        self.assertEqual(since(ask, "100", F), "101")
        self.assertTrue(
            ask.urls[0].startswith("https://www.googleapis.com/drive/v3/changes?")
        )
        self.assertEqual(
            ask.query(0),
            {
                "pageToken": "100",
                "pageSize": "1000",
                "fields": "nextPageToken,newStartPageToken,"
                "changes(changeType,fileId,removed,file(name,parents,trashed))",
                "includeRemoved": "true",
                "restrictToMyDrive": "false",
                "includeItemsFromAllDrives": "true",
                "supportsAllDrives": "true",
            },
        )

    def test_changes_elsewhere_are_no_change(self) -> None:
        for why, c in (
            ("elsewhere", change("e", parents=["elsewhere"])),
            ("a child added beside the path", change("new", parents=["top"])),
            ("the folder of the path it was added to", as_listed("top")),
            (
                "removed, and never listed",
                {"changeType": "file", "fileId": "gone", "removed": True},
            ),
            # Drive leaves the key out for an item without parents, and never sends []
            ("no parents: shared, not in this Drive", change("e")),
            ("no parents, as []", change("e", parents=[])),
        ):
            with self.subTest(why=why):
                self.assertEqual(self.since(c), "101")
        both = (change("new", parents=["top"]), as_listed("top"), as_listed("mine"))
        self.assertEqual(self.since(*both), "101", "a child added beside the path")

    def test_changes_that_may_be_to_the_folder(self) -> None:
        top_file: dict[str, Any] = {
            "name": "top",
            "parents": ["mine"],
            "trashed": False,
        }
        self.assertEqual(change("top", **top_file), as_listed("top"))
        for why, c in (
            ("moved out", change("x", parents=["elsewhere"])),
            ("new, or moved in", change("new", parents=["sub"])),
            ("one of its parents in it", change("new", parents=["elsewhere", "f"])),
            ("the folder itself", change("f", parents=["top"])),
            ("removed", {"changeType": "file", "fileId": "x", "removed": True}),
            # A folder of its path renamed, moved, binned or gone: the path names another
            (
                "a folder of its path renamed",
                change("top", **{**top_file, "name": "Top"}),
            ),
            ("moved", change("top", **{**top_file, "parents": ["elsewhere"]})),
            (
                "moved, a parent added",
                change("top", **{**top_file, "parents": ["mine", "e"]}),
            ),
            ("binned", change("top", **{**top_file, "trashed": True})),
            ("binned unsaid", change("top", name="top", parents=["mine"])),
            ("no name said", change("top", name=None, parents=["mine"], trashed=False)),
            ("no parents said", change("top", name="top", trashed=False)),
            ("removed", {"changeType": "file", "fileId": "top", "removed": True}),
            ("no file", {"changeType": "file", "fileId": "top", "removed": False}),
            # What it can't read counts
            ("a shared drive's change", {"changeType": "drive", "driveId": "d"}),
            ("parents not a list", change("e", parents="sub")),
            ("parents not names", change("e", parents=[["sub"]])),
            (
                "no removed",
                {"changeType": "file", "fileId": "e", "file": {"parents": ["e2"]}},
            ),
            ("no file", {"changeType": "file", "fileId": "e", "removed": False}),
            (
                "no fileId",
                {"changeType": "file", "removed": False, "file": {"parents": ["e2"]}},
            ),
            (
                "removed not a bool",
                {"changeType": "file", "fileId": "e", "removed": None},
            ),
            ("not a change", "x"),
        ):
            with self.subTest(why=why):
                self.assertIsNone(self.since(change("e", parents=["e2"]), c))

    def test_a_folder_of_the_path_named_again_beside_it(self) -> None:
        """rclone takes the first item of a path's name Drive answers with: another one
        beside any folder of the path, made or renamed so, may be the one it syncs now."""
        for why, c in (
            ("a second f in top", change("dup", parents=["top"], name="f")),
            (
                "a second Mine in My Drive",
                change("dup", parents=["root-id"], name="Mine"),
            ),
            ("in another case", change("dup", parents=["mine"], name="TOP")),
            (
                "a shortcut so named",
                change("s", parents=["top"], name="f", mimeType=SHORTCUT),
            ),
            ("renamed so", change("e", parents=["top"], name="f")),
            (
                "one of its parents there",
                change("dup", parents=["e2", "top"], name="f"),
            ),
        ):
            with self.subTest(why=why):
                self.assertIsNone(self.since(change("e", parents=["e2"]), c))
        for why, c in (
            ("another name beside it", change("other", parents=["top"], name="g")),
            ("that name elsewhere", change("dup", parents=["e2"], name="f")),
        ):
            with self.subTest(why=why):
                self.assertEqual(self.since(c), "101")

    def test_the_next_page_before_a_new_token(self) -> None:
        # Drive never sends both, it says; if it did, the new token would skip a page
        first = {
            "changes": [change("e", parents=["e2"])],
            "nextPageToken": "p1",
            "newStartPageToken": "skips",
        }
        ask = Ask(
            first, {"changes": [change("x", parents=["sub"])], "newStartPageToken": "t"}
        )
        self.assertIsNone(since(ask, "100", F))
        ask = Ask({**first, "changes": []}, {"changes": [{"fileId": "f"}]})
        self.assertIsNone(since(ask, "100"), "the account, read on as well")

    def test_where_the_feed_stands(self) -> None:
        ask = Ask({"startPageToken": "100"})
        self.assertEqual(start(ask), "100")
        self.assertEqual(
            ask.urls,
            [
                "https://www.googleapis.com/drive/v3/changes/startPageToken?supportsAllDrives=true"
            ],
        )

    def test_a_feed_too_long_to_read_in_time_is_a_change(self) -> None:
        elsewhere = change("e", parents=["e2"])
        pages = [{"changes": [elsewhere], "nextPageToken": f"p{i}"} for i in range(9)]
        ask = Ask(*pages, {"changes": [], "newStartPageToken": "200"})
        self.assertIsNone(since(ask, "100", F, lambda: len(ask.urls) >= 2))
        self.assertEqual(len(ask.urls), 2, "no page read once given up")

    def test_every_page_read_up_to_a_limit(self) -> None:
        elsewhere = change("e", parents=["e2"])
        pages = [{"changes": [elsewhere], "nextPageToken": f"p{i}"} for i in range(9)]
        ask = Ask(*pages, {"changes": [], "newStartPageToken": "200"})
        self.assertEqual(since(ask, "100", F), "200")
        self.assertEqual(ask.query(9)["pageToken"], "p8")
        ask = Ask(*pages, {"changes": [], "nextPageToken": "p9"})
        self.assertIsNone(
            since(ask, "100", F), "more than ten pages: as good as a change"
        )
        self.assertEqual(len(ask.urls), 10)
        for answer in ({"changes": []}, {"changes": [], "nextPageToken": 3}, {"x": 1}):
            with self.subTest(answer=answer), self.assertRaises(CloudError):
                since(Ask(answer), "100", F)


class Duplicates(unittest.TestCase):
    """The review's case (test_review.py): kept path "Notes", alone in My Drive when listed,
    then another device makes its own "Notes" beside it and writes a note into it."""

    def setUp(self) -> None:
        ask = Ask(
            {"files": [item("notes", FOLDER, name="Notes")]}, {"files": [item("a")]}
        )
        ids = listed(ask, "Notes", never)
        assert ids is not None
        self.ids = ids

    def since(self, *changes: object) -> str | None:
        ask = Ask({"changes": list(changes), "newStartPageToken": "t2"})
        return since(ask, "t1", self.ids)

    def test_second_folder_of_the_same_name_beside_it(self) -> None:
        dup = change("dup", name="Notes", parents=["root-id"], trashed=False)
        self.assertIsNone(self.since(dup), "a second 'Notes' beside the kept one")

    def test_file_written_into_that_second_folder(self) -> None:
        # The note alone can't be told from any other: the second Notes was made after
        # the token (or the walk would have found two and listed nothing), so it is in
        # the feed with it
        dup = change("dup", name="Notes", parents=["root-id"], trashed=False)
        note = change("n1", name="n.md", parents=["dup"], trashed=False)
        self.assertIsNone(self.since(dup, note), "a note in the other 'Notes'")


if __name__ == "__main__":
    unittest.main()
