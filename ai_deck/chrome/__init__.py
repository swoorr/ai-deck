"""Let local AI clients drive browser profiles through a small extension, never `chrome.debugger`.

    AI client -> ai-deck chrome serve (stdio MCP) -> unix socket -> native host -> extension

Chrome starts one native host per profile that has the extension. Each host
listens on its own private unix socket (mode 0600) in the run directory. The
MCP server finds the sockets, asks each extension which profile it is, and
never guesses between several connected profiles. There is no network port.

Because the extension does not use the debugger API, Chrome shows no "being
debugged" banner. The trade-off: input events are synthesized inside the page
(`isTrusted` is false), and `evaluate` follows the page's content security policy.
"""

import base64
import hashlib
import json
import os
from importlib import resources
from pathlib import Path

HOST_NAME = "dev.ai_deck.chrome"
RUN_ENV = "AI_DECK_CHROME_RUN_DIR"
DATA_ENV = "AI_DECK_CHROME_USER_DATA_DIR"


def extension_dir() -> Path:
    return Path(str(resources.files(__package__).joinpath("extension")))


def manifest() -> dict:
    return json.loads((extension_dir() / "manifest.json").read_text(encoding="utf-8"))


def extension_id(key: str | None = None) -> str:
    """Chrome derives an unpacked extension's ID from the public key in its manifest."""
    der = base64.b64decode(key or manifest()["key"])
    return "".join(chr(ord("a") + int(c, 16)) for c in hashlib.sha256(der).hexdigest()[:32])


def run_dir(home: Path) -> Path:
    if override := os.environ.get(RUN_ENV):
        return Path(override)
    return home / "chrome" / "run"
