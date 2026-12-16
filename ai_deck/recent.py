"""Draft candidates from the last 90 days of one client's typed user messages.

Messages are filtered on this machine first: sensitive text (credentials,
personal contact data, common Turkish password phrasing), injected harness
text and oversized pastes never reach a model or the output. The remaining
short messages are de-duplicated and sent in batches of at most 12 to the
local model, or, with `engine='agent'`, handed one batch at a time to the
calling agent. Items become candidate records; nothing is verified here.

Only hashes are kept between runs, in a private state file, so a message
already handled is not sent again. Each hash keeps the message day and is
dropped once that day leaves the window, so the file stays bounded without
ever forgetting a message the reader can still return. Source paths and raw text are never stored.
"""

import hashlib
import json
import os
import re
import tempfile
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from . import harvest, harvest_model, records

CLIENTS = ("claude", "codex", "cursor", "opencode")
ENGINES = ("local", "agent")
AGENT_PROFILE = {"effort": "medium", "mode": "fast"}
WINDOW = timedelta(days=90)
BATCH = harvest_model.MAX_TEXTS
MAX_CHARS = harvest_model.MAX_TEXT_CHARS
STATE_DIR = "recent"
STATE_FILE = "state.json"

# Turkish phrasing a credential often hides behind, plus pasted harness text.
TR_SECRET = re.compile(
    r"\b(?:(?:parola|[sş]ifre)(?:m|miz|si|sı)?|kullan[iı]c[iı] ad[iı]m?"
    r"|password|passphrase|passwd|api[ _-]?key|access[ _-]?token)\b\s*(?:[:=]|\b(?:is|şu|su)\b)?\s*\S+",
    re.IGNORECASE)
INJECTED = re.compile(
    r"\A\s*(?:<[A-Za-z_][\w.-]*[\s>]|\[(?:T3 Code|Request interrupted|Image #?\d)|# AGENTS\.md"
    r"|Caveat: The messages below|This session is being continued|Delegated task node:"
    r"|Context handoff|\[Historical user)"
    r"|<(?:system-reminder|command-name|environment_context|user_instructions)[\s>]",
    re.IGNORECASE)


def _reader(client: str):
    if client in ("claude", "codex"):
        from . import chatlogs
        return chatlogs.read
    from . import other_chatlogs
    return other_chatlogs.read


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:32]


def _skip(text: str) -> str | None:
    """The reason a message stays local, or None when it may be sent."""
    if len(text) > MAX_CHARS or text.count("\n") > 40:
        return "oversized"
    if INJECTED.search(text):
        return "injected"
    if harvest.PRIVATE.search(text):
        return "private"
    if harvest.is_secret([text]) or TR_SECRET.search(text):
        return "secret"
    return None


# ---- state ------------------------------------------------------------------

def _state_path(store) -> Path:
    return Path(store.root).parent / STATE_DIR / STATE_FILE


def _load(path: Path) -> dict[str, str]:
    """Handled message hashes mapped to the message day (YYYY-MM-DD)."""
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("State path must not be a link")
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    done = data.get("done") if isinstance(data, dict) else None
    if not isinstance(done, dict):
        return {}
    return {h: d for h, d in done.items() if isinstance(h, str) and re.fullmatch(r"[0-9a-f]{32}", h)
            and isinstance(d, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d)}


def _save(path: Path, done: dict[str, str], now: datetime) -> None:
    oldest = (now - WINDOW - timedelta(days=1)).date().isoformat()
    kept = {h: d for h, d in done.items() if d >= oldest}
    directory = path.parent
    if directory.is_symlink() or path.is_symlink():
        raise ValueError("State path must not be a link")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    with tempfile.NamedTemporaryFile("w", dir=directory, prefix=".state-", suffix=".tmp",
                                     delete=False, encoding="utf-8") as handle:
        tmp = Path(handle.name)
        try:
            os.chmod(tmp, 0o600)
            json.dump({"version": 2, "done": kept}, handle)
        except BaseException:
            handle.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


# ---- collection -------------------------------------------------------------

def _pending(client, home, env, project, now, done: set[str], counts: dict) -> list[dict]:
    """Filtered, de-duplicated messages not yet handled, oldest first."""
    since = now - WINDOW
    stats: dict = {}
    root = project.resolve() if project else None
    seen, items = set(), []
    for when, cwd, text in _reader(client)(client, home=home, env=env, since=since, until=now, stats=stats):
        counts["read"] += 1
        if not isinstance(when, datetime) or when.utcoffset() is None or not since <= when <= now:
            counts["out_of_range"] += 1
            continue
        text = text.strip() if isinstance(text, str) else ""
        if not text:
            continue
        if reason := _skip(text):
            counts[reason] += 1
            continue
        try:
            where = Path(cwd).resolve() if cwd and Path(cwd).is_absolute() else None
        except (ValueError, RuntimeError, OSError):
            counts["invalid_project"] += 1
            continue
        if root is not None and (where is None or not where.is_relative_to(root)):
            counts["other_project"] += 1
            continue
        key = _digest(str(where or ""), " ".join(text.split()))  # case and punctuation kept
        if key in seen:
            counts["duplicate"] += 1
            continue
        seen.add(key)
        if key in done:
            counts["already_handled"] += 1
            continue
        items.append({"when": when, "cwd": where, "text": text, "hash": key,
                      "day": when.astimezone(now.tzinfo).date().isoformat()})
    items.sort(key=lambda item: (item["when"], item["hash"]))
    counts["eligible"] = len(items)
    counts["reader"] = {k: v for k, v in stats.items() if isinstance(v, int)}
    return items


def _batch_id(client: str, project: Path | None, batch: list[dict]) -> str:
    return _digest(client, str(project.resolve()) if project else "auto", *(item["hash"] for item in batch))


def _slug(title: str) -> str:
    slug = ""
    for word in (w for w in harvest._fold(title).split() if w.isascii() and w.isalnum()):
        if len(longer := f"{slug}-{word}" if slug else word) > 60:
            break
        slug = longer
    return slug or "recent"


def _apply(store, batch: list[dict], items: list[dict], project, counts: dict, saved: list[str]) -> None:
    for item in items:
        source = batch[item["index"]]
        if project is not None:
            scope = project.resolve()          # pinned: never raised to global
        elif item["scope"] == "project":
            if source["cwd"] is None:
                counts["no_project"] += 1
                continue
            scope = source["cwd"]
        else:
            scope = None
        proposal = {key: " ".join(str(item[key]).split()) for key in ("title", "summary", "refresh_when")}
        values = list(proposal.values())
        if harvest.is_secret(values) or TR_SECRET.search(" ".join(values)) or any(
                harvest.PRIVATE.search(v) for v in values):
            counts["secret_output"] += 1
            continue
        digest = _digest(str(scope or "global"), proposal["title"], proposal["summary"],
                         proposal["refresh_when"])[:12]
        proposal["id"] = f"{_slug(proposal['title'])}-{digest}"
        if store.exists(proposal["id"]):
            counts["exists"] += 1
            continue
        try:
            store.propose(proposal, scope)
        except ValueError:
            counts["invalid"] += 1
            continue
        saved.append(proposal["id"])


def _code(error: Exception) -> str:
    code = error.args[0] if error.args else ""
    return code if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,32}", code) else "model_error"


def _strict(raw: object, size: int) -> list[dict]:
    """Validated items, or ModelError('bad_items') when any item was dropped."""
    items = harvest_model.validate({"items": raw}, size)
    if not isinstance(raw, list) or len(items) != len(raw):
        raise harvest_model.ModelError("bad_items")
    return items


def _offer(client: str, project: Path | None, batch: list[dict], remaining: int) -> dict:
    return {"batch_id": _batch_id(client, project, batch), "messages": [item["text"] for item in batch],
            "size": len(batch), "remaining": remaining, "prompt": harvest_model.PROMPT,
            "requested_profile": dict(AGENT_PROFILE),
            "reply": 'Add "batch_id" to the JSON result. Pass it on stdin to the same harvest '
                     'command with --decisions - and the same client, home and project.'}


# ---- entry point ------------------------------------------------------------

def run(store, client: str, *, home: Path, env: dict, project: Path | None = None,
        dry_run: bool = False, engine: str = "local", decisions: dict | None = None,
        now: datetime | None = None) -> dict:
    if client not in CLIENTS:
        raise ValueError(f"Client must be one of: {', '.join(CLIENTS)}")
    if engine not in ENGINES:
        raise ValueError("Engine must be 'local' or 'agent'")
    if decisions is not None and (engine != "agent" or dry_run):
        raise ValueError("Decisions are accepted only with engine='agent'")
    now = records.now() if now is None else now
    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    project = Path(project) if project is not None else None

    counts: Counter = Counter()
    path = _state_path(store)
    done = _load(path)
    pending = _pending(client, Path(home), env, project, now, set(done), counts)
    reader = counts.pop("reader")
    saved: list[str] = []

    def result(**extra) -> dict:
        return {"ok": True, "client": client, "engine": engine, "dry_run": dry_run,
                "scope": str(project.resolve()) if project else "auto",
                "window_days": WINDOW.days, "counts": dict(counts), "reader": reader,
                "saved": saved, **extra}

    if dry_run:
        return result(done=not pending, batches=-(-len(pending) // BATCH))

    if engine == "agent":
        if decisions is not None:
            if (not isinstance(decisions, dict) or set(decisions) != {"batch_id", "items"}
                    or not pending or decisions["batch_id"] != _batch_id(client, project, pending[:BATCH])):
                return {**result(), "ok": False, "error": "stale_batch", "done": not pending}
            batch = pending[:BATCH]
            try:
                items = _strict(decisions["items"], len(batch))
            except harvest_model.ModelError as error:
                return {**result(), "ok": False, "error": _code(error), "done": False}
            _apply(store, batch, items, project, counts, saved)
            done.update((item["hash"], item["day"]) for item in batch)
            _save(path, done, now)
            counts["batches"] += 1
            pending = pending[BATCH:]
        if not pending:
            return result(done=True)
        return result(done=False, batch=_offer(client, project, pending[:BATCH], max(0, len(pending) - BATCH)))

    if not pending:
        return result(done=True)
    try:
        model = harvest_model.choose()
    except harvest_model.ModelError:
        return {**result(), "ok": False, "blocked": "no_local_model", "done": False}
    for start in range(0, len(pending), BATCH):
        batch = pending[start:start + BATCH]
        try:
            items = harvest_model.infer(model, [item["text"] for item in batch])
        except harvest_model.ModelError as error:
            return {**result(), "ok": False, "error": _code(error), "done": False}
        _apply(store, batch, items, project, counts, saved)
        done.update((item["hash"], item["day"]) for item in batch)
        _save(path, done, now)
        counts["batches"] += 1
    return result(done=True)
