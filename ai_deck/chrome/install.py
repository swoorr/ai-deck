"""Register the native messaging host for a Chromium-based browser on macOS or Linux.

The browser can only start an executable without arguments, so this writes a
private launcher script next to the memory store and points the host manifest
at it. The extension itself is loaded once per profile from `extension_dir()`
with "Load unpacked"; browsers offer no supported silent install for it.
"""

import json
import os
import shlex
import sys
from pathlib import Path

from . import HOST_NAME, RUN_ENV, extension_dir, extension_id, run_dir

BROWSERS = ("chrome", "chromium", "brave", "edge")
_DATA = {
    "darwin": {
        "chrome": "Library/Application Support/Google/Chrome",
        "chromium": "Library/Application Support/Chromium",
        "brave": "Library/Application Support/BraveSoftware/Brave-Browser",
        "edge": "Library/Application Support/Microsoft Edge",
    },
    "linux": {
        "chrome": ".config/google-chrome",
        "chromium": ".config/chromium",
        "brave": ".config/BraveSoftware/Brave-Browser",
        "edge": ".config/microsoft-edge",
    },
}
APPS = {
    "chrome": ("Google Chrome", ("google-chrome", "google-chrome-stable")),
    "chromium": ("Chromium", ("chromium", "chromium-browser")),
    "brave": ("Brave Browser", ("brave-browser", "brave")),
    "edge": ("Microsoft Edge", ("microsoft-edge", "microsoft-edge-stable")),
}


def platform_key(platform: str | None = None) -> str:
    platform = platform or sys.platform
    if platform == "darwin":
        return "darwin"
    if platform.startswith("linux"):
        return "linux"
    raise ValueError("The browser bridge supports macOS and Linux. Windows lacks the unix sockets it uses.")


def user_data_dir(browser: str = "chrome", home: Path | None = None, platform: str | None = None) -> Path:
    if browser not in BROWSERS:
        raise ValueError(f"Unknown browser: {browser}. Use one of {', '.join(BROWSERS)}")
    return (home or Path.home()) / _DATA[platform_key(platform)][browser]


def launcher_text(python: str, run: Path) -> str:
    return ("#!/bin/sh\n"
            "# Started by the browser for the ai-deck bridge. Regenerate with: ai-deck chrome install\n"
            f"{RUN_ENV}={shlex.quote(str(run))} exec {shlex.quote(python)} -m ai_deck.chrome.native_host\n")


def host_manifest(launcher: Path) -> dict:
    return {
        "name": HOST_NAME,
        "description": "ai-deck browser bridge native host",
        "path": str(launcher),
        "type": "stdio",
        "allowed_origins": [f"chrome-extension://{extension_id()}/"],
    }


def _write(path: Path, text: str, mode: int) -> str:
    if path.exists() and path.read_text(encoding="utf-8") == text and path.stat().st_mode & 0o777 == mode:
        return "unchanged"
    action = "replace" if path.exists() else "create"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(text, encoding="utf-8")
    os.chmod(temporary, mode)
    os.replace(temporary, path)
    return action


def install(home: Path, *, browser: str = "chrome", data_dir: Path | None = None,
            python: str | None = None, dry_run: bool = False) -> dict:
    """Write the launcher and host manifest. Other browser files are never touched."""
    data = data_dir or user_data_dir(browser)
    run = run_dir(home)
    launcher = home / "chrome" / "native-host"
    manifest_path = data / "NativeMessagingHosts" / f"{HOST_NAME}.json"
    launcher_body = launcher_text(python or sys.executable, run)
    manifest_body = json.dumps(host_manifest(launcher), indent=2) + "\n"
    report = {
        "browser": browser, "dry_run": dry_run, "extension_id": extension_id(),
        "extension_dir": str(extension_dir()), "launcher": str(launcher),
        "host_manifest": str(manifest_path), "run_dir": str(run),
        "next": [
            "Open chrome://extensions in each profile you want to use",
            "Turn on Developer mode, choose Load unpacked and select extension_dir",
            "Add the server to your agents: ai-deck chrome setup",
        ],
    }
    if not dry_run:
        for directory in (home, home / "chrome", run):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        report["changes"] = {
            "launcher": _write(launcher, launcher_body, 0o700),
            "host_manifest": _write(manifest_path, manifest_body, 0o644),
        }
    return report


def uninstall(home: Path, *, browser: str = "chrome", data_dir: Path | None = None) -> dict:
    data = data_dir or user_data_dir(browser)
    removed = []
    for path in (data / "NativeMessagingHosts" / f"{HOST_NAME}.json", home / "chrome" / "native-host"):
        if path.exists():
            path.unlink()
            removed.append(str(path))
    return {"browser": browser, "removed": removed,
            "note": "Remove the extension itself from chrome://extensions in each profile."}
