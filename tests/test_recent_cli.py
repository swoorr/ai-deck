"""CLI wiring and synthetic setup for the 90-day chat harvest. No real chats are read."""

import io
import json
import os
import sys
import types
import unittest
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import ai_deck
from ai_deck import cli, clients, harvest_model, records
from ai_deck.store import Store

MARKERS = [key for keys in cli.HOST_MARKERS.values() for key in keys]


class RecentCliTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.home = base / "home"
        self.home.mkdir()
        self.store = Store(base / "deck")
        self.calls = []

        def fake_run(store, client, *, home, env, project=None, dry_run=False,
                     engine="local", decisions=None, now=None):
            self.calls.append(dict(client=client, home=home, project=project, dry_run=dry_run,
                                   engine=engine, decisions=decisions))
            return {"ok": True, "done": True, "saved": 0, "client": client}

        fake = types.ModuleType("ai_deck.recent")
        fake.run = fake_run
        self.recent = fake
        for patcher in (mock.patch.dict(sys.modules, {"ai_deck.recent": fake}),
                        mock.patch.object(ai_deck, "recent", fake, create=True),
                        mock.patch.object(Path, "home", return_value=self.home)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.env(clean=True)

    def env(self, clean=False, **values):
        current = {k: v for k, v in os.environ.items() if k not in MARKERS} if clean else dict(os.environ)
        current.update(values)
        patcher = mock.patch.dict(os.environ, current, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_cli(self, *argv, stdin=b""):
        args = cli.parser().parse_args(list(argv))
        with mock.patch.object(sys, "stdin", types.SimpleNamespace(buffer=io.BytesIO(stdin))):
            return cli.run(args, self.store)

    # harvest --client

    def test_explicit_client_runs_locally_without_project(self):
        result = self.run_cli("harvest", "--client", "codex", "--dry-run")
        self.assertTrue(result["ok"])
        self.assertEqual(self.calls, [dict(client="codex", home=self.home, project=None,
                                           dry_run=True, engine="local", decisions=None)])

    def test_project_only_when_given(self):
        self.run_cli("harvest", "--client", "claude", "--project", str(self.home))
        self.assertEqual(self.calls[0]["project"], self.home)

    def test_auto_uses_single_host_marker(self):
        self.env(CODEX_THREAD_ID="t1")
        self.run_cli("harvest", "--client", "auto")
        self.assertEqual(self.calls[0]["client"], "codex")

    def test_auto_ambiguous_scans_nothing(self):
        self.env(CLAUDECODE="1", CURSOR_TRACE_ID="x")
        with self.assertRaisesRegex(ValueError, "Several agent hosts"):
            self.run_cli("harvest", "--client", "auto")
        for name in ("claude", "codex"):
            (self.home / f".{name}").mkdir()
        self.env(clean=True)
        with self.assertRaisesRegex(ValueError, "Cannot tell"):
            self.run_cli("harvest", "--client", "auto")
        self.assertEqual(self.calls, [])

    def test_auto_single_installed_client(self):
        (self.home / ".cursor").mkdir()
        self.run_cli("harvest", "--client", "auto")
        self.assertEqual(self.calls[0]["client"], "cursor")

    def test_client_rejects_legacy_options(self):
        for extra in (["notes.md"], ["--global"], ["--include-assistant"], ["--limit", "3"]):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.run_cli("harvest", "--client", "claude", *extra)
        self.assertEqual(self.calls, [])

    def test_agent_engine_decisions_from_stdin(self):
        with self.assertLogs(level="WARNING") as logs:
            self.run_cli("harvest", "--client", "claude", "--engine", "agent", "--decisions", "-",
                         stdin=json.dumps({"keep": [1]}).encode())
        self.assertIn("12 filtered messages", logs.output[0])
        self.assertEqual(self.calls[0]["engine"], "agent")
        self.assertEqual(self.calls[0]["decisions"], {"keep": [1]})

    def test_decisions_rules(self):
        cases = [
            (["--decisions", "-"], b"{}", "needs --engine agent"),
            (["--engine", "agent", "--decisions", "file.json"], b"{}", "stdin"),
            (["--engine", "agent", "--decisions", "-", "--dry-run"], b"{}", "dry-run"),
            (["--engine", "agent", "--decisions", "-"], b"[1]", "JSON object"),
            (["--engine", "agent", "--decisions", "-"], b" " * (cli.DECISIONS_MAX_BYTES + 1), "64 KiB"),
        ]
        for extra, stdin, message in cases:
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, message):
                self.run_cli("harvest", "--client", "claude", *extra, stdin=stdin)
        with self.assertRaisesRegex(ValueError, "need --client"):
            self.run_cli("harvest", "notes.md", "--engine", "agent")
        self.assertEqual(self.calls, [])

    def test_legacy_paths_unchanged(self):
        with mock.patch.object(cli.harvest, "run", return_value={"ok": True}) as legacy:
            self.run_cli("harvest", "notes.md", "--dry-run")
        args, kwargs = legacy.call_args
        self.assertEqual(args[1], [Path("notes.md")])
        self.assertEqual(args[2], Path.cwd())
        self.assertEqual(kwargs, dict(dry_run=True, limit=20, include_assistant=False))
        with self.assertRaisesRegex(ValueError, "--client"):
            self.run_cli("harvest")

    # setup --learn --harvest-client

    def setup_cli(self, *argv, ok=True, applied=True):
        report = {"ok": ok, "applied": applied, "changes": []}
        with mock.patch.object(clients, "setup", return_value=dict(report)) as setup:
            result = self.run_cli("setup", *argv)
        return result, setup

    def test_setup_learn_alone_never_scans(self):
        result, setup = self.setup_cli("claude", "--learn")
        setup.assert_called_once()
        self.assertNotIn("harvest", result)
        self.assertEqual(self.calls, [])

    def test_setup_harvests_one_client_after_success(self):
        result, _ = self.setup_cli("claude", "codex", "--learn", "--harvest-client", "codex")
        self.assertTrue(result["applied"])
        self.assertEqual(result["harvest"]["client"], "codex")
        self.assertEqual(self.calls, [dict(client="codex", home=self.home, project=None,
                                           dry_run=False, engine="local", decisions=None)])

    def test_setup_dry_run_and_scope_project(self):
        self.setup_cli("claude", "--learn", "--harvest-client", "auto", "--dry-run",
                       "--scope", "project")
        self.assertEqual(self.calls[0]["client"], "claude")
        self.assertTrue(self.calls[0]["dry_run"])
        self.assertEqual(self.calls[0]["project"], Path.cwd())

    def test_setup_failure_scans_nothing(self):
        result, _ = self.setup_cli("claude", "--learn", "--harvest-client", "claude", ok=False)
        self.assertNotIn("harvest", result)
        self.assertEqual(self.calls, [])

    def test_setup_rejects_before_writing(self):
        for argv, message in ((["claude", "--harvest-client", "claude"], "needs --learn"),
                              (["claude", "--learn", "--harvest-client", "codex"], "not among"),
                              (["claude", "codex", "--learn", "--harvest-client", "auto"], "Cannot tell")):
            with self.subTest(argv=argv), mock.patch.object(clients, "setup") as setup:
                with self.assertRaisesRegex(ValueError, message):
                    self.run_cli("setup", *argv)
                setup.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_harvest_error_keeps_setup_result(self):
        def broken(*_args, **_kwargs):
            raise ValueError("chat store unreadable")
        self.recent.run = broken
        result, _ = self.setup_cli("claude", "--learn", "--harvest-client", "claude")
        self.assertTrue(result["ok"])
        self.assertTrue(result["applied"])
        self.assertEqual(result["harvest"], {"ok": False, "client": "claude",
                                             "error": "harvest_failed"})


class RecentSetupIntegrationTests(unittest.TestCase):
    def test_setup_scoped_agent_task_and_installed_local_model(self):
        with TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            project = home / "demo"
            project.mkdir()
            sessions = home / ".codex" / "sessions"
            sessions.mkdir(parents=True)
            text = "Bu projede her zaman pnpm kullan."
            rows = [{"type": "session_meta", "payload": {"cwd": str(project)}},
                    {"type": "event_msg", "timestamp": (records.now() - timedelta(days=1)).isoformat(),
                     "payload": {"type": "user_message", "message": text}}]
            (sessions / "rollout-test.jsonl").write_text("\n".join(map(json.dumps, rows)))
            store = Store(home / "memory", skip_secrets=True)
            args = ["setup", "codex", "--learn", "--harvest-client", "auto", "--project", str(project)]
            answer = {"items": [{"index": 0, "title": "Paket yöneticisi", "summary": "pnpm kullan.",
                                 "refresh_when": "Paket yöneticisi değişince.", "scope": "project"}]}
            with mock.patch.dict(os.environ, {"HOME": str(home), "CODEX_HOME": str(sessions.parent),
                                              "CODEX_THREAD_ID": "demo"}, clear=True), \
                    mock.patch.object(Path, "home", return_value=home), \
                    mock.patch.object(harvest_model.semantic, "_local",
                                      return_value={"models": [{"name": "qwen3:8b"}]}), \
                    mock.patch.object(harvest_model, "_chat", return_value={
                        "done": True, "message": {"content": json.dumps(answer)}}) as chat:
                preview = cli.run(cli.parser().parse_args([*args, "--dry-run"]), store)
                self.assertEqual(preview["harvest"]["counts"]["eligible"], 1)
                agent = cli.run(cli.parser().parse_args([*args, "--harvest-engine", "agent"]), store)
                task, = agent["agent_instructions"]
                self.assertEqual(task["action"], "harvest_chats")
                self.assertEqual(task["argv"][-4:], ["--engine", "agent", "--project", str(project)])
                self.assertNotIn(text, json.dumps(agent, ensure_ascii=False))
                chat.assert_not_called()
                local = cli.run(cli.parser().parse_args(args), store)
                self.assertTrue(local["applied"] and local["harvest"]["done"])
                key, = local["harvest"]["saved"]
                self.assertEqual(store.get(key)["scope"], str(project))
                self.assertEqual(store.get(key)["status"], "candidate")
                self.assertIs(chat.call_args.args[0]["think"], False)


if __name__ == "__main__":
    unittest.main()
