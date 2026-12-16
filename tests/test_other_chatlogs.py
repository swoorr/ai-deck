import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ai_deck import other_chatlogs as oc

T0 = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
SINCE = datetime(2026, 1, 1, tzinfo=timezone.utc)
UNTIL = datetime(2026, 12, 1, tzinfo=timezone.utc)


def ms(when: datetime) -> int:
    return int(when.timestamp() * 1000)


def make_db(path: Path, script: str, rows: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.executescript(script)
    for table, values in rows.items():
        for row in values:
            marks = ",".join("?" * len(row))
            con.execute(f"INSERT INTO {table} VALUES ({marks})", row)
    con.commit()
    con.close()


def run(client, home, env=None, since=SINCE, until=UNTIL):
    stats = {}
    out = list(oc.read(client, home=home, env=env or {}, since=since, until=until, stats=stats))
    return out, stats


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def listing(self):
        return sorted(str(p.relative_to(self.home)) for p in self.home.rglob("*"))


class RootsTest(Base):
    def test_known_roots(self):
        env = {"XDG_DATA_HOME": str(self.home / "data")}
        self.assertEqual(oc.roots("opencode", self.home, env), [self.home / "data" / "opencode"])
        self.assertEqual(oc.roots("opencode", self.home, {}),
                         [self.home / ".local" / "share" / "opencode"])
        cursor = oc.roots("cursor", self.home, {})
        self.assertIn(self.home / ".cursor" / "projects", cursor)
        self.assertIn(self.home / "Library" / "Application Support" / "Cursor" / "User", cursor)
        self.assertIn(self.home / ".config" / "Cursor" / "User", cursor)
        with self.assertRaises(ValueError):
            oc.roots("other", self.home, {})

    def test_missing_everything_is_quiet(self):
        for client in oc.CLIENTS:
            out, stats = run(client, self.home)
            self.assertEqual(out, [])
            self.assertEqual(stats, {})


class CursorTranscriptTest(Base):
    def write(self, lines, *sub):
        d = self.home / ".cursor" / "projects" / "Users-me-proj" / "agent-transcripts"
        d = d.joinpath(*sub)
        d.mkdir(parents=True, exist_ok=True)
        path = d / "a.jsonl"
        path.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
        return path

    def test_user_lines_dated_filtered(self):
        path = self.write([
            {"role": "user", "timestamp": T0.isoformat(), "cwd": "/work/proj",
             "message": {"content": [{"type": "text",
                                      "text": "<user_info>os</user_info>\n<user_query>fix the bug</user_query>"}]}},
            {"role": "assistant", "timestamp": T0.isoformat(),
             "message": {"content": [{"type": "text", "text": "done"}]}},
            {"role": "user", "message": {"content": [{"type": "text", "text": "no date"}]}},
            {"role": "user", "timestamp": "2020-01-01T00:00:00Z", "message": {"content": "old"}},
            {"role": "user", "timestamp": ms(datetime.now(timezone.utc) + timedelta(days=3)),
             "message": {"content": "future"}},
            {"role": "user", "timestamp": "2026-06-01T10:00:00",  # naive -> undated
             "message": {"content": "naive"}},
            {"role": "user", "timestamp": ms(T0), "message": {"content": [
                {"type": "tool_result", "content": "tool output"}]}},
            {"role": "user", "timestamp": ms(T0),
             "message": {"content": "<attached_files>secret file</attached_files>"}},
            {"role": "user", "timestamp": ms(T0), "message": {"content": "# AGENTS.md instructions"}},
        ])
        old = path.stat().st_mtime
        out, stats = run("cursor", self.home, until=datetime.now(timezone.utc) + timedelta(days=30))
        self.assertEqual(out, [(T0, Path("/work/proj"), "fix the bug")])
        self.assertEqual(stats["files"], 1)
        self.assertEqual(stats["undated"], 2)
        self.assertEqual(stats["out_of_range"], 1)
        self.assertEqual(stats["future"], 1)
        self.assertEqual(stats["skipped"], 3)
        self.assertEqual(stats["messages"], 1)
        self.assertEqual(path.stat().st_mtime, old)

    def test_no_mtime_fallback_and_relative_path(self):
        self.write([{"role": "user", "cwd": "relative/dir", "message": {"content": "hello"}}])
        out, stats = run("cursor", self.home)
        self.assertEqual(out, [])
        self.assertEqual(stats["undated"], 1)

    def test_relative_cwd_gives_none(self):
        self.write([{"role": "user", "timestamp": ms(T0), "cwd": "rel", "message": {"content": "hi"}}])
        out, _ = run("cursor", self.home)
        self.assertEqual(out, [(T0, None, "hi")])

    def test_subagent_dirs_and_symlinks_skipped(self):
        line = [{"role": "user", "timestamp": ms(T0), "message": {"content": "sub"}}]
        self.write(line, "abc", "subagents")
        real = Path(self._tmp.name) / "outside"
        real.mkdir()
        (real / "x.jsonl").write_text(json.dumps(line[0]) + "\n")
        link = self.home / ".cursor" / "projects" / "Users-me-proj" / "agent-transcripts" / "linked"
        os.symlink(real, link)
        out, stats = run("cursor", self.home)
        self.assertEqual(out, [])
        self.assertEqual(stats["subagent_skipped"], 1)
        self.assertEqual(stats["symlinks"], 1)

    def test_bad_and_unreadable_lines(self):
        path = self.write([])
        path.write_text('not json\n{"role": "user", "timestamp": %d, "message": {"content": "ok"}}\n' % ms(T0))
        out, stats = run("cursor", self.home)
        self.assertEqual([t for _, _, t in out], ["ok"])
        self.assertEqual(stats["bad_lines"], 1)


class CursorStateTest(Base):
    def setUp(self):
        super().setUp()
        self.user = self.home / "Library" / "Application Support" / "Cursor" / "User"

    def build(self, bubbles, composers=None):
        rows = [(f"bubbleId:{cid}:{bid}", json.dumps(data)) for cid, bid, data in bubbles]
        rows += [(f"composerData:{cid}", json.dumps(data)) for cid, data in (composers or {}).items()]
        rows.append(("other:key", "private"))
        make_db(self.user / "globalStorage" / "state.vscdb",
                "CREATE TABLE ItemTable (key TEXT UNIQUE, value BLOB);"
                "CREATE TABLE cursorDiskKV (key TEXT UNIQUE, value BLOB);",
                {"cursorDiskKV": rows})
        ws = self.user / "workspaceStorage" / "hash1"
        ws.mkdir(parents=True)
        (ws / "workspace.json").write_text(json.dumps({"folder": "file:///work/my%20proj"}))
        make_db(ws / "state.vscdb", "CREATE TABLE ItemTable (key TEXT UNIQUE, value BLOB);",
                {"ItemTable": [("composer.composerData",
                                json.dumps({"allComposers": [{"composerId": "c1"}]}))]})

    def test_bubbles(self):
        self.build([
            ("c1", "b1", {"type": 1, "text": "user ask", "createdAt": T0.isoformat().replace("+00:00", "Z")}),
            ("c1", "b2", {"type": 2, "text": "ai answer", "createdAt": T0.isoformat()}),
            ("c1", "b3", {"type": 1, "text": "undated"}),
            ("c2", "b1", {"type": 1, "text": "no project", "createdAt": ms(T0)}),
            ("c3", "b1", {"type": 1, "text": "child", "createdAt": ms(T0)}),
            ("c1", "b4", {"type": 1, "text": "", "createdAt": ms(T0)}),
        ], composers={"c1": {"createdAt": ms(T0)}, "c3": {"parentComposerId": "c1"}})
        before = self.listing()
        out, stats = run("cursor", self.home)
        self.assertEqual(sorted(out, key=lambda r: r[2]), [
            (T0, None, "no project"), (T0, Path("/work/my proj"), "user ask")])
        self.assertEqual(stats["undated"], 1)
        self.assertEqual(stats["subagent_skipped"], 1)
        self.assertEqual(stats["skipped"], 1)
        # Read-only: no -wal/-shm/-journal files appear.
        self.assertEqual(self.listing(), before)

    def test_no_table(self):
        make_db(self.user / "globalStorage" / "state.vscdb", "CREATE TABLE ItemTable (key TEXT, value BLOB);", {})
        out, stats = run("cursor", self.home)
        self.assertEqual(out, [])
        self.assertEqual(stats["no_table"], 1)

    def test_corrupt_db(self):
        p = self.user / "globalStorage" / "state.vscdb"
        p.parent.mkdir(parents=True)
        p.write_bytes(b"not a database at all" * 50)
        out, stats = run("cursor", self.home)
        self.assertEqual(out, [])
        self.assertEqual(stats["unreadable"], 1)

    def test_symlinked_db_skipped(self):
        real = Path(self._tmp.name) / "real.vscdb"
        make_db(real, "CREATE TABLE cursorDiskKV (key TEXT, value BLOB);", {})
        (self.user / "globalStorage").mkdir(parents=True)
        os.symlink(real, self.user / "globalStorage" / "state.vscdb")
        out, stats = run("cursor", self.home)
        self.assertEqual(stats, {"symlinks": 1})


V1 = """
CREATE TABLE session (id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT, slug TEXT,
  directory TEXT NOT NULL, title TEXT, version TEXT, time_created INTEGER, time_updated INTEGER);
CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER,
  time_updated INTEGER, data TEXT NOT NULL);
CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT, time_created INTEGER,
  time_updated INTEGER, data TEXT NOT NULL);
"""

V2 = """
CREATE TABLE session_v2 (id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT, slug TEXT,
  directory TEXT NOT NULL, time_created INTEGER, time_updated INTEGER);
CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, type TEXT, seq INTEGER,
  time_created INTEGER, time_updated INTEGER, data TEXT NOT NULL);
"""


class OpenCodeTest(Base):
    def setUp(self):
        super().setUp()
        self.data = self.home / "xdg"
        self.env = {"XDG_DATA_HOME": str(self.data)}
        self.dir = self.data / "opencode"

    def test_v1_db(self):
        t = ms(T0)
        msg = lambda role, when=t: json.dumps({"role": role, "time": {"created": when}})
        part = lambda text, **kw: json.dumps({"type": "text", "text": text, **kw})
        make_db(self.dir / "opencode.db", V1, {
            "session": [("s1", "p", None, "x", "/work/a", "t", "1", t, t),
                        ("s2", "p", "s1", "x", "/work/a", "t", "1", t, t)],
            "message": [("m1", "s1", t, t, msg("user")),
                        ("m2", "s1", t, t, msg("assistant")),
                        ("m3", "s2", t, t, msg("user")),
                        ("m4", "s1", t, t, msg("user", ms(datetime(2025, 1, 1, tzinfo=timezone.utc)))),
                        ("m5", "s1", t, t, json.dumps({"role": "user"})),
                        ("m6", "s1", t, t, msg("user"))],
            "part": [("p1", "m1", "s1", t, t, part("hello opencode")),
                     ("p2", "m1", "s1", t, t, part("AGENTS.md body", synthetic=True)),
                     ("p3", "m1", "s1", t, t, json.dumps({"type": "file", "url": "x"})),
                     ("p4", "m2", "s1", t, t, part("assistant text")),
                     ("p5", "m3", "s2", t, t, part("subagent prompt")),
                     ("p6", "m4", "s1", t, t, part("old")),
                     ("p7", "m5", "s1", t, t, part("dateless")),
                     ("p8", "m6", "s1", t, t, part("only injected", ignored=True))],
        })
        before = self.listing()
        out, stats = run("opencode", self.home, self.env)
        self.assertEqual(out, [(T0, Path("/work/a"), "hello opencode")])
        self.assertEqual(stats["files"], 1)
        self.assertEqual(stats["subagent_skipped"], 1)
        self.assertEqual(stats["out_of_range"], 1)
        self.assertEqual(stats["undated"], 1)
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(self.listing(), before)

    def test_v2_db(self):
        t = ms(T0)
        make_db(self.dir / "opencode-beta.db", V2, {
            "session_v2": [("s1", "p", None, "x", "/work/b", t, t)],
            "session_message": [
                ("m1", "s1", "user", 1, t, t, json.dumps({"text": "v2 hi", "time": {"created": t}})),
                ("m2", "s1", "synthetic", 2, t, t, json.dumps({"text": "injected", "time": {"created": t}})),
                ("m3", "s1", "user", 3, t, t, json.dumps({"text": "fallback col"})),
            ]})
        out, stats = run("opencode", self.home, self.env)
        self.assertEqual(out, [(T0, Path("/work/b"), "v2 hi"), (T0, Path("/work/b"), "fallback col")])

    def test_db_without_tables(self):
        make_db(self.dir / "opencode.db", "CREATE TABLE kv (k TEXT);", {})
        out, stats = run("opencode", self.home, self.env)
        self.assertEqual(out, [])
        self.assertEqual(stats["no_table"], 1)

    def test_legacy_storage_and_dedupe(self):
        t = ms(T0)
        st = self.dir / "storage"

        def put(rel, data):
            p = st / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(data))

        put("session/proj1/ses_1.json", {"id": "ses_1", "directory": "/work/c"})
        put("session/proj1/ses_2.json", {"id": "ses_2", "directory": "/work/c", "parentID": "ses_1"})
        put("message/ses_1/msg_1.json", {"id": "msg_1", "role": "user", "time": {"created": t}})
        put("message/ses_1/msg_2.json", {"id": "msg_2", "role": "assistant", "time": {"created": t}})
        put("message/ses_1/msg_3.json", {"id": "msg_3", "role": "user", "time": {"created": t}})
        put("message/ses_2/msg_9.json", {"id": "msg_9", "role": "user", "time": {"created": t}})
        put("part/msg_1/prt_1.json", {"type": "text", "text": "legacy hi"})
        put("part/msg_3/prt_1.json", {"type": "text", "text": "already in db"})
        put("part/msg_9/prt_1.json", {"type": "text", "text": "sub"})
        make_db(self.dir / "opencode.db", V1, {
            "session": [("ses_1", "p", None, "x", "/work/c", "t", "1", t, t)],
            "message": [("msg_3", "ses_1", t, t, json.dumps({"role": "user", "time": {"created": t}}))],
            "part": [("prt_1", "msg_3", "ses_1", t, t, json.dumps({"type": "text", "text": "already in db"}))],
        })
        out, stats = run("opencode", self.home, self.env)
        self.assertEqual(sorted(x[2] for x in out), ["already in db", "legacy hi"])
        self.assertEqual(stats["subagent_skipped"], 1)

    def test_since_until_per_message(self):
        a, b = T0, T0 + timedelta(days=10)
        make_db(self.dir / "opencode.db", V1, {
            "session": [("s1", "p", None, "x", "/w", "t", "1", 0, 0)],
            "message": [("m1", "s1", 0, 0, json.dumps({"role": "user", "time": {"created": ms(a)}})),
                        ("m2", "s1", 0, 0, json.dumps({"role": "user", "time": {"created": ms(b)}}))],
            "part": [("p1", "m1", "s1", 0, 0, json.dumps({"type": "text", "text": "a"})),
                     ("p2", "m2", "s1", 0, 0, json.dumps({"type": "text", "text": "b"}))]})
        out, stats = run("opencode", self.home, self.env,
                         since=T0 + timedelta(days=1), until=T0 + timedelta(days=11))
        self.assertEqual([x[2] for x in out], ["b"])
        self.assertEqual(stats["out_of_range"], 1)


if __name__ == "__main__":
    unittest.main()
