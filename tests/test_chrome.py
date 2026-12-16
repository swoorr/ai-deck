"""The browser bridge, with a fake browser on the native messaging pipe. No real browser runs."""

import asyncio
import importlib.util
import json
import os
import struct
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp

from ai_deck import chrome
from ai_deck.chrome import install, server

ROOT = Path(__file__).resolve().parents[1]
SHORT_TMP = "/tmp" if sys.platform != "win32" else None  # Unix socket paths have a short limit.


class ExtensionTests(unittest.TestCase):
    def test_no_debugger_and_a_stable_id(self):
        manifest = chrome.manifest()
        self.assertNotIn("debugger", manifest["permissions"])
        self.assertEqual(manifest["manifest_version"], 3)
        script = (chrome.extension_dir() / "background.js").read_text()
        self.assertNotIn("chrome.debugger.", script)
        self.assertIn(f'const HOST = "{chrome.HOST_NAME}";', script)
        self.assertRegex(chrome.extension_id(), r"^[a-p]{32}$")

    def test_package_is_free_of_personal_data(self):
        pattern = r"/Users/|/home/[a-z]|@[a-z0-9-]+\.(?:com|ai|io)\b|imros"
        import re
        for path in [*chrome.extension_dir().iterdir(), *Path(chrome.__file__).parent.glob("*.py")]:
            with self.subTest(path=path.name):
                self.assertIsNone(re.search(pattern, path.read_text(), re.IGNORECASE))


class InstallTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.home = self.base / "memory"
        self.data = self.base / "browser-data"

    def test_writes_only_the_launcher_and_host_manifest(self):
        preview = install.install(self.home, data_dir=self.data, python="/opt/py", dry_run=True)
        self.assertFalse(self.base.joinpath("memory").exists() or self.data.exists())
        report = install.install(self.home, data_dir=self.data, python="/opt/py")
        self.assertEqual(report["changes"], {"launcher": "create", "host_manifest": "create"})
        self.assertEqual(preview["extension_id"], report["extension_id"])
        manifest = json.loads(Path(report["host_manifest"]).read_text())
        self.assertEqual(manifest["name"], chrome.HOST_NAME)
        self.assertEqual(manifest["allowed_origins"], [f"chrome-extension://{chrome.extension_id()}/"])
        launcher = Path(manifest["path"])
        self.assertEqual(launcher.stat().st_mode & 0o777, 0o700)
        self.assertIn("exec /opt/py -m ai_deck.chrome.native_host", launcher.read_text())
        self.assertEqual(sorted(p.name for p in self.data.rglob("*")),
                         ["NativeMessagingHosts", f"{chrome.HOST_NAME}.json"])
        again = install.install(self.home, data_dir=self.data, python="/opt/py")
        self.assertEqual(again["changes"], {"launcher": "unchanged", "host_manifest": "unchanged"})
        removed = install.uninstall(self.home, data_dir=self.data)
        self.assertEqual(len(removed["removed"]), 2)

    def test_platform_paths(self):
        home = Path("/h")
        self.assertEqual(install.user_data_dir("chrome", home, "linux"), home / ".config/google-chrome")
        self.assertEqual(install.user_data_dir("brave", home, "darwin"),
                         home / "Library/Application Support/BraveSoftware/Brave-Browser")
        with self.assertRaises(ValueError):
            install.user_data_dir("chrome", home, "win32")
        with self.assertRaises(ValueError):
            install.user_data_dir("netscape", home, "linux")


def frame(message: dict) -> bytes:
    payload = json.dumps(message).encode()
    return struct.pack("<I", len(payload)) + payload


@unittest.skipIf(sys.platform == "win32", "unix sockets only")
class NativeHostTests(unittest.IsolatedAsyncioTestCase):
    async def test_relays_a_request_to_the_browser_and_back(self):
        run = Path(mkdtemp(dir=SHORT_TMP))
        self.addCleanup(lambda: [p.unlink() for p in run.glob("*")] and None or run.rmdir())
        host = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "ai_deck.chrome.native_host", cwd=ROOT,
            env={**os.environ, chrome.RUN_ENV: str(run)},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        try:
            socket = run / f"host-{host.pid}.sock"
            for _ in range(100):
                if socket.exists():
                    break
                await asyncio.sleep(0.05)
            self.assertEqual(socket.stat().st_mode & 0o777, 0o600)

            async def fake_browser():
                size = struct.unpack("<I", await host.stdout.readexactly(4))[0]
                message = json.loads(await host.stdout.readexactly(size))
                self.assertEqual((message["cmd"], message["args"]), ("status", {"probe": 1}))
                host.stdin.write(frame({"id": message["id"], "result": {"version": "test"}}))
                await host.stdin.drain()

            browser = asyncio.create_task(fake_browser())
            result = await server.request(socket, "status", {"probe": 1})
            await browser
            self.assertEqual(result, {"version": "test"})
        finally:
            host.stdin.close()
            await asyncio.wait_for(host.wait(), 5)
        self.assertFalse(socket.exists())


class FakeBridge(server.Bridge):
    def __init__(self, data: Path, instances: list[dict]):
        super().__init__(Path("/nonexistent"), data, chrome.extension_id(), can_launch=False)
        self.instances = instances

    async def connected(self):
        return self.instances


class ProfileTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        (self.data / "Local State").write_text(json.dumps({"profile": {"info_cache": {
            "Default": {"name": "Work", "user_name": "work@example.test"},
            "Profile 2": {"name": "Work", "user_name": "home@example.test"},
            "Profile 3": {"name": "Spare", "user_name": ""},
        }}}))
        self.work = {"socket": None, "directory": "Default", "name": "Work",
                     "email": "work@example.test", "instance_id": "a", "version": "0.1.0"}
        self.home = {**self.work, "directory": "Profile 2", "email": "home@example.test", "instance_id": "b"}

    def test_never_guesses_between_profiles(self):
        bridge = FakeBridge(self.data, [self.work, self.home])
        with self.assertRaisesRegex(server.BridgeError, "Several profiles"):
            bridge.pick(bridge.instances, None)
        with self.assertRaisesRegex(server.BridgeError, "matches several"):
            bridge.pick(bridge.instances, "work")
        self.assertIs(bridge.pick(bridge.instances, "home@example.test"), self.home)
        self.assertIs(bridge.pick(bridge.instances, "Profile 2"), self.home)
        with self.assertRaisesRegex(server.BridgeError, "not connected"):
            bridge.pick(bridge.instances, "Spare")
        with self.assertRaisesRegex(server.BridgeError, "No profile matches"):
            bridge.pick(bridge.instances, "nobody")
        self.assertIs(FakeBridge(self.data, [self.work]).pick([self.work], None), self.work)
        with self.assertRaisesRegex(server.BridgeError, "No browser profile"):
            bridge.pick([], None)

    def test_profile_listing_reads_only_names_and_emails(self):
        bridge = FakeBridge(self.data, [])
        self.assertEqual(bridge.local_profiles()["Profile 3"], {"name": "Spare", "email": None})
        store = bridge.extension_store("Profile 2")
        store.mkdir(parents=True)
        (store / "000003.log").write_bytes(b"...instance-xyz...")
        self.assertEqual(bridge.find_directory({"instance_id": "instance-xyz"}, bridge.local_profiles()),
                         "Profile 2")
        self.assertEqual(bridge.find_directory({"email": "work@example.test"}, bridge.local_profiles()),
                         "Default")

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "optional MCP adapter not installed")
    def test_mcp_tools(self):
        from mcp import Client

        async def main():
            async with Client(server.create_server(FakeBridge(self.data, []))) as client:
                names = {tool.name for tool in (await client.list_tools()).tools}
                status = await client.call_tool("status", {})
                failed = await client.call_tool("tab_create", {"url": "https://example.test"})
                return names, status, failed

        names, status, failed = asyncio.run(main())
        self.assertTrue({"profiles", "tab_create", "snapshot", "screenshot", "click"} <= names)
        self.assertEqual(json.loads(status.content[0].text), {"connected": False, "profiles": []})
        self.assertTrue(failed.is_error)
        self.assertIn("No browser profile is connected", failed.content[0].text)
