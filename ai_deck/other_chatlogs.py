"""Read the user's own prompts from Cursor and OpenCode chat logs, read-only.

`read()` yields `(when, project, text)` for user-written messages only: tool
output, injected context (AGENTS.md, rules, attached files), synthetic parts and
sub-agent conversations are skipped. Every message needs its own timestamp;
file modification times are never used. SQLite stores are opened with
`mode=ro&immutable=1`, so nothing is written and no `-wal`/`-shm` file is
created (a write still pending in a live WAL is therefore not seen). Symlinks
are never followed. Counters go into `stats`; no content or path is printed.

Supported sources (schemas checked against the public sources):

* Cursor agent transcripts: `~/.cursor/projects/*/agent-transcripts/**.jsonl`,
  lines with role `user` and a per-line timestamp. Lines without one count as
  `undated` (current Cursor transcripts usually carry none).
* Cursor `state.vscdb` (macOS, Linux, Windows user dirs): `cursorDiskKV` rows
  `bubbleId:<composer>:<bubble>` with `type == 1` and `createdAt`; the project
  comes from `workspaceStorage/*/workspace.json` + `composer.composerData`.
* OpenCode `opencode*.db` under `$XDG_DATA_HOME/opencode`: v1 tables
  `session`/`message`/`part` and the newer `session_v2`/`session_message`.
* OpenCode legacy JSON storage `storage/{session,message,part}`.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

CLIENTS = ("cursor", "opencode")
MAX_JSON_BYTES = 8 * 1024 * 1024
MAX_LINE_BYTES = 1024 * 1024
MAX_VALUE_BYTES = 1024 * 1024
MAX_DEPTH = 6
SUBAGENT_DIRS = {"subagents", "subagent", "sub-agents"}

# Context blocks that clients inject into a user turn.
INJECTED_TAGS = (
    "user_info", "rules", "user_rules", "project_rules", "always_applied_workspace_rules",
    "agent_requestable_workspace_rules", "workspace_rules", "agent_skills", "available_skills",
    "manually_attached_skills", "attached_files", "open_and_recently_viewed_files",
    "recently_viewed_files", "additional_data", "system_reminder", "system-reminder",
    "environment_context", "environment_details", "git_status", "project_layout", "instructions",
    "INSTRUCTIONS", "cursor_commands", "terminal_files_information", "image_files", "linter_errors",
    "mcp_file_system", "task_notification", "subagent_result", "tool_result",
)
_TAGS = "|".join(re.escape(t) for t in INJECTED_TAGS)
INJECTED = re.compile(rf"<({_TAGS})(?:\s[^>]*)?>.*?</\1>", re.S)
USER_QUERY = re.compile(r"<user_query>(.*?)</user_query>", re.S)
INJECTED_START = re.compile(
    r"^\s*(?:#\s*AGENTS\.md\b|#\s*CLAUDE\.md\b|Instructions from:|<command-name>|<local-command)",
    re.I,
)
TIME_KEYS = ("timestamp", "createdAt", "created_at", "time", "ts", "date")
PATH_KEYS = ("cwd", "workspace", "workspacePath", "workspace_path", "projectPath", "project_path")


# --- shared helpers ----------------------------------------------------------

def _bump(stats: dict, key: str, n: int = 1) -> None:
    stats[key] = stats.get(key, 0) + n


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _when(value) -> datetime | None:
    """Parse epoch seconds/milliseconds or an ISO string with an offset; else None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, dict):
        for key in ("created", "createdAt", "start"):
            if key in value:
                return _when(value[key])
        return None
    if isinstance(value, (int, float)):
        if value <= 0:
            return None
        try:
            seconds = value / 1000 if value > 1e11 else value
            return datetime.fromtimestamp(seconds, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"\d{9,16}", text):
            return _when(int(text))
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
            return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
        except (ValueError, OverflowError):
            return None
    return None


def _abs_path(value) -> Path | None:
    if not isinstance(value, str) or not value.strip() or re.search(r"[\x00\ud800-\udfff]", value):
        return None
    text = value.strip()
    if text.startswith("file://"):
        parsed = urlparse(text)
        text = unquote(parsed.path)
        if re.match(r"^/[A-Za-z]:/", text):
            text = text[1:]
    if "\0" not in text and (os.path.isabs(text) or re.match(r"^[A-Za-z]:[\\/]", text)):
        return Path(text)
    return None


def _clean(text: str) -> str:
    """Return the user's own words from a turn, or '' if it is all injected context."""
    if not isinstance(text, str) or re.search(r"[\ud800-\udfff]", text):
        return ""
    queries = USER_QUERY.findall(text)
    if queries:
        text = "\n".join(q.strip() for q in queries)
    text = INJECTED.sub("", text).strip()
    if not text or INJECTED_START.match(text):
        return ""
    return text


def _is_link(path: Path) -> bool:
    try:
        return path.is_symlink()
    except OSError:
        return True


def _safe_dir(path: Path) -> bool:
    try:
        return not path.is_symlink() and path.is_dir()
    except OSError:
        return False


def _safe_file(path: Path) -> bool:
    try:
        return not path.is_symlink() and path.is_file()
    except OSError:
        return False


def _children(path: Path, stats: dict):
    """Directory entries without following symlinks, sorted by name."""
    try:
        with os.scandir(path) as it:
            entries = sorted(it, key=lambda e: e.name)
    except OSError:
        _bump(stats, "unreadable")
        return
    for entry in entries:
        if entry.is_symlink():
            _bump(stats, "symlinks")
            continue
        yield entry


def _read_json(path: Path, stats: dict):
    try:
        if path.stat().st_size > MAX_JSON_BYTES:
            _bump(stats, "too_large")
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        _bump(stats, "unreadable")
        return None


def _connect(path: Path) -> sqlite3.Connection:
    """Open a SQLite file strictly read-only; immutable=1 creates no WAL/SHM/journal."""
    uri = "file:" + quote(str(path.resolve()), safe="/:\\") + "?mode=ro&immutable=1"
    con = sqlite3.connect(uri, uri=True, timeout=1, check_same_thread=False)
    con.execute("PRAGMA query_only = 1")
    return con


def _tables(con: sqlite3.Connection) -> dict[str, set[str]]:
    names = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    out = {}
    for name in names:
        try:
            out[name] = {r[1] for r in con.execute(f'PRAGMA table_info("{name}")')}
        except sqlite3.Error:
            continue
    return out


def _json_value(raw):
    if raw is None:
        return None
    if isinstance(raw, bytes):
        if len(raw) > MAX_VALUE_BYTES:
            return None
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if not isinstance(raw, str) or len(raw) > MAX_VALUE_BYTES:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


class _Window:
    def __init__(self, since: datetime, until: datetime, stats: dict):
        self.since, self.until, self.stats = _utc(since), _utc(until), stats
        self.now = datetime.now(timezone.utc)

    def accept(self, when: datetime | None) -> bool:
        if when is None:
            _bump(self.stats, "undated")
            return False
        if when > self.now:
            _bump(self.stats, "future")
            return False
        if when < self.since or when > self.until:
            _bump(self.stats, "out_of_range")
            return False
        return True


# --- locations ---------------------------------------------------------------

def _cursor_user_dirs(home: Path, env: dict) -> list[Path]:
    dirs = [home / "Library" / "Application Support" / "Cursor" / "User"]
    config = _abs_path(env.get("XDG_CONFIG_HOME")) or home / ".config"
    dirs.append(config / "Cursor" / "User")
    appdata = _abs_path(env.get("APPDATA")) or home / "AppData" / "Roaming"
    dirs.append(appdata / "Cursor" / "User")
    return list(dict.fromkeys(dirs))


def _opencode_dir(home: Path, env: dict) -> Path:
    data = _abs_path(env.get("XDG_DATA_HOME")) or home / ".local" / "share"
    return data / "opencode"


def roots(client: str, home: Path, env: dict) -> list[Path]:
    """Known log locations for `client`, whether or not they exist."""
    home = Path(home)
    if client == "cursor":
        return [home / ".cursor" / "projects"] + _cursor_user_dirs(home, env)
    if client == "opencode":
        return [_opencode_dir(home, env)]
    raise ValueError(f"unsupported client: {client}")


def read(client: str, *, home: Path, env: dict, since: datetime, until: datetime, stats: dict):
    """Yield `(when_utc, project_or_None, text)` for user messages in [since, until]."""
    window = _Window(since, until, stats)
    home = Path(home)
    if client == "cursor":
        yield from _cursor_transcripts(home / ".cursor" / "projects", window)
        for user_dir in _cursor_user_dirs(home, env):
            yield from _cursor_state(user_dir, window)
    elif client == "opencode":
        yield from _opencode(_opencode_dir(home, env), window)
    else:
        raise ValueError(f"unsupported client: {client}")


# --- Cursor: agent transcripts -----------------------------------------------

def _transcript_files(root: Path, stats: dict, depth: int = 0):
    for entry in _children(root, stats):
        path = Path(entry.path)
        if entry.is_dir(follow_symlinks=False):
            if entry.name.lower() in SUBAGENT_DIRS:
                _bump(stats, "subagent_skipped")
                continue
            if depth < MAX_DEPTH:
                yield from _transcript_files(path, stats, depth + 1)
        elif entry.is_file(follow_symlinks=False) and path.suffix in (".jsonl", ".ndjson"):
            yield path


def _cursor_text(entry: dict) -> str:
    message = entry.get("message") if isinstance(entry.get("message"), dict) else entry
    content = message.get("content", message.get("text"))
    if isinstance(content, str):
        return content
    parts = []
    if isinstance(content, list):
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") in ("text", "input_text") \
                    and isinstance(item.get("text"), str):
                parts.append(item["text"])
    return "\n".join(parts)


def _first(entry: dict, keys) -> object:
    message = entry.get("message") if isinstance(entry.get("message"), dict) else {}
    for source in (entry, message):
        for key in keys:
            if key in source:
                return source[key]
    return None


def _cursor_transcripts(projects: Path, window: _Window):
    stats = window.stats
    if not _safe_dir(projects):
        return
    for project in _children(projects, stats):
        if not project.is_dir(follow_symlinks=False):
            continue
        transcripts = Path(project.path) / "agent-transcripts"
        if not _safe_dir(transcripts):
            continue
        for path in _transcript_files(transcripts, stats):
            _bump(stats, "files")
            yield from _transcript(path, window)


def _transcript(path: Path, window: _Window):
    stats = window.stats
    try:
        handle = path.open("rb")
    except OSError:
        _bump(stats, "unreadable")
        return
    with handle:
        for raw in handle:
            if len(raw) > MAX_LINE_BYTES:
                _bump(stats, "too_large")
                continue
            try:
                entry = json.loads(raw)
            except ValueError:
                if raw.strip():
                    _bump(stats, "bad_lines")
                continue
            if not isinstance(entry, dict):
                continue
            role = _first(entry, ("role", "type"))
            if role != "user":
                continue
            if entry.get("isSidechain") or entry.get("isMeta") or entry.get("subagent"):
                _bump(stats, "skipped")
                continue
            text = _clean(_cursor_text(entry))
            if not text:
                _bump(stats, "skipped")
                continue
            when = _when(_first(entry, TIME_KEYS))
            if not window.accept(when):
                continue
            _bump(stats, "messages")
            yield when, _abs_path(_first(entry, PATH_KEYS)), text


# --- Cursor: state.vscdb ------------------------------------------------------

def _cursor_composer_projects(user_dir: Path, stats: dict) -> dict[str, Path]:
    """composerId -> workspace folder, from each workspace's own state.vscdb."""
    found: dict[str, Path] = {}
    storage = user_dir / "workspaceStorage"
    if not _safe_dir(storage):
        return found
    for entry in _children(storage, stats):
        if not entry.is_dir(follow_symlinks=False):
            continue
        ws = Path(entry.path)
        meta_path, db_path = ws / "workspace.json", ws / "state.vscdb"
        if not (_safe_file(meta_path) and _safe_file(db_path)):
            continue
        meta = _read_json(meta_path, stats)
        folder = _abs_path(meta.get("folder")) if isinstance(meta, dict) else None
        if folder is None:
            continue
        try:
            con = _connect(db_path)
        except sqlite3.Error:
            _bump(stats, "unreadable")
            continue
        try:
            row = con.execute(
                "SELECT value FROM ItemTable WHERE key = 'composer.composerData'"
            ).fetchone()
        except sqlite3.Error:
            row = None
        finally:
            con.close()
        data = _json_value(row[0]) if row else None
        composers = data.get("allComposers") if isinstance(data, dict) else None
        for composer in composers if isinstance(composers, list) else []:
            if isinstance(composer, dict) and isinstance(composer.get("composerId"), str):
                found[composer["composerId"]] = folder
    return found


SUBAGENT_KEYS = ("parentComposerId", "subagentInfo", "subAgentParentComposerId", "isSubagent")


def _cursor_state(user_dir: Path, window: _Window):
    stats = window.stats
    db_path = user_dir / "globalStorage" / "state.vscdb"
    if _is_link(user_dir) or _is_link(db_path.parent) or _is_link(db_path):
        _bump(stats, "symlinks")
        return
    if not _safe_file(db_path):
        return
    _bump(stats, "files")
    try:
        con = _connect(db_path)
        tables = _tables(con)
    except sqlite3.Error:
        _bump(stats, "unreadable")
        return
    try:
        if not {"key", "value"} <= tables.get("cursorDiskKV", set()):
            _bump(stats, "no_table")
            return
        projects = _cursor_composer_projects(user_dir, stats)
        skip: set[str] = set()
        for key, raw in con.execute(
            "SELECT key, value FROM cursorDiskKV WHERE key LIKE 'composerData:%'"
        ):
            data = _json_value(raw)
            if isinstance(data, dict) and any(data.get(k) for k in SUBAGENT_KEYS):
                skip.add(str(key).split(":", 1)[1])
        cursor = con.execute(
            "SELECT key, value FROM cursorDiskKV WHERE key LIKE 'bubbleId:%' ORDER BY key"
        )
        for key, raw in cursor:
            parts = str(key).split(":")
            if len(parts) < 3:
                continue
            data = _json_value(raw)
            if not isinstance(data, dict) or data.get("type") != 1:
                continue
            if parts[1] in skip:
                _bump(stats, "subagent_skipped")
                continue
            text = _clean(data.get("text") or "")
            if not text:
                _bump(stats, "skipped")
                continue
            when = _when(data.get("createdAt") or data.get("timestamp"))
            if not window.accept(when):
                continue
            _bump(stats, "messages")
            yield when, projects.get(parts[1]), text
    except sqlite3.Error:
        _bump(stats, "unreadable")
    finally:
        con.close()


# --- OpenCode -----------------------------------------------------------------

def _opencode(data_dir: Path, window: _Window):
    stats = window.stats
    if not _safe_dir(data_dir):
        return
    seen: set[str] = set()
    for entry in _children(data_dir, stats):
        name = entry.name
        if name.startswith("opencode") and name.endswith(".db") and entry.is_file(follow_symlinks=False):
            yield from _opencode_db(Path(entry.path), window, seen)
    storage = data_dir / "storage"
    if _safe_dir(storage):
        yield from _opencode_legacy(storage, window, seen)


def _opencode_db(path: Path, window: _Window, seen: set[str]):
    stats = window.stats
    _bump(stats, "files")
    try:
        con = _connect(path)
        tables = _tables(con)
    except sqlite3.Error:
        _bump(stats, "unreadable")
        return
    try:
        used = False
        v1 = {"session": {"id", "parent_id", "directory"},
              "message": {"id", "session_id", "data"},
              "part": {"id", "message_id", "data"}}
        if all(cols <= tables.get(t, set()) for t, cols in v1.items()):
            used = True
            yield from _opencode_v1(con, window, seen)
        v2 = {"session_v2": {"id", "parent_id", "directory"},
              "session_message": {"id", "session_id", "type", "data"}}
        if all(cols <= tables.get(t, set()) for t, cols in v2.items()):
            used = True
            yield from _opencode_v2(con, tables, window, seen)
        if not used:
            _bump(stats, "no_table")
    except sqlite3.Error:
        _bump(stats, "unreadable")
    finally:
        con.close()


def _opencode_v1(con: sqlite3.Connection, window: _Window, seen: set[str]):
    stats = window.stats
    sessions = {sid: (parent, directory)
                for sid, parent, directory in con.execute("SELECT id, parent_id, directory FROM session")}
    rows = con.execute("SELECT id, session_id, data FROM message ORDER BY session_id, id")
    for mid, sid, raw in rows:
        data = _json_value(raw)
        if not isinstance(data, dict) or data.get("role") != "user":
            continue
        parent, directory = sessions.get(sid, (None, None))
        if parent or sid not in sessions:
            _bump(stats, "subagent_skipped" if parent else "skipped")
            continue
        if mid in seen:
            continue
        when = _when(data.get("time"))
        if not window.accept(when):
            continue
        seen.add(mid)
        parts = [_json_value(r[0]) for r in con.execute(
            "SELECT data FROM part WHERE message_id = ? ORDER BY id", (mid,))]
        text = _clean(_opencode_parts(parts))
        if not text:
            _bump(stats, "skipped")
            continue
        _bump(stats, "messages")
        yield when, _abs_path(directory), text


def _opencode_v2(con: sqlite3.Connection, tables: dict, window: _Window, seen: set[str]):
    stats = window.stats
    sessions = {sid: (parent, directory) for sid, parent, directory in
                con.execute("SELECT id, parent_id, directory FROM session_v2")}
    has_time = "time_created" in tables["session_message"]
    query = ("SELECT id, session_id, data, " + ("time_created" if has_time else "NULL")
             + " FROM session_message WHERE type = 'user'")
    if "seq" in tables["session_message"]:
        query += " ORDER BY session_id, seq"
    for mid, sid, raw, created in con.execute(query):
        parent, directory = sessions.get(sid, (None, None))
        if parent or sid not in sessions:
            _bump(stats, "subagent_skipped" if parent else "skipped")
            continue
        if mid in seen:
            continue
        seen.add(mid)
        data = _json_value(raw)
        text = _clean(data.get("text")) if isinstance(data, dict) else ""
        if not text:
            _bump(stats, "skipped")
            continue
        when = _when(data.get("time")) or _when(created)
        if not window.accept(when):
            continue
        _bump(stats, "messages")
        yield when, _abs_path(directory), text


def _opencode_parts(parts) -> str:
    texts = []
    for part in parts:
        if not isinstance(part, dict) or part.get("type") != "text":
            continue
        if part.get("synthetic") or part.get("ignored"):
            continue
        if isinstance(part.get("text"), str):
            texts.append(part["text"])
    return "\n".join(texts)


def _opencode_legacy(storage: Path, window: _Window, seen: set[str]):
    stats = window.stats
    session_root = storage / "session"
    if not _safe_dir(session_root):
        return
    for project in _children(session_root, stats):
        if not project.is_dir(follow_symlinks=False):
            continue
        for entry in _children(Path(project.path), stats):
            if not (entry.is_file(follow_symlinks=False) and entry.name.endswith(".json")):
                continue
            _bump(stats, "files")
            session = _read_json(Path(entry.path), stats)
            if not isinstance(session, dict) or not isinstance(session.get("id"), str):
                continue
            if session.get("parentID"):
                _bump(stats, "subagent_skipped")
                continue
            yield from _opencode_legacy_session(storage, session, window, seen)


def _opencode_legacy_session(storage: Path, session: dict, window: _Window, seen: set[str]):
    stats = window.stats
    sid = session["id"]
    if not sid or re.search(r"[/\\:\x00]", sid) or sid in (".", ".."):
        return
    message_dir = storage / "message" / sid
    if not _safe_dir(message_dir.parent) or not _safe_dir(message_dir):
        return
    project = _abs_path(session.get("directory"))
    for entry in _children(message_dir, stats):
        if not (entry.is_file(follow_symlinks=False) and entry.name.endswith(".json")):
            continue
        _bump(stats, "files")
        message = _read_json(Path(entry.path), stats)
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        mid = message.get("id")
        if not isinstance(mid, str) or not mid or re.search(r"[/\\:\x00]", mid) or mid in (".", ".."):
            continue
        if mid in seen:
            continue
        seen.add(mid)
        parts = []
        part_dir = storage / "part" / mid
        if _safe_dir(part_dir.parent) and _safe_dir(part_dir):
            for part in _children(part_dir, stats):
                if part.is_file(follow_symlinks=False) and part.name.endswith(".json"):
                    parts.append(_read_json(Path(part.path), stats))
        text = _clean(_opencode_parts(parts))
        if not text:
            _bump(stats, "skipped")
            continue
        when = _when(message.get("time"))
        if not window.accept(when):
            continue
        _bump(stats, "messages")
        yield when, project, text
