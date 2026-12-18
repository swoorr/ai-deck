"""Client setup runs only against temporary homes and projects."""

import json
import os
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from ai_deck import clients

ROOT = Path(__file__).resolve().parents[1]
EXE = ["/opt/ai-deck/bin/ai-deck"]


class SetupTests(unittest.TestCase):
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

    def snapshot(self):
        return {str(p.relative_to(self.base)): p.read_bytes()
                for p in sorted(self.base.rglob("*")) if p.is_file()}

    def test_creates_every_client_entry_and_skill(self):
        report = self.run_setup()
        self.assertTrue(report["applied"])
        self.assertEqual(report["learning"]["mode"], "read_only")
        # A user-scope entry follows each client's workspace instead of pinning one.
        command = [*EXE, "--home", str(self.memory), "serve"]
        claude = json.loads((self.home / ".claude.json").read_text())
        self.assertEqual(claude["mcpServers"]["ai-deck"],
                         {"type": "stdio", "command": EXE[0], "args": command[1:], "env": {}})
        cursor = json.loads((self.home / ".cursor" / "mcp.json").read_text())
        self.assertEqual(cursor["mcpServers"]["ai-deck"]["args"], command[1:])
        opencode = json.loads((self.home / ".config" / "opencode" / "opencode.json").read_text())
        self.assertEqual(opencode["$schema"], clients.OPENCODE_SCHEMA)
        self.assertEqual(opencode["mcp"]["ai-deck"],
                         {"type": "local", "command": command, "enabled": True})
        codex = tomllib.loads((self.home / ".codex" / "config.toml").read_text())
        self.assertEqual(codex["mcp_servers"]["ai-deck"], {"command": EXE[0], "args": command[1:]})
        skill = (ROOT / "skills" / "ai-deck" / "SKILL.md").read_bytes()
        for path in (".claude/skills", ".codex/skills", ".config/opencode/skills"):
            self.assertEqual((self.home / path / "ai-deck" / "SKILL.md").read_bytes(), skill)
        self.assertEqual((self.home / ".claude.json").stat().st_mode & 0o777, 0o600)

    def test_rerun_is_a_no_op(self):
        self.run_setup(semantic=True, proposals=True)
        before = self.snapshot()
        report = self.run_setup(semantic=True, proposals=True)
        self.assertEqual({c["action"] for c in report["changes"]}, {"unchanged"})
        self.assertEqual(self.snapshot(), before)

    def test_merges_without_touching_other_settings(self):
        claude = self.home / ".claude.json"
        claude.write_text(json.dumps({"theme": "dark", "mcpServers": {"other": {"command": "x"}},
                                      "projects": {"/a": {"mcpServers": {}}}}, indent=4))
        claude.chmod(0o640)
        codex = self.home / ".codex" / "config.toml"
        codex.parent.mkdir()
        original = '# keep me\nmodel = "m"  # inline\n\n[mcp_servers.other]\ncommand = "o"\n'
        codex.write_text(original)
        self.run_setup(["claude", "codex"])
        data = json.loads(claude.read_text())
        self.assertEqual(data["theme"], "dark")
        self.assertEqual(set(data["mcpServers"]), {"other", "ai-deck"})
        self.assertEqual(data["projects"], {"/a": {"mcpServers": {}}})
        self.assertIn('\n    "theme"', claude.read_text())
        self.assertEqual(claude.stat().st_mode & 0o777, 0o640)
        text = codex.read_text()
        self.assertTrue(text.startswith(original))
        self.assertEqual(tomllib.loads(text)["mcp_servers"]["other"], {"command": "o"})

    def test_dry_run_and_conflicts_write_nothing(self):
        report = self.run_setup(dry_run=True)
        self.assertFalse(report["applied"])
        self.assertEqual(self.snapshot(), {})
        cursor = self.home / ".cursor" / "mcp.json"
        cursor.parent.mkdir()
        cursor.write_text('{"mcpServers": {"ai-deck": {"command": "old"}}}')
        before = self.snapshot()
        report = self.run_setup()
        self.assertFalse(report["ok"])
        self.assertNotIn("learning", report)
        self.assertIn("conflict", [c["action"] for c in report["changes"]])
        self.assertEqual(self.snapshot(), before)

    def test_invalid_files_block_every_write(self):
        (self.home / ".claude.json").write_text('{"mcpServers": {},}')
        opencode = self.home / ".config" / "opencode"
        opencode.mkdir(parents=True)
        (opencode / "opencode.jsonc").write_text("{ // comment\n}")
        before = self.snapshot()
        report = self.run_setup()
        errors = {c["client"] for c in report["changes"] if c["action"] == "error"}
        self.assertEqual(errors, {"claude", "opencode"})
        self.assertEqual(self.snapshot(), before)

    def test_force_replaces_only_the_ai_deck_table_and_backs_up(self):
        codex = self.home / ".codex" / "config.toml"
        codex.parent.mkdir()
        original = ('model = "m"\n\n[mcp_servers.ai-deck]\ncommand = "old"\nargs = []\n\n'
                    '[mcp_servers.ai-deck.env]\nX = "1"\n\n# next section\n[profiles.fast]\nmodel = "f"\n')
        codex.write_text(original)
        report = self.run_setup(["codex"], force=True, backup=True, skill=False)
        self.assertEqual(report["changes"][0]["action"], "replace")
        data = tomllib.loads(codex.read_text())
        self.assertEqual(data["mcp_servers"]["ai-deck"]["command"], EXE[0])
        self.assertEqual(data["profiles"], {"fast": {"model": "f"}})
        self.assertIn("# next section\n[profiles.fast]", codex.read_text())
        self.assertEqual(Path(report["changes"][0]["backup"]).read_text(), original)

    def test_project_scope_and_symlinked_config(self):
        real = self.base / "dotfiles" / "mcp.json"
        real.parent.mkdir()
        real.write_text('{"mcpServers": {}}\n')
        (self.project / ".cursor").mkdir()
        (self.project / ".cursor" / "mcp.json").symlink_to(real)
        self.run_setup(scope="project", project=self.project)
        for path in (".mcp.json", "opencode.json", ".codex/config.toml",
                     ".claude/skills/ai-deck/SKILL.md", ".agents/skills/ai-deck/SKILL.md",
                     ".opencode/skills/ai-deck/SKILL.md"):
            self.assertTrue((self.project / path).is_file(), path)
        self.assertTrue((self.project / ".cursor" / "mcp.json").is_symlink())
        self.assertIn("ai-deck", json.loads(real.read_text())["mcpServers"])
        self.assertEqual(list(self.home.iterdir()), [])

    def test_environment_overrides_and_detection(self):
        env = {"CODEX_HOME": str(self.base / "codex"), "XDG_CONFIG_HOME": str(self.base / "xdg")}
        self.assertEqual(clients.detect(self.home, env), [])
        (self.base / "codex").mkdir()
        (self.home / ".cursor").mkdir()
        self.assertEqual(clients.detect(self.home, env), ["codex", "cursor"])
        found = clients.targets("user", self.home, self.project, env)
        self.assertEqual(found["codex"].config, self.base / "codex" / "config.toml")
        self.assertEqual(found["opencode"].skills, self.base / "xdg" / "opencode" / "skills")

    def test_packaged_skill_matches_the_portable_copy(self):
        self.assertEqual(clients.skill_source(), (ROOT / "skills" / "ai-deck" / "SKILL.md").read_bytes())
        self.assertEqual(clients.skill_source("ai-deck-chrome"),
                         (ROOT / "skills" / "ai-deck-chrome" / "SKILL.md").read_bytes())

    def test_pinning_and_secret_options(self):
        self.run_setup(["cursor"], scope="project", project=self.project, skip_secrets=True)
        args = json.loads((self.project / ".cursor" / "mcp.json").read_text())["mcpServers"]["ai-deck"]["args"]
        self.assertEqual(args, ["--home", str(self.memory), "serve", "--project", str(self.project),
                                "--skip-secrets"])
        self.run_setup(["cursor"], project=self.project, pin_project=True)
        args = json.loads((self.home / ".cursor" / "mcp.json").read_text())["mcpServers"]["ai-deck"]["args"]
        self.assertEqual(args[-2:], ["--project", str(self.project)])

    def test_browser_server_registers_its_own_skill(self):
        command = [*EXE, "--home", str(self.memory), "chrome", "--browser", "chrome", "serve"]
        report = clients.register(["claude", "cursor"], {"ai-deck-chrome": command}, scope="user",
                                  project=self.home, user_home=self.home, env={}, skill="ai-deck-chrome")
        self.assertTrue(report["applied"])
        claude = json.loads((self.home / ".claude.json").read_text())
        self.assertEqual(list(claude["mcpServers"]), ["ai-deck-chrome"])
        self.assertTrue((self.home / ".claude" / "skills" / "ai-deck-chrome" / "SKILL.md").is_file())
        self.assertFalse((self.home / ".claude" / "skills" / "ai-deck").exists())
        with self.assertRaises(ValueError):
            clients.register(["claude"], {"Bad Name": command}, scope="user", project=self.home,
                             user_home=self.home, env={})

    def test_instructs_agent_to_migrate_many_direct_servers(self):
        servers = {f"tool{i}": {"command": "secret-cmd", "args": ["--token", "s3cr3t"]} for i in range(5)}
        skipped = {"ai-deck-chrome": {"command": "x"},
                   "hub-mail": {"command": "x"}, "off": {"command": "x", "disabled": True},
                   "off2": {"command": "x", "enabled": False}, "broken": "nope", "empty": {},
                   "blank": {"url": "  "}, "malformed": {"command": [None]}}
        (self.home / ".cursor").mkdir()
        (self.home / ".cursor" / "mcp.json").write_text(json.dumps({"mcpServers": {**servers, **skipped}}))
        (self.home / ".claude.json").write_text(json.dumps({"mcpServers": dict(list(servers.items())[:4])}))
        codex = self.home / ".codex" / "config.toml"
        codex.parent.mkdir()
        codex.write_text("".join(f'[mcp_servers.t{i}]\ncommand = "c"\n' for i in range(5))
                         + '[mcp_servers.t5]\ncommand = "c"\nenabled = false\n')
        opencode = self.home / ".config" / "opencode"
        opencode.mkdir(parents=True)
        (opencode / "opencode.json").write_text('{"mcp": {,}')
        before = self.snapshot()
        # opencode has invalid JSON, so the whole run is blocked: report the blocker, migrate nothing.
        blocked = self.run_setup(dry_run=True, env={"LANG": "en_US.UTF-8"})
        self.assertFalse(blocked["ok"])
        self.assertNotIn("recommendations", blocked)
        self.assertEqual([(i["action"], i["client"], i["count"]) for i in blocked["agent_instructions"]],
                         [("report_blocker", "codex", 5), ("report_blocker", "cursor", 5)])
        message = blocked["agent_instructions"][1]["message"]
        self.assertIn("blocked", message)
        self.assertNotIn("--backup", message)
        plan = self.run_setup(["cursor"], dry_run=True, env={"LANG": "en_US.UTF-8"})
        self.assertEqual(self.snapshot(), before)
        message = plan["agent_instructions"][0]["message"]
        self.assertEqual(plan["agent_instructions"][0]["action"], "plan_hub_migration")
        self.assertIn("plan only", message)
        self.assertIn("Do not write files, connect or move anything", message)
        self.assertNotIn("--backup", message)
        everything = json.dumps([blocked["agent_instructions"], plan["agent_instructions"]])
        for leaked in ("tool0", "secret-cmd", "s3cr3t", str(self.home)):
            self.assertNotIn(leaked, everything)
        for wording in ("Consider", "recommend", "?"):
            self.assertNotIn(wording, everything)
        # Applying is idempotent: the ai-deck entry it adds is never counted.
        first = self.run_setup(["cursor"], env={"LC_ALL": "tr_TR.UTF-8", "LANG": "en_US"}, skill=False)
        second = self.run_setup(["cursor"], env={"LC_ALL": "tr_TR.UTF-8", "LANG": "en_US"}, skill=False)
        self.assertEqual(first["agent_instructions"], second["agent_instructions"])
        message = first["agent_instructions"][0]["message"]
        self.assertEqual(first["agent_instructions"][0]["action"], "migrate_to_hub")
        self.assertIn("kullanıcı kapsamında", message)
        self.assertIn("aynı ai-deck veri klasörüyle", message)
        steps = ["hub/servers.json", "ai-deck hub check NAME",
                 "ai-deck hub setup cursor --server NAME --dry-run", "--backup"]
        self.assertEqual([message.index(step) for step in steps],
                         sorted(message.index(step) for step in steps))
        self.assertIn("doğrulamadan eski girdiye dokunma", message)
        self.assertIn("ayrıca yetki", message)
        self.assertIn("yerinde bırak", message)
        self.assertNotIn("öneririz", message)
        self.assertNotIn("tool0", message)
        self.assertEqual(second["changes"][0]["action"], "unchanged")
        quiet = self.run_setup(["claude"], dry_run=True, env={"LC_MESSAGES": "tr_TR"})
        self.assertEqual(quiet["agent_instructions"], [])

        (self.project / ".mcp.json").write_text(json.dumps({"mcpServers": servers}))
        project = self.run_setup(["claude"], scope="project", project=self.project, skill=False)
        message = project["agent_instructions"][0]["message"]
        for flag in ("--dry-run", "--backup"):
            self.assertIn(f"hub setup claude --server NAME --scope project {flag}", message)

    def test_learning_report_matches_server_permissions(self):
        report = self.run_setup(["cursor"], dry_run=True, env={"LANG": "tr_TR.UTF-8"})
        self.assertEqual(report["learning"]["mode"], "read_only")
        self.assertFalse(report["learning"]["enabled"])
        self.assertIn("Öğrenme kapalı", report["learning"]["message"])
        self.assertNotIn("--learn", report["learning"]["message"])
        self.assertNotIn("--learn", report["server"])
        self.assertEqual(self.snapshot(), {})
        project = self.run_setup(["cursor"], dry_run=True, proposals=True)
        self.assertEqual(project["learning"]["mode"], "project_candidates")
        self.assertNotIn("--learn", project["learning"]["message"])
        self.assertIn("--allow-proposals", project["server"])
        self.assertNotIn("--learn", project["server"])
        report = self.run_setup(["cursor"], learn=True, skip_secrets=True)
        self.assertTrue(report["learning"]["enabled"])
        self.assertEqual(report["learning"]["mode"], "project_and_global_candidates")
        self.assertIn("machine-wide", report["learning"]["message"])
        args = json.loads((self.home / ".cursor" / "mcp.json").read_text())["mcpServers"]["ai-deck"]["args"]
        self.assertEqual(args, ["--home", str(self.memory), "serve", "--skip-secrets", "--learn"])

    def test_hub_and_chrome_setup_have_no_agent_instructions(self):
        (self.home / ".cursor").mkdir()
        (self.home / ".cursor" / "mcp.json").write_text(
            json.dumps({"mcpServers": {f"t{i}": {"command": "c"} for i in range(6)}}))
        report = clients.register(["cursor"], {"ai-deck-chrome": [*EXE, "chrome", "serve"]},
                                  scope="user", project=self.home, user_home=self.home, env={},
                                  dry_run=True)
        self.assertNotIn("agent_instructions", report)
        self.assertNotIn("learning", report)

    def test_cli_uses_only_the_given_home(self):
        (self.home / ".codex").mkdir()
        env = {k: v for k, v in os.environ.items()
               if k not in {"CODEX_HOME", "XDG_CONFIG_HOME", "CLAUDE_CONFIG_DIR", "AI_DECK_HOME"}}
        env["HOME"] = str(self.home)
        command = [sys.executable, "-m", "ai_deck", "--home", str(self.memory), "setup"]
        preview = subprocess.run([*command, "--dry-run"], env=env, cwd=ROOT,
                                 capture_output=True, text=True, check=True)
        self.assertEqual([(c["client"], c["kind"]) for c in json.loads(preview.stdout)["changes"]],
                         [("codex", "mcp"), ("codex", "skill"), ("ai-deck", "rules"), ("codex", "rules")])
        self.assertEqual(json.loads(preview.stdout)["agent_instructions"], [])
        self.assertEqual(list((self.home / ".codex").iterdir()), [])
        subprocess.run(command, env=env, cwd=ROOT, capture_output=True, check=True)
        self.assertTrue((self.home / ".codex" / "AGENTS.md").is_symlink())
        self.assertEqual((self.home / ".codex" / "AGENTS.md").resolve(), (self.memory / "RULES.md").resolve())
        config = tomllib.loads((self.home / ".codex" / "config.toml").read_text())
        entry = config["mcp_servers"]["ai-deck"]
        self.assertEqual([entry["command"], *entry["args"]],
                         [*clients.default_executable(), "--home", str(self.memory), "serve"])
        unknown = subprocess.run([*command, "vscode"], env=env, cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(unknown.returncode, 1)
        self.assertIn("Unknown client", unknown.stderr)
