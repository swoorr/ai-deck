"""Automatic single-file RULES.md unification tests (isolated temporary homes only)."""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from ai_deck import clients, rules

ROOT = Path(__file__).resolve().parents[1]
EXE = ["/opt/ai-deck/bin/ai-deck"]


class RulesTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.home = self.base / "home"
        self.project = self.base / "orchard"
        self.memory = self.base / "memory"
        self.home.mkdir()
        self.project.mkdir()

    def run_setup(self, names=clients.CLIENTS, **options):
        settings = dict(scope="user", memory=self.memory, project=self.home, user_home=self.home,
                        env={}, executable=EXE)
        settings.update(options)
        return clients.setup(list(names), **settings)

    def test_fresh_setup_unifies_supported_clients_automatically(self):
        report = self.run_setup()
        self.assertTrue(report["ok"] and report["applied"])
        master = self.memory / "RULES.md"
        self.assertTrue(master.is_file())
        self.assertEqual(master.stat().st_mode & 0o777, 0o600)
        self.assertEqual(report["rules"]["master"], str(master))
        self.assertEqual(report["rules"]["clients"], ["claude", "codex", "opencode"])
        self.assertFalse(report["rules"]["needs_dedupe"])
        self.assertEqual(report["agent_instructions"], [])

        for rel in (".claude/CLAUDE.md", ".codex/AGENTS.md", ".config/opencode/AGENTS.md"):
            link = self.home / rel
            self.assertTrue(link.is_symlink(), rel)
            self.assertEqual(link.resolve(), master)

        # Rerunning is a pure no-op.
        again = self.run_setup()
        self.assertEqual({c["action"] for c in again["changes"]}, {"unchanged"})

    def test_single_existing_file_preserved_verbatim_with_backup(self):
        claude = self.home / ".claude" / "CLAUDE.md"
        claude.parent.mkdir()
        claude.write_text("# My Rules\n- Always write clean code.\n", encoding="utf-8")

        report = self.run_setup(["claude", "codex"], backup=True)
        master = self.memory / "RULES.md"
        self.assertEqual(master.read_text(encoding="utf-8"), "# My Rules\n- Always write clean code.\n")
        self.assertTrue(claude.is_symlink() and claude.resolve() == master)
        self.assertTrue((self.home / ".codex" / "AGENTS.md").is_symlink())
        self.assertFalse(report["rules"]["needs_dedupe"])
        self.assertEqual(report["agent_instructions"], [])

        claude_change = [c for c in report["changes"] if c["client"] == "claude" and c["kind"] == "rules"][0]
        self.assertEqual(Path(claude_change["backup"]).read_text(encoding="utf-8"),
                         "# My Rules\n- Always write clean code.\n")

    def test_multiple_different_files_and_foreign_symlink_merge_and_emit_dedupe(self):
        claude = self.home / ".claude" / "CLAUDE.md"
        claude.parent.mkdir()
        claude.write_text("- Speak Turkish.\n", encoding="utf-8")

        codex = self.home / ".codex" / "AGENTS.md"
        codex.parent.mkdir()
        codex.write_text("- Keep tests short.\n", encoding="utf-8")

        foreign = self.base / "vault" / "old-prompt.md"
        foreign.parent.mkdir()
        foreign.write_text("- Never commit unasked.\n", encoding="utf-8")
        opencode = self.home / ".config" / "opencode" / "AGENTS.md"
        opencode.parent.mkdir(parents=True)
        opencode.symlink_to(foreign)

        # Dry run writes nothing and emits no deduplicate_rules action.
        preview = self.run_setup(["claude", "codex", "opencode"], dry_run=True, env={"LANG": "tr_TR.UTF-8"})
        self.assertTrue(preview["ok"] and not preview["applied"])
        self.assertFalse((self.memory / "RULES.md").exists())
        self.assertEqual(preview["agent_instructions"], [])
        self.assertTrue(preview["rules"]["needs_dedupe"])

        applied = self.run_setup(["claude", "codex", "opencode"], backup=True, env={"LANG": "tr_TR.UTF-8"})
        self.assertTrue(applied["ok"] and applied["applied"])
        master = self.memory / "RULES.md"
        body = master.read_text(encoding="utf-8")
        for expected in ("Speak Turkish.", "Keep tests short.", "Never commit unasked.",
                         "From claude (CLAUDE.md)", "From codex (AGENTS.md)", "From opencode (AGENTS.md)"):
            self.assertIn(expected, body)

        # Original foreign symlink target is completely untouched.
        self.assertEqual(foreign.read_text(encoding="utf-8"), "- Never commit unasked.\n")
        self.assertTrue(opencode.is_symlink() and opencode.resolve() == master)
        opencode_change = [c for c in applied["changes"] if c["client"] == "opencode" and c["kind"] == "rules"][0]
        self.assertEqual(Path(opencode_change["backup"]).read_text(encoding="utf-8").strip(), str(foreign))

        # Agent gets a direct deduplicate_rules instruction in Turkish.
        dedupe = [i for i in applied["agent_instructions"] if i["action"] == "deduplicate_rules"]
        self.assertEqual(len(dedupe), 1)
        self.assertEqual(dedupe[0]["merged_from"], ["claude", "codex", "opencode"])
        self.assertIn("tek dosyada birleştirildi", dedupe[0]["message"])

        # Second run emits no deduplicate_rules.
        again = self.run_setup(["claude", "codex", "opencode"], env={"LANG": "tr_TR.UTF-8"})
        self.assertEqual(again["agent_instructions"], [])

    def test_identical_existing_files_are_not_duplicated(self):
        for rel in (".claude/CLAUDE.md", ".codex/AGENTS.md"):
            p = self.home / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("# Same Rule\n", encoding="utf-8")
        report = self.run_setup(["claude", "codex"])
        self.assertEqual((self.memory / "RULES.md").read_text(encoding="utf-8"), "# Same Rule\n")
        self.assertFalse(report["rules"]["needs_dedupe"])
        self.assertEqual(report["agent_instructions"], [])

    def test_no_rules_opt_out_and_project_scope_leave_global_rules_alone(self):
        claude = self.home / ".claude" / "CLAUDE.md"
        claude.parent.mkdir()
        claude.write_text("keep separate\n", encoding="utf-8")

        report = self.run_setup(["claude"], rules=False)
        self.assertNotIn("rules", report)
        self.assertFalse((self.memory / "RULES.md").exists())
        self.assertFalse(claude.is_symlink())
        self.assertEqual(claude.read_text(encoding="utf-8"), "keep separate\n")

        proj = self.run_setup(["claude"], scope="project", project=self.project)
        self.assertNotIn("rules", proj)
        self.assertFalse((self.memory / "RULES.md").exists())

    def test_invalid_rules_path_blocks_entire_setup_atomically(self):
        bad = self.home / ".codex" / "AGENTS.md"
        bad.mkdir(parents=True)  # directory instead of file
        report = self.run_setup(["claude", "codex"])
        self.assertFalse(report["ok"])
        self.assertFalse(report["applied"])
        self.assertFalse((self.home / ".claude.json").exists())
        self.assertFalse((self.memory / "RULES.md").exists())

    def test_rules_status_and_sync_cli(self):
        (self.home / ".claude").mkdir()
        (self.home / ".codex").mkdir()
        (self.home / ".claude" / "CLAUDE.md").write_text("- Rule A\n", encoding="utf-8")

        env = {k: v for k, v in os.environ.items()
               if k not in {"CODEX_HOME", "XDG_CONFIG_HOME", "CLAUDE_CONFIG_DIR", "AI_DECK_HOME"}}
        env["HOME"] = str(self.home)
        base_cmd = [sys.executable, "-m", "ai_deck", "--home", str(self.memory), "rules"]

        # Before sync: status returns exit 1 (ok=False) and reports separate_file / missing.
        before = subprocess.run([*base_cmd, "status"], env=env, cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(before.returncode, 1)
        data = json.loads(before.stdout)
        self.assertFalse(data["ok"])
        self.assertEqual(data["clients"]["claude"]["state"], "separate_file")
        self.assertEqual(data["clients"]["codex"]["state"], "missing")

        # Sync with --backup links both clients.
        synced = subprocess.run([*base_cmd, "sync", "--backup"], env=env, cwd=ROOT,
                                capture_output=True, text=True, check=True)
        self.assertTrue(json.loads(synced.stdout)["applied"])

        # After sync: status returns exit 0 (ok=True) and both linked.
        after = subprocess.run([*base_cmd, "status"], env=env, cwd=ROOT,
                               capture_output=True, text=True, check=True)
        after_data = json.loads(after.stdout)
        self.assertTrue(after_data["ok"])
        self.assertEqual(after_data["clients"]["claude"]["state"], "linked")
        self.assertEqual(after_data["clients"]["codex"]["state"], "linked")

        # Later, adding opencode with its own file appends it into RULES.md and links opencode.
        opencode = self.home / ".config" / "opencode" / "AGENTS.md"
        opencode.parent.mkdir(parents=True)
        opencode.write_text("- Rule B\n", encoding="utf-8")
        resync = subprocess.run([*base_cmd, "sync", "--backup"], env=env, cwd=ROOT,
                                capture_output=True, text=True, check=True)
        resync_data = json.loads(resync.stdout)
        self.assertEqual(resync_data["rules"]["merged_from"], ["opencode"])
        self.assertTrue(resync_data["rules"]["needs_dedupe"])
        self.assertEqual([i["action"] for i in resync_data["agent_instructions"]], ["deduplicate_rules"])
        self.assertIn("Rule A", (self.memory / "RULES.md").read_text(encoding="utf-8"))
        self.assertIn("Rule B", (self.memory / "RULES.md").read_text(encoding="utf-8"))
        self.assertTrue(opencode.is_symlink() and opencode.resolve() == (self.memory / "RULES.md").resolve())
