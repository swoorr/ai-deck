"""Tests for skills/whatsapp-reader against a synthetic WhatsApp database.

Nothing here opens the WhatsApp app or touches the real database: WA_CONTAINER points at a
temporary folder with fake ZWA* tables, and every UI/subprocess call is patched to fail.
"""
import contextlib
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True  # keep the skill folder free of __pycache__
SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "whatsapp-reader" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import wa  # noqa: E402
import send  # noqa: E402

PERSON, GROUP, STATUS, CHANNEL = 0, 1, 3, 5
ALICE_JID = "15550000001@s.whatsapp.net"
BOB_JID = "15550000004@s.whatsapp.net"

CHAT_SCHEMA = """
create table ZWACHATSESSION (Z_PK integer primary key, ZCONTACTJID text, ZPARTNERNAME text,
  ZSESSIONTYPE integer, ZUNREADCOUNT integer, ZARCHIVED integer, ZLASTMESSAGEDATE real,
  ZLASTMESSAGETEXT text, ZLASTMESSAGE integer, ZREMOVED integer, ZHIDDEN integer);
create table ZWAMESSAGE (Z_PK integer primary key, ZCHATSESSION integer, ZISFROMME integer,
  ZMESSAGEDATE real, ZMESSAGETYPE integer, ZTEXT text, ZFROMJID text, ZPUSHNAME text,
  ZSTARRED integer, ZGROUPMEMBER integer, ZMEDIAITEM integer, ZPARENTMESSAGE integer);
create table ZWAGROUPMEMBER (Z_PK integer primary key, ZMEMBERJID text, ZCONTACTNAME text, ZFIRSTNAME text);
create table ZWAMEDIAITEM (Z_PK integer primary key, ZTITLE text, ZMEDIALOCALPATH text,
  ZMOVIEDURATION real, ZVCARDNAME text, ZLATITUDE real, ZLONGITUDE real);
create table ZWAPROFILEPUSHNAME (ZJID text, ZPUSHNAME text);
"""


def build_fixture(folder: Path, t0: float) -> None:
    """Fake ChatStorage.sqlite + ContactsV2.sqlite. t0 = Apple timestamp of the first message."""
    m = lambda minutes: t0 + minutes * 60  # noqa: E731
    pinned_sort = t0 + 86400 * 365 * 5
    con = sqlite3.connect(folder / "ChatStorage.sqlite")
    con.executescript(CHAT_SCHEMA)
    con.executemany("insert into ZWACHATSESSION values (?,?,?,?,?,?,?,?,?,?,?)", [
        (1, ALICE_JID, "Alice Example", PERSON, 2, 0, m(4), "", 5, 0, 0),
        (2, "120363000000000001@g.us", "Project Team", GROUP, 0, 0, pinned_sort, "", 7, 0, 0),
        (3, "status@broadcast", None, STATUS, 1, 0, m(9), "", 8, 0, 0),
        (4, "15550000002@s.whatsapp.net", "Alice Cooper", PERSON, 0, 1, m(-60), "", 9, 0, 0),
        (5, "120363000000000002@newsletter", "News Channel", CHANNEL, 0, 0, m(-120), "", None, 0, 0),
        (6, "15550000005@s.whatsapp.net", "Removed Person", PERSON, 0, 0, m(-30), "", None, 1, 0),
        (7, "123456789@lid", None, PERSON, 0, 0, m(-200), "", 10, 0, 0),
    ])
    con.executemany("insert into ZWAGROUPMEMBER values (?,?,?,?)", [(1, BOB_JID, "Bob Builder", "Bob")])
    con.executemany("insert into ZWAMEDIAITEM values (?,?,?,?,?,?,?)", [
        (1, None, "Media/photo.jpg", None, None, None, None),
        (2, "secret.pdf", "../../../../etc/passwd", None, None, None, None),
    ])
    con.executemany("insert into ZWAPROFILEPUSHNAME values (?,?)", [("15550000009@s.whatsapp.net", "Pushy")])
    con.executemany("insert into ZWAMESSAGE values (?,?,?,?,?,?,?,?,?,?,?,?)", [
        (1, 1, 0, m(0), 0, "Hello from Alice", ALICE_JID, None, 0, None, None, None),
        (2, 1, 1, m(1), 0, "Invoice sent", None, None, 1, None, None, None),
        (3, 1, 0, m(2), 0, "Işık raporu hazır", ALICE_JID, None, 0, None, None, None),
        (4, 1, 0, m(2.5), 10, None, ALICE_JID, None, 0, None, None, None),  # empty system noise
        (5, 1, 0, m(4), 1, None, ALICE_JID, None, 0, None, 1, None),        # photo
        (6, 2, 0, m(5), 0, "Meeting at 10", BOB_JID, "Bobby", 0, 1, None, None),
        (7, 2, 1, m(6), 0, "OK", None, None, 0, None, None, 6),             # reply to 6
        (8, 3, 0, m(9), 0, "status text", None, None, 0, None, None, None),
        (9, 4, 0, m(-60), 8, "", None, None, 0, None, 2, None),             # document, bad path
        (10, 7, 0, m(-200), 0, "From an LID contact", "123456789@lid", None, 0, None, None, None),
    ])
    con.commit()
    con.close()
    c = sqlite3.connect(folder / "ContactsV2.sqlite")
    c.execute("create table ZWAADDRESSBOOKCONTACT (ZWHATSAPPID text, ZLID text, ZFULLNAME text, "
              "ZBUSINESSNAME text, ZGIVENNAME text)")
    c.execute("insert into ZWAADDRESSBOOKCONTACT values (?,?,?,?,?)",
              ("15550000003@s.whatsapp.net", "123456789@lid", "Carol Contact", None, None))
    c.commit()
    c.close()
    (folder / "Message" / "Media").mkdir(parents=True)
    (folder / "Message" / "Media" / "photo.jpg").write_bytes(b"jpg")


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def forbid_subprocess(*args, **kwargs):
    raise AssertionError(f"unexpected subprocess call: {args!r}")


class Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.folder = Path(cls._tmp.name)
        start = (datetime.now() - timedelta(hours=2)).replace(second=0, microsecond=0)
        cls.start = start
        cls.t0 = wa.to_apple(start)
        build_fixture(cls.folder, cls.t0)
        cls.db = cls.folder / "ChatStorage.sqlite"

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def setUp(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("WA_")}
        env["WA_CONTAINER"] = str(self.folder)
        patcher = patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.wa = wa.WA()
        self.addCleanup(self.wa.close)

    def at(self, minutes: float) -> str:
        return (self.start + timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M")


class ReaderTests(Fixture):
    def test_paths_follow_the_container_variable(self):
        self.assertEqual(wa.chat_db(), self.db)
        self.assertEqual(wa.contacts_db(), self.folder / "ContactsV2.sqlite")
        with patch.dict(os.environ, {"WA_CONTAINER": ""}):
            self.assertEqual(wa.chat_db(), Path.home() / "Library/Group Containers/"
                             "group.net.whatsapp.WhatsApp.shared/ChatStorage.sqlite")

    def test_chats_hide_status_removed_and_mark_pinned(self):
        rows = self.wa.chats(limit=0)
        ids = [r["id"] for r in rows]
        self.assertEqual(ids[0], 2)  # pinned sorts first
        self.assertNotIn(3, ids)     # status
        self.assertNotIn(6, ids)     # removed
        self.assertIn(5, ids)        # channels stay visible for reading
        team = rows[0]
        self.assertTrue(team["pinned"])
        self.assertEqual(team["type"], "group")
        self.assertEqual(team["last"], self.at(6))  # real last-message time, not the pin date

    def test_chat_filters(self):
        self.assertEqual({c["id"] for c in self.wa.chats("ALICE", limit=0)}, {1, 4})
        self.assertEqual([c["id"] for c in self.wa.chats(unread=True, limit=0)], [1])
        self.assertEqual([c["id"] for c in self.wa.chats(kind=GROUP, limit=0)], [2])
        self.assertEqual([c["id"] for c in self.wa.chats(archived=True, limit=0)], [4])
        self.assertEqual([c["id"] for c in self.wa.chats("+1 555 000 0002", limit=0)], [4])
        self.assertEqual(len(self.wa.chats(limit=2)), 2)

    def test_lid_chat_name_comes_from_address_book(self):
        lid = self.wa.resolve_chat("7")
        self.assertEqual(lid["name"], "Carol Contact")
        self.assertEqual(self.wa.phone_of("123456789@lid"), "15550000003")
        self.assertEqual(self.wa.phone_of(ALICE_JID), "15550000001")
        self.assertIsNone(self.wa.phone_of("120363000000000001@g.us"))

    def test_resolve_chat(self):
        self.assertEqual(self.wa.resolve_chat("1")["name"], "Alice Example")
        self.assertEqual(self.wa.resolve_chat("alice example")["id"], 1)
        self.assertEqual(self.wa.resolve_chat(ALICE_JID)["id"], 1)
        self.assertEqual(self.wa.resolve_chat("project")["id"], 2)
        with self.assertRaises(wa.LookupFailed) as amb:
            self.wa.resolve_chat("Alice")
        self.assertEqual({c["id"] for c in amb.exception.candidates}, {1, 4})
        with self.assertRaises(wa.LookupFailed) as missing:
            self.wa.resolve_chat("Nobody")
        self.assertEqual(missing.exception.candidates, [])

    def test_read_chat_oldest_first_without_noise(self):
        msgs = self.wa.messages(1, order="asc", limit=0)
        self.assertEqual([m["id"] for m in msgs], [1, 2, 3, 5])
        self.assertEqual(msgs[0]["sender"], "Alice Example")
        self.assertEqual(msgs[0]["date"], self.at(0))
        self.assertEqual(msgs[1]["sender"], "Me")
        self.assertTrue(msgs[1]["starred"])
        self.assertEqual(msgs[3]["text"], "[photo]")
        with_noise = self.wa.messages(1, show_all=True, limit=0)
        self.assertIn(4, [m["id"] for m in with_noise])

    def test_group_sender_and_reply(self):
        msgs = self.wa.messages(2, order="asc", limit=0)
        self.assertEqual(msgs[0]["sender"], "Bob Builder")
        self.assertEqual(msgs[1]["reply_to"], "Meeting at 10")

    def test_limit_keeps_the_newest(self):
        self.assertEqual([m["id"] for m in self.wa.messages(1, limit=2, order="asc")], [3, 5])

    def test_search_folds_case_accents_and_turkish_i(self):
        self.assertEqual([m["id"] for m in self.wa.messages(text="ISIK RAPORU")], [3])
        self.assertEqual([m["id"] for m in self.wa.messages(text="işık")], [3])
        self.assertEqual([m["id"] for m in self.wa.messages(text="INVOICE")], [2])
        self.assertEqual([m["id"] for m in self.wa.messages(text="secret")], [9])  # media title
        self.assertEqual(self.wa.messages(text="status"), [])  # status chats excluded
        self.assertEqual(self.wa.messages(2, text="Hello"), [])  # scoped to chat

    def test_date_and_direction_filters(self):
        since, until = self.t0 + 60, self.t0 + 180
        self.assertEqual([m["id"] for m in self.wa.messages(1, since, until, order="asc")], [2, 3])
        self.assertEqual([m["id"] for m in self.wa.messages(1, from_me=True)], [2])
        self.assertNotIn(2, [m["id"] for m in self.wa.messages(1, from_me=False)])

    def test_media_paths_stay_inside_the_container(self):
        photo = self.wa.messages(1, media=True, limit=1)[0]
        self.assertEqual(Path(photo["media"]), (self.folder / "Message/Media/photo.jpg").resolve())
        doc = self.wa.messages(4, media=True, limit=1)[0]
        self.assertEqual(doc["media"], "(invalid path)")

    def test_unread_returns_only_incoming_unread(self):
        out = self.wa.unread()
        self.assertEqual([c["id"] for c in out], [1])
        self.assertEqual([m["id"] for m in out[0]["messages"]], [3, 5])
        self.assertTrue(all(not m["from_me"] for m in out[0]["messages"]))

    def test_info_has_counts_but_no_content(self):
        info = self.wa.info()
        self.assertEqual(info["messages"], 10)
        self.assertEqual(info["chats"], 6)
        self.assertEqual(info["unread_chats"], 1)
        self.assertEqual(info["last_message"], self.at(9))
        self.assertNotIn("Hello", json.dumps(info))

    def test_parse_when(self):
        midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        self.assertEqual(wa.parse_when("today"), wa.to_apple(midnight))
        self.assertEqual(wa.parse_when("bugün"), wa.to_apple(midnight))
        self.assertEqual(wa.parse_when("yesterday"), wa.to_apple(midnight - timedelta(days=1)))
        self.assertEqual(wa.parse_when("2026-01-02"), wa.to_apple(datetime(2026, 1, 2)))
        self.assertEqual(wa.parse_when("02.01.2026 14:30"), wa.to_apple(datetime(2026, 1, 2, 14, 30)))
        self.assertAlmostEqual(wa.parse_when("3d"), wa.to_apple(datetime.now() - timedelta(days=3)), delta=5)
        self.assertIsNone(wa.parse_when(None))
        for bad in ("soon", "3x", "2026-13-40", "d"):
            with self.assertRaises(ValueError):
                wa.parse_when(bad)

    def test_database_is_never_modified(self):
        before = sha(self.db)
        self.wa.chats(limit=0)
        self.wa.messages(text="alice")
        self.wa.unread()
        self.wa.info()
        with self.assertRaises(sqlite3.OperationalError):
            self.wa.con.execute("delete from ZWAMESSAGE")
        with self.assertRaises(sqlite3.OperationalError):
            self.wa.con.execute("create table x(y)")
        self.assertEqual(sha(self.db), before)

    def test_missing_database_exits(self):
        with patch.dict(os.environ, {"WA_CONTAINER": str(self.folder / "nope")}):
            with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as ex:
                wa.WA()
        self.assertEqual(ex.exception.code, 1)
        self.assertIn("database not found", err.getvalue())

    def test_tmux_fallback_is_opt_in(self):
        with patch("subprocess.run", side_effect=forbid_subprocess):
            self.assertIsNone(wa.run_in_tmux(SCRIPTS / "wa.py", ["info"], timeout=1))


class ReaderCliTests(Fixture):
    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = wa.main(list(argv))
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def test_json_read_and_text_output(self):
        code, out, _ = self.run_main("--json", "read", "1", "-n", "2")
        self.assertEqual(code, 0)
        self.assertEqual([m["id"] for m in json.loads(out)], [3, 5])
        code, out, _ = self.run_main("chats", "--unread")
        self.assertEqual(code, 0)
        self.assertIn("Alice Example (2 unread)", out)
        code, out, _ = self.run_main("unread")
        self.assertIn("## Alice Example", out)

    def test_ambiguous_and_bad_date_exit_2(self):
        code, _, err = self.run_main("read", "Alice")
        self.assertEqual(code, 2)
        self.assertIn("Alice Cooper", err)
        code, _, err = self.run_main("search", "x", "--since", "someday")
        self.assertEqual(code, 2)
        self.assertIn("cannot parse date", err)

    def test_script_runs_as_a_process(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("WA_")}
        env["WA_CONTAINER"] = str(self.folder)
        r = subprocess.run([sys.executable, str(SCRIPTS / "wa.py"), "--json", "search", "invoice"],
                           capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([m["text"] for m in json.loads(r.stdout)], ["Invoice sent"])
        env["WA_CONTAINER"] = str(self.folder / "missing")
        r = subprocess.run([sys.executable, str(SCRIPTS / "wa.py"), "info"],
                           capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 1)


class SendTests(Fixture):
    def run_send(self, *argv, ax=False):
        out, err = io.StringIO(), io.StringIO()
        with patch("subprocess.run", side_effect=forbid_subprocess), \
                patch.object(send, "ax_trusted", return_value=ax), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = send.main(list(argv))
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def test_requires_text_or_file(self):
        code, _, err = self.run_send("1")
        self.assertEqual(code, 2)
        self.assertIn("required", err)
        code, _, _ = self.run_send("1", "-m", "   ")
        self.assertEqual(code, 2)

    def test_text_sources_are_exclusive_and_validated(self):
        code, _, _ = self.run_send("1", "-m", "a", "--text-file", "x.txt")
        self.assertEqual(code, 2)
        code, _, err = self.run_send("1", "--file", str(self.folder / "missing.pdf"))
        self.assertEqual(code, 2)
        self.assertIn("file not found", err)
        code, _, err = self.run_send("1", "-m", "x" * (send.MAX_TEXT + 1))
        self.assertEqual(code, 2)

    def test_dry_run_is_default_and_touches_no_ui(self):
        code, out, _ = self.run_send("Project Team", "-m", "Hi team", "--json")
        self.assertEqual(code, 0)
        plan = json.loads(out)
        self.assertTrue(plan["dry_run"])
        self.assertEqual((plan["chat_id"], plan["type"], plan["route"]), (2, "group", "search"))
        self.assertIsNone(plan["duplicate_of"])
        code, out, _ = self.run_send("1", "-m", "Hi")
        self.assertEqual(code, 0)
        self.assertIn("PREVIEW (not sent)", out)

    def test_person_routes(self):
        code, out, _ = self.run_send("Alice Example", "-m", "Hi", "--json")
        self.assertEqual(json.loads(out)["route"], "url")
        code, out, _ = self.run_send("7", "-m", "Hi", "--json")  # LID contact resolved via address book
        self.assertEqual(json.loads(out)["route"], "url")
        code, out, _ = self.run_send("+1 555 000 0099", "-m", "Hi", "--json")
        plan = json.loads(out)
        self.assertEqual((code, plan["chat_id"], plan["jid"]), (0, None, "15550000099@s.whatsapp.net"))

    def test_text_file(self):
        f = self.folder / "msg.txt"
        f.write_text("line one\r\nline two\n")
        code, out, _ = self.run_send("1", "--text-file", str(f), "--json")
        self.assertEqual(json.loads(out)["text"], "line one\nline two")

    def test_refuses_non_sendable_and_bad_targets(self):
        for ref in ("3", "News Channel"):
            code, _, err = self.run_send(ref, "-m", "x")
            self.assertEqual(code, 2, ref)
            self.assertIn("only people and groups", err)
        for ref in ("Alice", "Nobody", "+12ab", "+123"):
            code, _, _ = self.run_send(ref, "-m", "x")
            self.assertEqual(code, 2, ref)

    def test_duplicate_is_flagged_and_refused(self):
        code, out, _ = self.run_send("1", "-m", "  Invoice sent\n", "--json")
        self.assertEqual(json.loads(out)["duplicate_of"], 2)
        code, _, err = self.run_send("1", "-m", "Invoice sent", "--yes", ax=True)
        self.assertEqual(code, 6)
        self.assertIn("nothing sent", err)

    def test_yes_without_accessibility_exits_3_before_any_ui(self):
        code, _, err = self.run_send("1", "-m", "fresh text", "--yes")
        self.assertEqual(code, 3)
        self.assertIn("Accessibility", err)
        code, _, _ = self.run_send("2", "--open-only")
        self.assertEqual(code, 3)

    def test_helpers(self):
        self.assertEqual(send.parse_phone("+90 (555) 000-00-00"), "905550000000")
        self.assertIsNone(send.parse_phone("Alice"))
        self.assertEqual(send.applescript_str('/tmp/a "b"\\c'), '"/tmp/a \\"b\\"\\\\c"')
        self.assertEqual(send.norm("a\r\nb c  "), "a\nb\nc")
        self.assertEqual(send.clean("‪Project Team‬"), "Project Team")


class CleanlinessTests(unittest.TestCase):
    def test_no_machine_specific_values(self):
        skill = SCRIPTS.parent
        banned = ("/Users/", "swor", "com.swor", "imros", "HOTFIX", "+905", ".config/ai-hub")
        for path in [skill / "SKILL.md", *sorted(SCRIPTS.iterdir()), *sorted((skill / "agents").iterdir())]:
            if path.is_file():
                body = path.read_text(encoding="utf-8")
                for word in banned:
                    self.assertNotIn(word, body, f"{word!r} in {path.name}")


if __name__ == "__main__":
    unittest.main()
