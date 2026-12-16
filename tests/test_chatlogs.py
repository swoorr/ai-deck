import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from ai_deck import chatlogs

SINCE = datetime(2026, 12, 1, tzinfo=timezone.utc)
UNTIL = datetime(2026, 12, 31, tzinfo=timezone.utc)


def write(path: Path, entries) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as stream:
        for entry in entries:
            stream.write(entry if isinstance(entry, str) else json.dumps(entry))
            stream.write("\n")
    return path


def claude_user(text, ts="2026-12-10T10:00:00Z", cwd="/work/app", **extra):
    entry = {"type": "user", "timestamp": ts, "cwd": cwd, "uuid": text,
             "message": {"role": "user", "content": text}}
    entry.update(extra)
    return entry


def codex(kind, payload, ts="2026-12-10T10:00:00.000Z"):
    return {"timestamp": ts, "type": kind, "payload": payload}


class ChatlogsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def collect(self, client, env=None, since=SINCE, until=UNTIL):
        stats = {}
        rows = list(chatlogs.read(client, home=self.home, env=env or {},
                                  since=since, until=until, stats=stats))
        return rows, stats

    def test_roots_defaults_and_env(self):
        self.assertEqual(chatlogs.roots("claude", self.home, {}),
                         [self.home / ".claude" / "projects"])
        self.assertEqual(chatlogs.roots("codex", self.home, {}),
                         [self.home / ".codex" / "sessions", self.home / ".codex" / "archived_sessions"])
        self.assertEqual(chatlogs.roots("claude", self.home, {"CLAUDE_CONFIG_DIR": "/x/cl"}),
                         [Path("/x/cl/projects")])
        self.assertEqual(chatlogs.roots("codex", self.home, {"CODEX_HOME": "~/cx"})[0],
                         self.home / "cx" / "sessions")
        self.assertEqual(chatlogs.roots("codex", self.home, {"CODEX_HOME": "relative"})[0],
                         self.home / ".codex" / "sessions")
        with self.assertRaises(ValueError):
            chatlogs.roots("gemini", self.home, {})

    def test_rejects_naive_bounds_and_unknown_client(self):
        with self.assertRaises(ValueError):
            self.collect("claude", since=datetime(2026, 12, 1))
        with self.assertRaises(ValueError):
            self.collect("cursor")

    def test_claude_typed_messages_only(self):
        project = self.home / ".claude" / "projects" / "-work-app"
        write(project / "s1.jsonl", [
            claude_user("fix the login bug"),
            claude_user("list form", ts="2026-12-10T10:01:00+03:00",
                        message={"role": "user", "content": [{"type": "text", "text": "list form"}]}),
            claude_user("tool", message={"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "x", "content": "secret output"}]}),
            claude_user("meta", isMeta=True),
            claude_user("side", isSidechain=True),
            claude_user("<command-name>/clear</command-name>"),
            claude_user("<system-reminder>be nice</system-reminder>"),
            claude_user("# AGENTS.md instructions for /x\nrules"),
            claude_user("relative cwd", cwd="work/app"),
            claude_user("no tz", ts="2026-12-10T10:00:00"),
            claude_user("bad date", ts="yesterday"),
            claude_user("too old", ts="2026-11-30T23:59:59Z"),
            {"type": "assistant", "timestamp": "2026-12-10T10:00:00Z",
             "message": {"role": "assistant", "content": "assistant text"}},
            "{not json",
            "[1, 2]",
        ])
        write(project / "s1" / "subagents" / "agent-a.jsonl", [claude_user("subagent prompt")])
        write(project / "agent-b.jsonl", [claude_user("old style subagent")])
        write(project / "notes.txt", ["fix the login bug"])
        rows, stats = self.collect("claude")
        texts = [text for _, _, text in rows]
        self.assertEqual(texts, ["fix the login bug", "list form", "relative cwd"])
        self.assertEqual(rows[0][0], datetime(2026, 12, 10, 10, tzinfo=timezone.utc))
        self.assertEqual(rows[1][0], datetime(2026, 12, 10, 7, 1, tzinfo=timezone.utc))
        self.assertEqual(rows[0][1], Path("/work/app"))
        self.assertIsNone(rows[2][1])
        self.assertEqual(stats["files"], 1)
        self.assertEqual(stats["undated"], 2)
        self.assertEqual(stats["out_of_range"], 1)
        self.assertEqual(stats["malformed"], 2)
        self.assertEqual(stats["skipped_files"], 1)
        for value in stats.values():
            self.assertIsInstance(value, int)

    def test_claude_config_dir_and_cross_file_dedup(self):
        base = self.home / "alt"
        write(base / "projects" / "p" / "a.jsonl", [claude_user("same message")])
        write(base / "projects" / "p" / "b.jsonl", [claude_user("same message"),
                                                    claude_user("same message", cwd="/other")])
        write(self.home / ".claude" / "projects" / "p" / "c.jsonl", [claude_user("default dir")])
        rows, stats = self.collect("claude", env={"CLAUDE_CONFIG_DIR": str(base)})
        self.assertEqual([(r[1], r[2]) for r in rows],
                         [(Path("/work/app"), "same message"), (Path("/other"), "same message")])
        self.assertEqual(stats["duplicates"], 1)

    def test_codex_dedup_cwd_and_injection(self):
        day = self.home / ".codex" / "sessions" / "2026" / "12" / "10"
        write(day / "rollout-2026-12-10T10-00-00-abc.jsonl", [
            codex("session_meta", {"id": "abc", "cwd": "/repo/one", "source": "cli"}),
            codex("response_item", {"type": "message", "role": "user", "content": [
                {"type": "input_text", "text": "<environment_context>\n<cwd>/repo</cwd>\n</environment_context>"}]}),
            codex("response_item", {"type": "message", "role": "user", "content": [
                {"type": "input_text", "text": "# AGENTS.md instructions for /repo\n\n<INSTRUCTIONS>x</INSTRUCTIONS>"}]}),
            codex("response_item", {"type": "message", "role": "user", "content": [
                {"type": "input_text", "text": "add tests please"}]}, ts="2026-12-10T10:00:05.000Z"),
            codex("event_msg", {"type": "user_message", "message": "add tests please", "images": []},
                  ts="2026-12-10T10:00:05.100Z"),
            codex("event_msg", {"type": "agent_message", "message": "ok"}),
            codex("turn_context", {"cwd": "/repo/two"}),
            codex("event_msg", {"type": "user_message", "message": "add tests please"},
                  ts="2026-12-10T11:00:00Z"),
            codex("response_item", {"type": "function_call_output", "output": "ls"}),
        ])
        archived = self.home / ".codex" / "archived_sessions"
        write(archived / "rollout-old.jsonl", [
            codex("session_meta", {"cwd": "relative"}),
            codex("response_item", {"type": "message", "role": "user", "content": [
                {"type": "input_text", "text": "legacy typed"}]}, ts="2026-12-02T09:00:00Z"),
        ])
        write(archived / "rollout-sub.jsonl", [
            codex("session_meta", {"cwd": "/x", "source": {"subagent": "review"}}),
            codex("event_msg", {"type": "user_message", "message": "spawned prompt"}),
        ])
        write(archived / "notes.jsonl", [codex("event_msg", {"type": "user_message", "message": "x"})])
        # A dated folder after `until` cannot hold an in-range message.
        write(self.home / ".codex" / "sessions" / "2027" / "02" / "01" / "rollout-z.jsonl",
              [codex("event_msg", {"type": "user_message", "message": "future"}, ts="2026-12-10T00:00:00Z")])
        rows, stats = self.collect("codex")
        self.assertEqual([(r[1], r[2]) for r in rows], [
            (Path("/repo/one"), "add tests please"),
            (Path("/repo/two"), "add tests please"),
            (None, "legacy typed"),
        ])
        self.assertEqual(stats["duplicates"], 1)
        self.assertEqual(stats["skipped_files"], 1)
        self.assertEqual(stats["files"], 3)

    def test_codex_home_and_range_per_message(self):
        base = self.home / "cx"
        write(base / "sessions" / "2026" / "11" / "30" / "rollout-a.jsonl", [
            codex("session_meta", {"cwd": "/r"}),
            codex("event_msg", {"type": "user_message", "message": "before"}, ts="2026-11-30T23:00:00Z"),
            codex("event_msg", {"type": "user_message", "message": "after midnight"}, ts="2026-12-01T00:30:00Z"),
            codex("event_msg", {"type": "user_message", "message": "naive"}, ts="2026-12-01T01:00:00"),
        ])
        rows, stats = self.collect("codex", env={"CODEX_HOME": str(base)})
        self.assertEqual([r[2] for r in rows], ["after midnight"])
        self.assertEqual(stats["out_of_range"], 1)
        self.assertEqual(stats["undated"], 1)

    def test_symlinks_large_lines_and_unreadable(self):
        project = self.home / ".claude" / "projects" / "p"
        real = write(self.home / "elsewhere" / "x.jsonl", [claude_user("outside")])
        project.mkdir(parents=True)
        os.symlink(real, project / "link.jsonl")
        os.symlink(self.home / "elsewhere", self.home / ".claude" / "projects" / "linked")
        huge = json.dumps(claude_user("x" * (chatlogs.MAX_LINE_BYTES + 10)))
        write(project / "big.jsonl", [huge, claude_user("after big line")])
        locked = write(project / "locked.jsonl", [claude_user("locked")])
        locked.chmod(0)
        try:
            rows, stats = self.collect("claude")
        finally:
            locked.chmod(0o600)
        self.assertEqual([r[2] for r in rows], ["after big line"])
        self.assertEqual(stats["oversized"], 1)
        self.assertEqual(stats["skipped_files"], 2)
        if os.geteuid() != 0:
            self.assertEqual(stats["unreadable"], 1)

    def test_missing_roots_are_empty(self):
        rows, stats = self.collect("codex")
        self.assertEqual(rows, [])
        self.assertEqual(stats["files"], 0)

    def test_streams_many_files_without_cap(self):
        project = self.home / ".claude" / "projects" / "p"
        for index in range(2105):
            write(project / f"s{index:05d}.jsonl", [claude_user(f"message {index}")])
        iterator = chatlogs.read("claude", home=self.home, env={}, since=SINCE, until=UNTIL, stats={})
        self.assertEqual(next(iterator)[2], "message 0")
        self.assertEqual(sum(1 for _ in iterator), 2104)


if __name__ == "__main__":
    unittest.main()
