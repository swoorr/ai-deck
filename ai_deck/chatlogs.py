"""Read the user's own typed messages from local Claude Code and Codex logs.

Only known conversation files are opened: ``projects/<project>/<session>.jsonl``
for Claude Code and ``rollout-*.jsonl`` for Codex. Symlinks, sub-agent logs,
tool results, meta lines and injected instructions are skipped. Every message
is filtered by its own timestamp; file times are never used as evidence.
Secret and private-data filtering belongs to the caller.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

CLIENTS = ("claude", "codex")
MAX_LINE_BYTES = 4 * 1024 * 1024
_CHUNK = 1024 * 1024
_PAIR_WINDOW = timedelta(seconds=120)

# Text the client or harness put in the user's turn, not something the user typed.
_PREFIXES = (
    "# AGENTS.md instructions",
    "Caveat: The messages below were generated",
    "This session is being continued from a previous conversation",
    "[Request interrupted by user",
)
_WRAPPED = re.compile(r"\A<([A-Za-z_][\w.-]*)(?:\s[^>]*)?>.*</\1>\s*\Z", re.S)
_INJECTED_TAGS = re.compile(
    r"\A<(environment_context|user_instructions|system-reminder|command-name|command-message|"
    r"command-args|local-command-stdout|local-command-stderr|local-command-caveat|"
    r"user-prompt-submit-hook|turn_aborted|subagent_notification|task-notification|"
    r"bash-input|bash-stdout|bash-stderr|permissions instructions|INSTRUCTIONS)[\s>]")
_DAY_DIR = re.compile(r"\A\d{1,4}\Z")


def roots(client: str, home: Path, env: dict) -> list[Path]:
    """Known log directories for a client, whether or not they exist."""
    home = Path(home)
    if client == "claude":
        return [_base(env.get("CLAUDE_CONFIG_DIR"), home, ".claude") / "projects"]
    if client == "codex":
        base = _base(env.get("CODEX_HOME"), home, ".codex")
        return [base / "sessions", base / "archived_sessions"]
    raise ValueError(f"Unsupported client: {client!r}")


def _base(value: object, home: Path, default: str) -> Path:
    if isinstance(value, str) and value.strip() and "\0" not in value:
        text = value.strip()
        if text == "~" or text.startswith("~/"):
            return home / text[2:]
        if os.path.isabs(text):
            return Path(text)
    return home / default


def read(client: str, *, home: Path, env: dict, since: datetime, until: datetime,
         stats: dict) -> Iterator[tuple[datetime, Path | None, str]]:
    """Yield (UTC time, working directory or None, text) for each typed user message."""
    if client not in CLIENTS:
        raise ValueError(f"Unsupported client: {client!r}")
    for name, value in (("since", since), ("until", until)):
        if not isinstance(value, datetime) or value.utcoffset() is None:
            raise ValueError(f"{name} must be a timezone-aware datetime")
    since, until = since.astimezone(timezone.utc), until.astimezone(timezone.utc)
    for key in ("files", "unreadable", "undated", "out_of_range", "oversized",
                "malformed", "skipped_files", "duplicates", "messages"):
        stats.setdefault(key, 0)
    if since > until:
        return
    seen: set[bytes] = set()
    for root in roots(client, Path(home), env):
        for path in _files(client, root, until, stats):
            yield from _read_file(client, path, since, until, stats, seen)


# ---- discovery --------------------------------------------------------------

def _files(client: str, root: Path, until: datetime, stats: dict) -> Iterator[Path]:
    try:
        if root.parent.is_symlink():
            stats["skipped_files"] += 1
            return
        info = os.lstat(root)
    except FileNotFoundError:
        return
    except OSError:
        stats["unreadable"] += 1
        return
    if not stat.S_ISDIR(info.st_mode):  # symlinked or odd root
        stats["skipped_files"] += 1
        return
    if client == "claude":
        yield from _claude_files(root, stats)
    elif root.name == "archived_sessions":
        yield from _codex_files(root, 0, (), until, stats)
    else:
        yield from _codex_files(root, 3, (), until, stats)


def _scan(directory: Path, stats: dict) -> list[os.DirEntry]:
    try:
        with os.scandir(directory) as entries:
            return sorted(entries, key=lambda entry: entry.name)
    except OSError:
        stats["unreadable"] += 1
        return []


def _claude_files(root: Path, stats: dict) -> Iterator[Path]:
    for project in _scan(root, stats):
        if project.name.startswith("."):
            continue
        if project.is_symlink():
            stats["skipped_files"] += 1
            continue
        if not project.is_dir(follow_symlinks=False):
            continue
        # Sub-agent logs live deeper (<session>/subagents/); only direct files count.
        for entry in _scan(Path(project.path), stats):
            if not entry.name.endswith(".jsonl") or entry.name.startswith("."):
                continue
            if entry.is_symlink() or entry.name.startswith("agent-"):
                stats["skipped_files"] += 1
                continue
            if entry.is_file(follow_symlinks=False):
                yield Path(entry.path)


def _codex_files(directory: Path, depth: int, parts: tuple, until: datetime,
                 stats: dict) -> Iterator[Path]:
    for entry in _scan(directory, stats):
        if entry.name.startswith("."):
            continue
        if entry.is_symlink():
            stats["skipped_files"] += 1
            continue
        if depth and entry.is_dir(follow_symlinks=False):
            if not _DAY_DIR.match(entry.name):
                continue
            nested = parts + (int(entry.name),)
            if _starts_after(nested, until):
                continue
            yield from _codex_files(Path(entry.path), depth - 1, nested, until, stats)
        elif (depth in (0, 3) and entry.name.startswith("rollout-") and entry.name.endswith(".jsonl")
              and entry.is_file(follow_symlinks=False)):
            yield Path(entry.path)


def _starts_after(parts: tuple, until: datetime) -> bool:
    """Dated folders hold sessions started that (local) day; all later folders can be skipped.

    A day of slack covers any time zone; folders before ``since`` are always read,
    because a session may keep running long after it started.
    """
    try:
        first = date(*(parts + (1, 1))[:3])
    except (ValueError, TypeError):
        return False
    return first > until.date() + timedelta(days=1)


# ---- reading ----------------------------------------------------------------

def _lines(stream, stats: dict) -> Iterator[bytes]:
    while True:
        line = stream.readline(MAX_LINE_BYTES + 1)
        if not line:
            return
        if len(line) > MAX_LINE_BYTES and not line.endswith(b"\n"):
            stats["oversized"] += 1
            while True:  # drain the rest of this line without keeping it
                rest = stream.readline(_CHUNK)
                if not rest or rest.endswith(b"\n"):
                    break
            continue
        yield line


def _read_file(client, path, since, until, stats, seen):
    try:
        stream = open(path, "rb", buffering=_CHUNK)
    except OSError:
        stats["unreadable"] += 1
        return
    with stream:
        try:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                stats["skipped_files"] += 1
                return
            stats["files"] += 1
            parse = _claude_entries if client == "claude" else _codex_entries
            for when, cwd, text in parse(_entries(stream, stats), stats):
                if when is None:
                    stats["undated"] += 1
                    continue
                if not since <= when <= until:
                    stats["out_of_range"] += 1
                    continue
                key = hashlib.sha256(f"{when.isoformat()}\0{cwd}\0{text}".encode()).digest()
                if key in seen:
                    stats["duplicates"] += 1
                    continue
                seen.add(key)
                stats["messages"] += 1
                yield when, cwd, text
        except OSError:
            stats["unreadable"] += 1


def _entries(stream, stats: dict) -> Iterator[dict]:
    for line in _lines(stream, stats):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except (UnicodeError, ValueError, RecursionError):
            stats["malformed"] += 1
            continue
        if isinstance(entry, dict):
            yield entry
        else:
            stats["malformed"] += 1


def _time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        when = datetime.fromisoformat(value)
        return when.astimezone(timezone.utc) if when.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def _cwd(value: object) -> Path | None:
    if (isinstance(value, str) and value and "\0" not in value and os.path.isabs(value)
            and not re.search(r"[\ud800-\udfff]", value)):
        return Path(value)
    return None


def _typed(text: str) -> str | None:
    text = text.strip()
    if not text or text.startswith(_PREFIXES) or re.search(r"[\ud800-\udfff]", text):
        return None
    if _INJECTED_TAGS.match(text) or _WRAPPED.match(text):
        return None
    return text


def _texts(content: object, *, allowed: set[str]) -> list[str] | None:
    """Text parts, or None when the turn carries tool output rather than typing."""
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list):
        return []
    texts = []
    for item in content:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if not isinstance(kind, str):
            continue
        if kind in {"tool_result", "function_call_output", "tool_use"}:
            return None
        if kind in allowed and isinstance(item.get("text"), str):
            texts.append(item["text"])
    return texts


def _claude_entries(entries, stats):
    for entry in entries:
        if entry.get("type") != "user" or entry.get("isSidechain") or entry.get("isMeta"):
            continue
        if entry.get("isCompactSummary") or entry.get("isVisibleInTranscriptOnly"):
            continue
        if entry.get("toolUseResult") is not None or entry.get("sourceToolUseID"):
            continue
        if entry.get("userType") not in (None, "external"):
            continue
        message = entry.get("message")
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        parts = _texts(message.get("content"), allowed={"text"})
        if not parts:
            continue
        text = _typed("\n".join(parts))
        if text is None:
            continue
        yield _time(entry.get("timestamp")), _cwd(entry.get("cwd")), text


def _codex_entries(entries, stats):
    cwd = None
    recent: list[tuple[bytes, datetime, str]] = []  # (digest, time, source) awaiting a twin
    for entry in entries:
        kind = entry.get("type")
        payload = entry.get("payload")
        if not isinstance(payload, dict):
            continue
        if kind == "session_meta":
            source = payload.get("source")
            if isinstance(source, dict) and "subagent" in source or source == "subagent":
                stats["skipped_files"] += 1
                return
            cwd = _cwd(payload.get("cwd")) or cwd
            continue
        if kind == "turn_context":
            cwd = _cwd(payload.get("cwd")) or cwd
            continue
        if kind == "event_msg" and payload.get("type") == "user_message":
            message = payload.get("message")
            parts = [message] if isinstance(message, str) else []
            origin = "event"
        elif (kind == "response_item" and payload.get("type") == "message"
              and payload.get("role") == "user"):
            parts = _texts(payload.get("content"), allowed={"input_text", "text"})
            origin = "item"
        else:
            continue
        if not parts:
            continue
        text = _typed("\n".join(parts))
        if text is None:
            continue
        when = _time(entry.get("timestamp"))
        if when is not None:
            # Newer Codex writes each typed message twice: as an event and as a response item.
            digest = hashlib.sha256(f"{cwd}\0{text}".encode()).digest()
            recent = [r for r in recent if abs(when - r[1]) <= _PAIR_WINDOW]
            twin = next((r for r in recent if r[0] == digest and r[2] != origin), None)
            if twin is not None:
                recent.remove(twin)
                stats["duplicates"] += 1
                continue
            recent.append((digest, when, origin))
        yield when, cwd, text
