"""Smoke test the installed adapter through a real stdio client when available."""

import importlib.util
import sys
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from ai_deck.store import Store


@unittest.skipUnless(importlib.util.find_spec("mcp"), "optional MCP adapter not installed")
class MCPTests(unittest.IsolatedAsyncioTestCase):
    async def test_restricted_workspace(self):
        from mcp import Client, StdioServerParameters

        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = Store(base / "memory")
            params = StdioServerParameters(command=sys.executable, args=[
                "-m", "ai_deck", "--home", str(base / "memory"), "serve",
                "--project", str(base), "--allow-proposals",
            ])
            async with Client(params, read_timeout_seconds=10) as client:
                tools = await client.list_tools()
                self.assertEqual({tool.name for tool in tools.tools},
                                 {"search_memory", "read_memory", "propose_memory"})
                result = await client.call_tool("propose_memory", {
                    "record_id": "example", "title": "Local preview",
                    "summary": "Example port", "refresh_when": "Script changes",
                })
                self.assertIn("candidate", result.content[0].text)
                self.assertEqual(store.get("example")["status"], "candidate")
                hidden = await client.call_tool("search_memory", {"query": "preview"})
                self.assertNotIn("Local preview", str(hidden.content))
                store.review("example", 1, evidence="Read fixture")
                read = await client.call_tool("read_memory", {"record_id": "example"})
                self.assertIn("Read fixture", read.content[0].text)


@unittest.skipUnless(importlib.util.find_spec("mcp"), "optional MCP adapter not installed")
class WorkspaceTests(unittest.IsolatedAsyncioTestCase):
    """One user-level registration must serve whichever project the client has open."""

    async def asyncSetUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.orchard, self.other = self.base / "orchard", self.base / "other"
        for path in (self.orchard / "src", self.other):
            path.mkdir(parents=True)
        self.store = Store(self.base / "memory")
        self.store.propose({"id": "orchard-preview", "title": "Restart the orchard preview",
                            "summary": "Run make preview", "refresh_when": "The script changes"},
                           self.orchard)
        self.store.review("orchard-preview", 1, evidence="Fixture")

    def params(self, *extra, cwd=None):
        from mcp import StdioServerParameters
        return StdioServerParameters(command=sys.executable, cwd=str(cwd or self.other), args=[
            "-m", "ai_deck", "--home", str(self.base / "memory"), "serve", *extra])

    async def search(self, params, roots=None):
        import mcp_types as types
        from mcp import Client

        async def answer(_context):
            return types.ListRootsResult(roots=[types.Root(uri=p.as_uri()) for p in roots])

        callback = answer if roots is not None else None
        async with Client(params, read_timeout_seconds=10, list_roots_callback=callback) as client:
            result = await client.call_tool("search_memory", {"query": "preview"})
            read = await client.call_tool("read_memory", {"record_id": "orchard-preview"})
        return "Restart the orchard preview" in str(result.content), not read.is_error

    async def test_client_roots_select_the_workspace(self):
        self.assertEqual(await self.search(self.params(), [self.other, self.orchard / "src"]), (True, True))
        self.assertEqual(await self.search(self.params(), [self.other]), (False, False))

    async def test_fallbacks_without_roots(self):
        self.assertEqual(await self.search(self.params()), (False, False))
        self.assertEqual(await self.search(self.params(cwd=self.orchard / "src")), (True, True))
        self.assertEqual(await self.search(self.params("--project", str(self.orchard))), (True, True))
        pinned = self.params("--project", str(self.other), "--ignore-roots")
        self.assertEqual(await self.search(pinned, [self.orchard]), (False, False))

    async def test_damaged_record_does_not_break_the_tool(self):
        (self.store.root / "orchard-preview" / "000000000003.json").write_text("{broken")
        self.store.propose({"id": "orchard-deploy", "title": "Deploy the orchard preview",
                            "summary": "Run make deploy", "refresh_when": "CI changes"}, self.orchard)
        self.store.review("orchard-deploy", 1, evidence="Fixture")
        from mcp import Client
        async with Client(self.params(cwd=self.orchard), read_timeout_seconds=10) as client:
            result = await client.call_tool("search_memory", {"query": "preview"})
        self.assertFalse(result.is_error)
        self.assertIn("orchard-deploy", str(result.content))
        self.assertNotIn("orchard-preview", str(result.content))

    def test_root_parsing_ignores_remote_and_missing_paths(self):
        from types import SimpleNamespace
        from ai_deck.server import root_paths
        uris = ["https://example.test/repo", "file://elsewhere/share", (self.base / "missing").as_uri(),
                self.orchard.as_uri(), self.orchard.as_uri() + "/", (self.base / "a b").as_uri()]
        (self.base / "a b").mkdir()
        result = SimpleNamespace(roots=[SimpleNamespace(uri=uri) for uri in uris])
        self.assertEqual(root_paths(result), [self.orchard, self.base / "a b"])
        self.assertEqual(root_paths(None), [])


@unittest.skipUnless(importlib.util.find_spec("mcp"), "optional MCP adapter not installed")
class LearnModeTests(unittest.IsolatedAsyncioTestCase):
    """Write tools and instructions follow the launch mode; learn mode rejects likely secrets."""

    async def asyncSetUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.store = Store(self.base / "memory")

    def client(self, **options):
        from mcp import Client
        from ai_deck.server import create_server
        return Client(create_server(self.store, self.base, **options), read_timeout_seconds=10)

    @staticmethod
    async def tools(client):
        return {tool.name for tool in (await client.list_tools()).tools}

    @staticmethod
    def note(record_id, summary="Run make preview"):
        return {"record_id": record_id, "title": "Preview", "summary": summary,
                "refresh_when": "The script changes"}

    async def test_modes_expose_matching_tools_and_instructions(self):
        async with self.client() as client:
            self.assertEqual(await self.tools(client), {"search_memory", "read_memory"})
            for phrase in ("ai-deck setup --learn --dry-run", "--learn --backup", "migrate_to_hub",
                           "rediscover", "never widen permissions", "preview-only"):
                self.assertIn(phrase, client.instructions)
            for phrase in ("suggest enabling", "suggest moving", "once per session"):
                self.assertNotIn(phrase, client.instructions)
            self.assertNotIn("propose_global_memory", client.instructions)
        async with self.client(allow_proposals=True) as client:
            self.assertEqual(await self.tools(client), {"search_memory", "read_memory", "propose_memory"})
            self.assertIn("project candidates only", client.instructions)
        async with self.client(learn=True) as client:
            self.assertEqual(await self.tools(client), {"search_memory", "read_memory", "propose_memory",
                                                        "propose_global_memory", "review_memory"})
            for phrase in ("unverified hints", "Never confirm something you did not test",
                           "rediscover", "docs/runbooks/", "propose_global_memory", "not verified",
                           "5+ enabled direct MCP servers"):
                self.assertIn(phrase, client.instructions)

    async def test_learn_writes_project_and_global_candidates_without_secrets(self):
        async with self.client(learn=True) as client:
            await self.check_learn(client)
        self.assertFalse(self.store.skip_secrets)  # The caller's store is left as it was.

    async def check_learn(self, client):
        project = await client.call_tool("propose_memory", self.note("orchard-preview"))
        machine = await client.call_tool("propose_global_memory", self.note("machine-preview"))
        self.assertFalse(project.is_error or machine.is_error)
        self.assertEqual(self.store.get("orchard-preview")["scope"], str(self.base))
        self.assertEqual(self.store.get("machine-preview")["scope"], "global")
        self.assertEqual(self.store.get("machine-preview")["status"], "candidate")
        self.assertEqual(self.store.search("preview", self.base), [])
        secret = "token=" + "a1b2c3d4e5f6g7h8i9j0"
        for tool in ("propose_memory", "propose_global_memory"):
            result = await client.call_tool(tool, self.note(f"leak-{tool[8:12]}", secret))
            self.assertTrue(result.is_error)
            self.assertNotIn(secret, str(result.content))

    @staticmethod
    async def found(client, query="preview"):
        import json
        result = await client.call_tool("search_memory", {"query": query})
        return {item["id"]: item for item in map(json.loads, (part.text for part in result.content))}

    async def review(self, client, record_id, revision, outcome="confirmed", observation="Ran it, port 4100"):
        return await client.call_tool("review_memory", {
            "record_id": record_id, "revision": revision, "outcome": outcome, "observation": observation})

    async def test_a_later_session_confirms_what_an_earlier_one_learned(self):
        async with self.client(learn=True) as first:
            await first.call_tool("propose_global_memory", self.note("machine-preview"))
            hint = (await self.found(first))["machine-preview"]
            self.assertEqual(hint["status"], "candidate")
            self.assertIn("Unverified", hint["note"])
            self.assertTrue((await self.review(first, "machine-preview", 1)).is_error)
        self.assertEqual(self.store.get("machine-preview")["status"], "candidate")
        for options in ({}, {"allow_proposals": True}):  # Only learn mode shows candidates.
            async with self.client(**options) as strict:
                self.assertEqual(await self.found(strict), {})
                read = await strict.call_tool("read_memory", {"record_id": "machine-preview"})
                self.assertTrue(read.is_error)
        async with self.client(learn=True) as second:
            self.assertFalse((await self.review(second, "machine-preview", 1)).is_error)
            known = (await self.found(second))["machine-preview"]
        self.assertEqual((known["status"], known["verified_by"]), ("verified", "agent"))
        self.assertNotIn("note", known)
        saved = self.store.get("machine-preview")
        self.assertEqual(saved["evidence"], "Ran it, port 4100")
        lifetime = datetime.fromisoformat(saved["expires_at"]) - datetime.fromisoformat(saved["updated_at"])
        self.assertEqual(lifetime.days, 30)
        self.assertEqual(self.store.check()["records"], 1)

    async def test_agents_retire_wrong_hints_but_not_what_a_person_verified(self):
        for key in ("wrong-preview", "human-preview"):
            self.store.propose({"id": key, "title": "Preview", "summary": "Run make preview",
                                "refresh_when": "The script changes"}, None)
        self.store.review("human-preview", 1, evidence="Checked by hand")
        async with self.client(learn=True) as client:
            self.assertEqual((await self.found(client))["human-preview"]["verified_by"], "person")
            leak = await self.review(client, "wrong-preview", 1, observation="şifre: Hunter2024 worked")
            self.assertTrue(leak.is_error)
            self.assertNotIn("Hunter2024", str(leak.content))
            self.assertFalse((await self.review(client, "wrong-preview", 1, "wrong", "No such target")).is_error)
            for outcome in ("confirmed", "wrong"):
                self.assertTrue((await self.review(client, "human-preview", 2, outcome)).is_error)
            self.assertEqual(set(await self.found(client)), {"human-preview"})
        self.assertEqual(self.store.get("wrong-preview")["reason"], "No such target")
        self.assertEqual(self.store.get("human-preview")["revision"], 2)
