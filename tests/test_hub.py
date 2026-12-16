"""The MCP connection pool, against synthetic configurations and local upstreams only."""

import asyncio
import importlib.util
import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from ai_deck import clients, hub
from ai_deck.store import Store

ROOT = Path(__file__).resolve().parents[1]


class HubConfigTests(unittest.TestCase):
    def test_example_configuration_is_valid_and_secret_free(self):
        servers = hub.load(ROOT / "examples" / "hub-servers.json")
        self.assertEqual(set(servers), {"filesystem", "issues", "internal-api"})
        self.assertEqual(servers["issues"].kind, "remote")
        public = json.dumps([item.public() for item in servers.values()])
        self.assertIn("Authorization", public)
        self.assertNotIn("Bearer", public)

    def test_rejects_ambiguous_or_unsafe_entries(self):
        bad = [
            {"servers": {"Bad Name": {"command": "x"}}},
            {"servers": {"both": {"command": "x", "url": "https://example.test/mcp"}}},
            {"servers": {"neither": {"args": []}}},
            {"servers": {"plain": {"url": "http://example.test/mcp"}}},
            {"servers": {"inline": {"url": "https://user:pw@example.test/mcp"}}},
            {"servers": {"extra": {"command": "x", "headers": {}}}},
            {"servers": {"slow": {"command": "x", "timeout": 0}}},
            {"servers": {"envs": {"command": "x", "env": {"A": 1}}}},
            {"servers": {}, "unexpected": True},
            [],
        ]
        for data in bad:
            with self.subTest(data=data), self.assertRaises(hub.HubError):
                hub.parse(data)
        self.assertEqual(hub.parse({"servers": {"local": {"url": "http://127.0.0.1:9/mcp"}}})["local"].kind,
                         "remote")

    def test_variables_expand_at_connect_time_only(self):
        upstream = hub.parse({"servers": {"tool": {
            "command": "${TOOL_BIN}", "args": ["--token", "${TOOL_TOKEN}"], "env": {"KEY": "${TOOL_TOKEN}"},
        }}})["tool"]
        env = {"TOOL_BIN": "/bin/tool", "TOOL_TOKEN": "placeholder-value"}
        params = hub.transport(upstream, Path("/unused"), env)
        self.assertEqual((params.command, params.args), ("/bin/tool", ["--token", "placeholder-value"]))
        self.assertEqual(params.env["KEY"], "placeholder-value")
        self.assertNotIn("placeholder-value", json.dumps(upstream.public()))
        with self.assertRaises(hub.HubError):
            hub.transport(upstream, Path("/unused"), {})

    def test_token_storage_is_private_and_shared(self):
        from mcp.shared.auth import OAuthToken
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            path = hub.token_path(home, "issues")
            first, second = hub.FileTokenStorage(path), hub.FileTokenStorage(path)
            self.assertIsNone(asyncio.run(first.get_tokens()))
            asyncio.run(first.set_tokens(OAuthToken(access_token="placeholder", token_type="Bearer")))
            # Another process sees a refresh without restarting.
            self.assertEqual(asyncio.run(second.get_tokens()).access_token, "placeholder")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
            upstream = hub.parse({"servers": {"issues": {"url": "https://example.test/mcp",
                                                         "oauth": True}}})["issues"]
            self.assertEqual(hub.logout(upstream, home), {"name": "issues", "removed": True})
            with self.assertRaises(hub.HubError):
                hub.token_path(home, "../escape")

    def test_permission_warning(self):
        with TemporaryDirectory() as tmp:
            config = Path(tmp) / "servers.json"
            config.write_text('{"servers": {}}')
            config.chmod(0o644)
            self.assertTrue(hub.permission_warnings(config))
            config.chmod(0o600)
            self.assertEqual(hub.permission_warnings(config), [])

    def test_setup_registers_one_entry_per_server_in_the_same_file(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            home = base / "home"
            (home / ".codex").mkdir(parents=True)
            (home / ".codex" / "config.toml").write_text('model = "m"\n')
            entries = hub.entries(["files", "issues"], ["/opt/ai-deck"], base / "memory", None)
            self.assertEqual(entries["hub-files"],
                             ["/opt/ai-deck", "--home", str(base / "memory"), "hub", "serve", "files"])
            report = clients.register(["codex", "claude"], entries, scope="user", project=home,
                                      user_home=home, env={}, skill=False)
            self.assertTrue(report["applied"])
            import tomllib
            codex = tomllib.loads((home / ".codex" / "config.toml").read_text())
            self.assertEqual(set(codex["mcp_servers"]), {"hub-files", "hub-issues"})
            self.assertEqual(codex["model"], "m")
            claude = json.loads((home / ".claude.json").read_text())
            self.assertEqual(set(claude["mcpServers"]), {"hub-files", "hub-issues"})
            again = clients.register(["codex", "claude"], entries, scope="user", project=home,
                                     user_home=home, env={}, skill=False)
            self.assertEqual({c["action"] for c in again["changes"]}, {"unchanged"})


@unittest.skipUnless(importlib.util.find_spec("mcp"), "optional MCP adapter not installed")
class HubProxyTests(unittest.IsolatedAsyncioTestCase):
    async def test_proxy_forwards_to_a_stdio_upstream(self):
        from mcp import Client, StdioServerParameters

        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            store = Store(base / "memory")
            store.propose({"id": "preview", "title": "Restart the preview", "summary": "Run make preview",
                           "refresh_when": "The script changes"}, None)
            store.review("preview", 1, evidence="Fixture")
            config = base / "servers.json"
            config.write_text(json.dumps({"servers": {
                "memory": {"command": sys.executable,
                           "args": ["-m", "ai_deck", "--home", "${UPSTREAM_HOME}", "serve",
                                    "--project", str(base)]},
                "missing": {"command": str(base / "no-such-binary"), "timeout": 5},
            }}))
            env = {**os.environ, "UPSTREAM_HOME": str(base / "memory")}

            def proxy(name):
                return StdioServerParameters(command=sys.executable, env=env, cwd=str(ROOT), args=[
                    "-m", "ai_deck", "--home", str(base / "hub-home"), "hub", "--config", str(config),
                    "serve", name])

            async with Client(proxy("memory"), read_timeout_seconds=20) as client:
                tools = await client.list_tools()
                self.assertEqual({t.name for t in tools.tools}, {"search_memory", "read_memory"})
                result = await client.call_tool("search_memory", {"query": "preview"})
                self.assertIn("Restart the preview", result.content[0].text)
            async with Client(proxy("missing"), read_timeout_seconds=20) as client:
                self.assertEqual((await client.list_tools()).tools, [])
                failed = await client.call_tool("anything", {})
                self.assertTrue(failed.is_error)
                self.assertIn("missing is unavailable", failed.content[0].text)

    async def test_check_reports_without_raising(self):
        with TemporaryDirectory() as tmp:
            upstream = hub.parse({"servers": {"gone": {"command": str(Path(tmp) / "nothing"),
                                                       "timeout": 5}}})["gone"]
            result = await hub.probe(upstream, Path(tmp))
            self.assertFalse(result["ready"])
            self.assertEqual(result["name"], "gone")
