#!/usr/bin/env python3
"""Asking Drive and Dropbox what changed, with rclone.conf's tokens, read-only (no network).

python3 tests/test_cloud_changes.py
"""

import http.client
import http.server
import io
import json
import os
import sys
import tempfile
import threading
import time
import traceback
import unittest
import urllib.error
import urllib.parse
import urllib.request
from email.message import Message
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock, patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

from guac import cloud_changes
from guac.cloud_changes import Account, CloudError

ACCESS, REFRESH, SECRET = "ACCESS-sekrit", "REFRESH-sekrit", "CLIENT-sekrit"
OWN = "OWN-sekrit"  # the access token guacd refreshes for itself; ACCESS is rclone's


class Cloud:
    """urlopen's stand-in: answers in turn, each a JSON dict, an HTTP status, an error or
    a response of its own.
    A token refresh is answered on its own (OWN, unless refresh_answers says otherwise) and
    kept apart, in refreshes; Dropbox's account question too (one's own space, unless
    account_answers says otherwise), in accounts."""

    def __init__(self, *answers: object):
        self.answers = list(answers)
        self.requests: list[urllib.request.Request] = []
        self.refreshes: list[urllib.request.Request] = []
        self.refresh_answers: list[object] = []
        self.accounts: list[urllib.request.Request] = []
        self.account_answers: list[object] = []

    def __call__(self, req: urllib.request.Request, timeout: float = 0) -> io.BytesIO:
        if req.full_url in cloud_changes._TOKEN_URLS.values():
            self.refreshes.append(req)
            answer = (
                self.refresh_answers.pop(0)
                if self.refresh_answers
                else {"access_token": OWN, "expires_in": 3600}
            )
        elif req.full_url == cloud_changes._DROPBOX_ACCOUNT:
            self.accounts.append(req)
            answer = (
                self.account_answers.pop(0)
                if self.account_answers
                else {"root_info": {"root_namespace_id": "1", "home_namespace_id": "1"}}
            )
        else:
            self.requests.append(req)
            answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, io.IOBase):
            return cast(io.BytesIO, answer)
        if isinstance(answer, int):
            body = io.BytesIO(f'{{"error_summary": "reset/ {ACCESS}"}}'.encode())
            raise urllib.error.HTTPError(req.full_url, answer, "no", Message(), body)
        return io.BytesIO(json.dumps(answer).encode())

    def json(self, i: int) -> dict:
        return json.loads(self.body(i) or b"{}")

    def body(self, i: int) -> bytes:
        return cast(bytes, self.requests[i].data or b"")

    def query(self, i: int) -> dict:
        return dict(
            urllib.parse.parse_qsl(
                urllib.parse.urlsplit(self.requests[i].full_url).query
            )
        )


class Base(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conf = Path(tmp.name) / "rclone.conf"
        self.saves = 0
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in list(os.environ):
            if name.startswith("RCLONE_"):
                del os.environ[name]

    def write(self, kind: str, extra: str = "", **token: str) -> Account:
        """A remote as rclone saves it, its own access token still valid for hours."""
        tok = {
            "access_token": ACCESS,
            "token_type": "Bearer",
            "refresh_token": REFRESH,
            "expiry": "2099-01-01T00:00:00.123456789+01:00",
            **token,
        }
        self.conf.write_text(
            "[Other]\ntype = local\n\n"
            f"[Box]\ntype = {kind}\nclient_id = cid\nclient_secret = {SECRET}\n"
            f"token = {json.dumps(tok)}\n{extra}"
        )
        # Each save a second after the last, whatever the filesystem's clock: Account
        # reads the file again only when its mtime or size changed
        self.saves += 1
        os.utime(self.conf, ns=(0, self.saves * 1_000_000_000))
        return Account(str(self.conf), "Box")

    def answers(self, *answers: object) -> Cloud:
        cloud = Cloud(*answers)
        p = patch.object(cloud_changes._OPENER, "open", cloud)
        p.start()
        self.addCleanup(p.stop)
        return cloud


class Dropbox(Base):
    def test_a_cursor_covers_the_folder_and_everything_under_it(self) -> None:
        acct = self.write("dropbox")
        cloud = self.answers({"cursor": "C1"}, {"cursor": "C0"})
        self.assertTrue(acct.take("Docs/Thesis").endswith(":C1"))
        acct.take("")
        req = cloud.requests[0]
        self.assertEqual(
            req.full_url,
            "https://api.dropboxapi.com/2/files/list_folder/get_latest_cursor",
        )
        self.assertEqual(req.get_header("Authorization"), f"Bearer {OWN}")
        self.assertEqual(
            cloud.json(0),
            {
                "path": "/Docs/Thesis",
                "recursive": True,
                "include_deleted": True,
                "include_mounted_folders": True,
            },
        )
        self.assertEqual(cloud.json(1)["path"], "", "the whole Dropbox")

    def test_what_the_feed_says(self) -> None:
        acct = self.write("dropbox")
        cloud = self.answers(
            {"cursor": "C1"},
            {"entries": [], "cursor": "C2", "has_more": False},
            {
                "entries": [{".tag": "deleted", "name": "x"}],
                "cursor": "C3",
                "has_more": False,
            },
        )
        cursor = acct.take("Docs")
        same = acct.probe(cursor)
        self.assertIsNotNone(same)
        assert same is not None
        self.assertTrue(same.endswith(":C2"), "keeps the newer cursor")
        self.assertEqual(
            cloud.requests[1].full_url,
            "https://api.dropboxapi.com/2/files/list_folder/continue",
        )
        self.assertEqual(cloud.json(1), {"cursor": "C1"})
        self.assertIsNone(acct.probe(same), "a deletion is a change")

    def test_anything_odd_means_it_cannot_tell(self) -> None:
        acct = self.write("dropbox")
        odd: list[object] = [
            409,  # reset: the cursor expired; or path: the folder itself went
            401,
            429,
            500,
            urllib.error.URLError(OSError("Temporary failure in name resolution")),
            TimeoutError("timed out"),
            {"entries": [], "cursor": "C2", "has_more": True},
            {"entries": [], "has_more": False},
            {"cursor": "C2"},
        ]
        cloud = self.answers({"cursor": "C1"}, *odd)
        cursor = acct.take("Docs")
        for answer in odd:
            with self.subTest(answer=answer), self.assertRaises(CloudError):
                acct.probe(cursor)
        self.assertEqual(len(cloud.requests), 1 + len(odd))

    def test_a_401_refreshes_the_access_token_next_time(self) -> None:
        acct = self.write("dropbox")
        cloud = self.answers(
            {"cursor": "C1"},
            401,
            {"entries": [], "cursor": "C2", "has_more": False},
        )
        cloud.refresh_answers = [
            {"access_token": "FIRST", "expires_in": 14400},
            {"access_token": "NEW", "expires_in": 14400},
        ]
        cursor = acct.take("")
        with self.assertRaises(CloudError):
            acct.probe(cursor)
        self.assertIsNotNone(acct.probe(cursor))
        self.assertEqual(len(cloud.refreshes), 2)
        self.assertEqual(cloud.requests[2].get_header("Authorization"), "Bearer NEW")


class Rejected(Base):
    def test_a_token_refused_is_not_used_again_whatever_was_asked(self) -> None:
        for kind, cursor in (
            ("dropbox", {"cursor": "C"}),
            ("drive", {"startPageToken": "1"}),
        ):
            with self.subTest(kind=kind):
                acct = self.write(kind)
                cloud = self.answers(401, cursor)
                cloud.refresh_answers = [
                    {"access_token": "REFUSED", "expires_in": 3600},
                    {"access_token": "NEW", "expires_in": 3600},
                ]
                with self.assertRaises(CloudError):
                    acct.take("x")
                acct.take("x")
                self.assertEqual(len(cloud.refreshes), 2)
                self.assertEqual(
                    cloud.requests[1].get_header("Authorization"), "Bearer NEW"
                )


class Redirects(Base):
    def test_a_redirect_is_an_error_and_the_token_stays_behind(self) -> None:
        seen: list[tuple[str, str | None]] = []

        class Server(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                seen.append((self.path, self.headers.get("Authorization")))
                if self.path == "/changes":
                    self.send_response(302)
                    self.send_header("Location", "/elsewhere")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = b'{"startPageToken": "1"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/changes"
        with self.assertRaisesRegex(CloudError, "HTTP 302"):
            self.write("drive")._ask(ACCESS, url)
        self.assertEqual(seen, [("/changes", f"Bearer {ACCESS}")])


class TeamSpace(Base):
    def test_asked_once_per_sign_in(self) -> None:
        acct = self.write("dropbox")
        cloud = self.answers({"cursor": "1"}, {"cursor": "2"})
        acct.take("x")
        acct.take("x")
        self.assertEqual(len(cloud.accounts), 1)
        req = cloud.accounts[0]
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.data, b"null")
        self.assertEqual(req.get_header("Content-type"), "application/json")
        self.assertEqual(req.get_header("Authorization"), f"Bearer {OWN}")

    def test_a_team_space_is_not_a_remote_this_can_check(self) -> None:
        acct = self.write("dropbox")
        cloud = self.answers()
        cloud.account_answers = [
            {
                "root_info": {
                    ".tag": "team",
                    "root_namespace_id": "7",
                    "home_namespace_id": "8",
                }
            }
        ]
        with self.assertRaisesRegex(CloudError, "team space"):
            acct.take("x")
        self.assertFalse(acct.supported())
        self.assertEqual(cloud.requests, [], "its folders weren't asked about")
        with self.assertRaises(CloudError):
            acct.probe("x:1")
        self.assertEqual(len(cloud.accounts), 1)

    def test_no_answer_is_no_verdict(self) -> None:
        acct = self.write("dropbox")
        cloud = self.answers({"cursor": "1"})
        cloud.account_answers = [500, {"no": "root_info"}]
        for _ in range(2):
            with self.assertRaises(CloudError):
                acct.take("x")
            self.assertTrue(acct.supported())
        acct.take("x")
        self.assertEqual(len(cloud.accounts), 3)

    def test_drive_is_not_asked(self) -> None:
        acct = self.write("drive")
        cloud = self.answers({"startPageToken": "1"})
        acct.take("")
        self.assertEqual(cloud.accounts, [])


class Drive(Base):
    def test_a_page_token_for_the_whole_account(self) -> None:
        acct = self.write("drive")
        cloud = self.answers(
            {"startPageToken": "100"},
            {"newStartPageToken": "101", "changes": []},
            {"newStartPageToken": "101"},
            {"changes": [{"fileId": "f"}]},
        )
        token = acct.take("Documents/Notes")
        self.assertTrue(token.endswith(":100"))
        self.assertTrue(
            cloud.requests[0].full_url.startswith(
                "https://www.googleapis.com/drive/v3/changes/startPageToken?"
            )
        )
        self.assertEqual(cloud.query(0), {"supportsAllDrives": "true"})
        same = acct.probe(token)
        assert same is not None
        self.assertTrue(same.endswith(":101"))
        self.assertEqual(
            cloud.query(1),
            {
                "pageToken": "100",
                "pageSize": "1",
                "includeRemoved": "true",
                "restrictToMyDrive": "false",
                "includeItemsFromAllDrives": "true",
                "supportsAllDrives": "true",
                "fields": "newStartPageToken,changes(fileId)",
            },
        )
        self.assertIsNotNone(acct.probe(token), "no changes listed at all is no change")
        self.assertIsNone(acct.probe(token), "anything anywhere in the account")
        for req in cloud.requests:
            self.assertEqual(req.get_method(), "GET")
            self.assertEqual(req.get_header("Authorization"), f"Bearer {OWN}")

    def test_an_empty_page_with_more_to_come_cannot_tell(self) -> None:
        acct = self.write("drive")
        self.answers({"startPageToken": "100"}, {"changes": []})
        token = acct.take("")
        with self.assertRaises(CloudError):
            acct.probe(token)


FOLDER, SHORTCUT = cloud_changes._FOLDER, cloud_changes._SHORTCUT


def item(fid: str, mime: str = "text/plain", **more: str) -> dict[str, str]:
    return {"id": fid, "name": fid, "mimeType": mime, **more}


def folder(*inside: str, above: tuple[str, ...] = ()) -> cloud_changes.FolderIds:
    return cloud_changes.FolderIds(frozenset(inside), frozenset(above))


class DriveFolder(Base):
    """Listing a Drive folder's IDs, as rclone sees the folder."""

    def ids(self, path: str, *answers: object) -> tuple[object, Cloud]:
        acct = self.write("drive")
        cloud = self.answers(*answers)
        return acct.folder_ids(path, lambda: False), cloud

    def test_the_path_walked_down_then_everything_under_it(self) -> None:
        ids, cloud = self.ids(
            "w/It's",
            {"files": [item("w", FOLDER), item("W", FOLDER)]},
            {"files": [{**item("f", FOLDER), "name": "It's"}]},
            {"files": [item("x"), item("sub", FOLDER)], "nextPageToken": "p2"},
            {"files": [item("y")]},
            {"files": [item("z")]},
        )
        self.assertEqual(ids, folder("f", "x", "sub", "y", "z", above=("w",)))
        q = [cloud.query(i)["q"] for i in range(5)]
        self.assertEqual(
            q[:2],
            [
                "'root' in parents and name = 'w' and trashed = false",
                "'w' in parents and name = 'It\\'s' and trashed = false",
            ],
        )
        self.assertEqual(
            q[2:],
            ["('f' in parents) and trashed = false"] * 2
            + ["('sub' in parents) and trashed = false"],
        )
        self.assertEqual(cloud.query(3)["pageToken"], "p2")
        self.assertEqual(
            {k: v for k, v in cloud.query(2).items() if k != "q"},
            {
                "pageSize": "1000",
                "fields": "nextPageToken,incompleteSearch,"
                "files(id,name,mimeType,resourceKey)",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            },
        )
        for req in cloud.requests:
            self.assertTrue(
                req.full_url.startswith("https://www.googleapis.com/drive/v3/files?")
            )
            self.assertEqual(req.get_method(), "GET")

    def test_folders_asked_fifty_at_a_time_and_alone_if_none_answers(self) -> None:
        subs = [item(f"s{i}", FOLDER) for i in range(51)]
        ids, cloud = self.ids(
            "f",
            {"files": [item("f", FOLDER)]},
            {"files": subs},
            # Nothing in s0..s49 together: Drive's bug, or all empty. Each is asked alone
            {"files": []},
            *[{"files": []}] * 49,
            {"files": [item("deep")]},
            {"files": []},  # s50, alone in its group, is empty
        )
        assert isinstance(ids, cloud_changes.FolderIds)
        self.assertIn("deep", ids.inside)
        self.assertEqual(len(ids.inside), 1 + 51 + 1)
        self.assertEqual(cloud.query(2)["q"].count(" in parents"), 50)
        self.assertEqual(cloud.query(3)["q"], "'s0' in parents and trashed = false")
        self.assertEqual(cloud.query(53)["q"], "('s50' in parents) and trashed = false")
        self.assertEqual(len(cloud.requests), 54)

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
            ("a shortcut inside", "f", (top, {"files": [item("s", SHORTCUT)]})),
            ("a resource key", "f", (top, {"files": [item("x", resourceKey="k")]})),
        ):
            with self.subTest(why=why):
                ids, cloud = self.ids(path, *answers)
                self.assertIsNone(ids)
                self.assertEqual(cloud.answers, [], "asked all it was meant to")

    def test_too_many_items(self) -> None:
        with patch.object(cloud_changes, "MAX_IDS", 3):
            ids, _ = self.ids(
                "f", {"files": [item("f", FOLDER)]}, {"files": [item("a"), item("b")]}
            )
            self.assertIsNotNone(ids)
            ids, _ = self.ids(
                "f",
                {"files": [item("f", FOLDER)]},
                {"files": [item("a"), item("b"), item("c")]},
            )
            self.assertIsNone(ids)

    def test_anything_odd_or_given_up_means_it_cannot_tell(self) -> None:
        top = {"files": [item("f", FOLDER)]}
        for answer in (
            {"files": [], "incompleteSearch": True},
            {"files": [{"name": "no id"}]},
            {"files": "x"},
            {"files": [], "nextPageToken": 5},
            500,
        ):
            with self.subTest(answer=answer), self.assertRaises(CloudError):
                self.ids("f", top, answer)
        acct = self.write("drive")
        cloud = self.answers(top, {"files": [item("x")], "nextPageToken": "p"})
        asked = []

        def give_up() -> bool:
            asked.append(1)
            return len(asked) > 2

        with self.assertRaises(CloudError):
            acct.folder_ids("f", give_up)
        self.assertEqual(len(cloud.requests), 2, "no page asked once given up")
        with self.assertRaises(CloudError):
            self.write("dropbox").folder_ids("F", lambda: False)


class DriveFolderChanges(Base):
    """A Drive cursor read for one folder: only changes to it count."""

    def probe(self, *answers: object) -> tuple[str | None, Cloud]:
        acct = self.write("drive")
        cloud = self.answers({"startPageToken": "100"}, *answers)
        token = acct.take("F")
        new = acct.probe(token, folder("f", "x", "sub", above=("top",)))
        return None if new is None else new.partition(":")[2], cloud

    def test_changes_elsewhere_are_no_change(self) -> None:
        def change(fid: str, **file: object) -> dict[str, object]:
            return {"changeType": "file", "fileId": fid, "removed": False, "file": file}

        removed = {"changeType": "file", "fileId": "gone", "removed": True}
        same = [
            change("e", parents=["elsewhere"]),
            change("sibling", parents=["top"]),  # beside a folder of its path
            removed,
        ]
        for c in same:
            with self.subTest(change=c):
                new, cloud = self.probe({"changes": [c], "newStartPageToken": "101"})
                self.assertEqual(new, "101")
        self.assertEqual(
            cloud.query(1),
            {
                "pageToken": "100",
                "pageSize": "1000",
                "fields": "nextPageToken,newStartPageToken,"
                "changes(changeType,fileId,removed,file(parents))",
                "includeRemoved": "true",
                "restrictToMyDrive": "false",
                "includeItemsFromAllDrives": "true",
                "supportsAllDrives": "true",
            },
        )
        changed = [
            change("x", parents=["elsewhere"]),  # moved out
            change("new", parents=["sub"]),  # new, or moved in
            change("new", parents=["elsewhere", "f"]),
            change("f", parents=["top"]),  # the folder itself
            change("top", parents=["root"]),  # a folder of its path: renamed, moved
            {**removed, "fileId": "x"},
            # What it can't read counts
            {"changeType": "drive", "driveId": "d"},
            change("e"),
            change("e", parents=[]),
            {"changeType": "file", "fileId": "e", "file": {"parents": ["e2"]}},
            {"changeType": "file", "fileId": "e", "removed": False},
            {"changeType": "file", "removed": False, "file": {"parents": ["e2"]}},
            {**removed, "removed": None},
            "x",
        ]
        for c in changed:
            with self.subTest(change=c):
                new, _ = self.probe(
                    {
                        "changes": [change("e", parents=["e2"]), c],
                        "newStartPageToken": "101",
                    }
                )
                self.assertIsNone(new)

    def test_every_page_read_up_to_a_limit(self) -> None:
        elsewhere = {
            "changeType": "file",
            "fileId": "e",
            "removed": False,
            "file": {"parents": ["e2"]},
        }
        pages = [{"changes": [elsewhere], "nextPageToken": f"p{i}"} for i in range(9)]
        new, cloud = self.probe(*pages, {"changes": [], "newStartPageToken": "200"})
        self.assertEqual(new, "200")
        self.assertEqual(cloud.query(10)["pageToken"], "p8")
        new, cloud = self.probe(*pages, {"changes": [], "nextPageToken": "p9"})
        self.assertIsNone(new, "more than ten pages: as good as a change")
        self.assertEqual(len(cloud.requests), 11)
        for answer in ({"changes": []}, {"changes": [], "nextPageToken": 3}, {"x": 1}):
            with self.subTest(answer=answer), self.assertRaises(CloudError):
                self.probe(answer)


class Tokens(Base):
    def test_its_own_token_refreshed_in_memory_once_per_lifetime(self) -> None:
        for kind, url in (
            ("drive", "https://oauth2.googleapis.com/token"),
            ("dropbox", "https://api.dropboxapi.com/oauth2/token"),
        ):
            with self.subTest(kind=kind):
                acct = self.write(kind)
                before = self.conf.read_bytes(), self.conf.stat().st_mtime_ns
                cursor = {"startPageToken": "1"} if kind == "drive" else {"cursor": "1"}
                cloud = self.answers(cursor, cursor, cursor)
                acct.take("")
                acct.take("")
                self.assertEqual(
                    len(cloud.refreshes), 1, "rclone's token is never used"
                )
                self.assertEqual(cloud.refreshes[0].full_url, url)
                self.assertEqual(
                    dict(urllib.parse.parse_qsl(cast(bytes, cloud.refreshes[0].data))),
                    {
                        b"grant_type": b"refresh_token",
                        b"refresh_token": REFRESH.encode(),
                        b"client_id": b"cid",
                        b"client_secret": SECRET.encode(),
                    },
                )
                for req in cloud.requests:
                    self.assertEqual(req.get_header("Authorization"), f"Bearer {OWN}")
                with patch("time.time", Mock(return_value=time.time() + 3600)):
                    acct.take("")
                self.assertEqual(len(cloud.refreshes), 2, "its lifetime is over")
                self.assertEqual(
                    (self.conf.read_bytes(), self.conf.stat().st_mtime_ns), before
                )

    def test_a_refresh_under_way_holds_up_no_one_asking_about_the_remote(self) -> None:
        acct = self.write("drive")
        asked, gate = threading.Event(), threading.Event()
        self.addCleanup(gate.set)

        def slow(req: urllib.request.Request, timeout: float = 0) -> io.BytesIO:
            if "oauth2" in req.full_url:
                asked.set()
                gate.wait(10)
                return io.BytesIO(b'{"access_token": "FRESH", "expires_in": 3600}')
            return io.BytesIO(b'{"startPageToken": "1"}')

        with patch.object(cloud_changes._OPENER, "open", slow):
            worker = threading.Thread(target=acct.take, args=("",))
            worker.start()
            self.assertTrue(asked.wait(5))
            started = time.monotonic()
            self.assertTrue(acct.supported(), "guacd's event loop asks this")
            self.assertLess(time.monotonic() - started, 1)
            gate.set()
            worker.join(5)

    def test_rclone_saving_its_token_keeps_ours_but_a_new_sign_in_does_not(
        self,
    ) -> None:
        acct = self.write("dropbox")
        cloud = self.answers({"cursor": "1"}, {"cursor": "2"}, {"cursor": "3"})
        acct.take("")
        self.write("dropbox", access_token="SAVED-BY-RCLONE")
        acct.take("")
        self.assertEqual(len(cloud.refreshes), 1)
        self.write("dropbox", refresh_token="signed in again")
        acct.take("")
        self.assertEqual(len(cloud.refreshes), 2)
        for req in cloud.requests:
            self.assertEqual(req.get_header("Authorization"), f"Bearer {OWN}")

    def test_a_cursor_of_another_sign_in_says_nothing(self) -> None:
        acct = self.write("dropbox")
        cloud = self.answers({"cursor": "C1"})
        cursor = acct.take("")
        self.write("dropbox", refresh_token="someone else")
        with self.assertRaisesRegex(CloudError, "account changed"):
            acct.probe(cursor)
        self.assertEqual(len(cloud.requests), 1)

    def test_no_secret_in_any_error(self) -> None:
        acct = self.write("drive")
        failures: list[object] = [
            401,
            urllib.error.URLError(OSError(f"refused {ACCESS}")),
            {"no": "token"},
        ]
        self.answers().refresh_answers = list(failures)
        for _ in failures:
            with self.assertRaises(CloudError) as caught:
                acct.take("")
            text = "".join(traceback.format_exception(caught.exception))
            for secret in (ACCESS, REFRESH, SECRET, "error_summary"):
                self.assertNotIn(secret, text)

    def test_an_answer_cut_short_is_no_answer(self) -> None:
        acct = self.write("drive")

        class Cut(io.BytesIO):
            def read(self, *args: Any) -> bytes:
                raise http.client.IncompleteRead(b'{"startPageToken": "PARTIAL-sekrit')

        self.answers(Cut())
        with self.assertRaisesRegex(CloudError, "no answer") as caught:
            acct.take("")
        text = "".join(traceback.format_exception(caught.exception))
        self.assertNotIn("PARTIAL-sekrit", text)


class Supported(Base):
    def test_only_plain_drive_and_dropbox_remotes(self) -> None:
        self.assertTrue(self.write("drive").supported())
        self.assertTrue(self.write("dropbox").supported())
        cloud = self.answers()
        for extra in (
            "team_drive = 0AbC\n",
            "root_folder_id = 1xyz\n",
            "scope = drive.file\n",
            "shared_with_me = true\n",
            "impersonate = someone\n",
            "service_account_file = /k.json\n",
            "root_namespace = 123\n",
            "chunk_size = 64M\n",
        ):
            with self.subTest(extra=extra):
                self.assertFalse(self.write("drive", extra=extra).supported())
        self.assertTrue(self.write("drive", extra="scope = drive\n").supported())
        for kind, scope in (
            ("drive", "drive.readonly"),
            ("drive", "drive,drive.appdata"),
            ("dropbox", "drive"),
        ):
            with self.subTest(kind=kind, scope=scope):
                extra = f"scope = {scope}\n"
                self.assertFalse(self.write(kind, extra=extra).supported())
        for kind in ("local", "crypt", "alias", "onedrive", "s3"):
            with self.subTest(kind=kind):
                self.assertFalse(self.write(kind).supported())
        for missing in ("client_id", "client_secret"):
            with self.subTest(missing=missing):
                self.write("drive")
                text = self.conf.read_text().replace(missing, "x_" + missing)
                self.conf.write_text(
                    text.replace(f"x_{missing} = ", f"{missing} = \n#")
                )
                self.assertFalse(Account(str(self.conf), "Box").supported())
        self.assertFalse(self.write("drive", refresh_token="").supported())
        self.assertFalse(Account(str(self.conf), "Nowhere").supported())
        self.assertFalse(
            Account(str(self.conf.parent / "none.conf"), "Box").supported()
        )
        with self.subTest("options from the environment"):
            with patch.dict(os.environ, {"RCLONE_CONFIG_BOX_TEAM_DRIVE": "0A"}):
                self.assertFalse(self.write("drive").supported())
            with patch.dict(os.environ, {"RCLONE_DRIVE_ROOT_FOLDER_ID": "1x"}):
                self.assertFalse(self.write("drive").supported())
        with self.subTest("encrypted rclone.conf"):
            self.conf.write_text(
                "# Encrypted rclone configuration File\n\nRCLONE_ENCRYPT_V0:\nabcdef==\n"
            )
            self.assertFalse(Account(str(self.conf), "Box").supported())
        self.assertEqual(cloud.requests + cloud.refreshes, [])

    def test_an_unsupported_remote_is_never_asked(self) -> None:
        acct = self.write("drive", extra="team_drive = 0AbC\n")
        cloud = self.answers()
        with self.assertRaises(CloudError):
            acct.take("")
        with self.assertRaises(CloudError):
            acct.probe("x:1")
        self.assertEqual(cloud.requests + cloud.refreshes, [])


if __name__ == "__main__":
    unittest.main()
