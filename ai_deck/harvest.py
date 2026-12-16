"""Draft candidate records from files the user names. Nothing here verifies a record.

Harvest runs once, on request, over explicit paths. It reads Markdown or text
notes and JSONL agent transcripts and keeps only short rule sentences and step
lists. Drafts that contain credentials are kept by default, as the user asked
for; `skip_secrets` drops them instead. Drafts that look like personal data
(an email address or phone number) are always dropped rather than redacted.
Source paths and raw transcripts are never stored. Saved drafts start as
candidates and wait for a human review.
"""

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import records
from .search import _words

TEXT = {".md", ".markdown", ".txt", ".log", ".rst"}
JSONL = {".jsonl", ".ndjson"}
SKIP_DIRS = {".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__", ".ai-deck"}
MAX_TEXT_BYTES = 4 * 1024 * 1024
MAX_LINE_BYTES = 1024 * 1024
MAX_FILES = 2000
REFRESH = "Re-check when the tools, paths or environment this describes change."

# Personal data is discarded rather than redacted: partial redaction can still leak
# context. The domain must end in letters, so `user@10.0.0.5` style hosts stay.
PRIVATE = re.compile(
    r"[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}\b"
    r"|(?<![\w:-])\+?\d(?:[ ()-]?\d){9,}(?![\w:-])"
)
# Token-shaped strings count as credentials, alongside `records.SECRET`.
TOKEN = re.compile(
    r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*"
    r"|\b(?=[\w-]*\d)(?=[\w-]*[A-Za-z])[\w-]{32,}\b"
)
# Matched on folded words, so Turkish letters appear without diacritics.
RULE = re.compile(
    r"\b(?:always|never|must|make sure|remember to|from now on|every time|each time|whenever"
    r"|do not|don t|dont|avoid|prefer|instead of|should"
    r"|her zaman|asla|hicbir zaman|mutlaka|unutma|bundan sonra|her seferinde|kesinlikle"
    r"|tercih et\w*|yerine|dikkat et\w*|gerek\w*|\w+m[ae]li(?:yim|yiz|sin|siniz|dir|lar|ler)?"
    r"|yapma|etme|silme|kullanma|gonderme|calistirma|dokunma)\b"
)
GUARD = re.compile(
    r"\b(?:never|do not|don t|dont|avoid|without|approval|confirm\w*"
    r"|asla|onay\w*|izin\w*|yapma|etme|silme|kullanma|gonderme|calistirma|dokunma)\b"
)
LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d{1,3}[.)])\s+(?:\[[ xX]\]\s+)?(.+?)\s*$")
HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
FENCE = re.compile(r"^\s*(```|~~~)")
WRAPPED = re.compile(r"<([a-z][\w-]*)\b[^>]*>.*?</\1>", re.DOTALL | re.IGNORECASE)
SENTENCE = re.compile(r"(?<=[.!?])\s+")
# Lead-ins ignored when matching repeats, so a restated rule counts as seen again.
LEAD = re.compile(r"^(?:(?:please|lutfen|from now on|bundan sonra|remember to|remember|unutma|note)\s+)+")


@dataclass
class Draft:
    kind: str
    proposal: dict
    sources: list[str] = field(default_factory=list)
    seen: int = 1
    secret: bool = False


@dataclass
class Report:
    files: int = 0
    messages: int = 0
    skipped: dict = field(default_factory=lambda: {
        "secret": 0, "private": 0, "invalid": 0, "unreadable": 0})


def _fold(text: str) -> str:
    return " ".join(_words(text))


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:limit - 1].rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:") + "…"


def _plain(text: str) -> str:
    return re.sub(r"[*_`]{1,3}([^*_`]+)[*_`]{1,3}", r"\1", text).strip()


def walk(paths: list[Path]):
    """Yield readable files below the named paths without following links."""
    count = 0
    for root in paths:
        root = root.expanduser()
        if not root.exists():
            raise ValueError(f"No such file or directory: {root}")
        if root.is_file():
            count += 1
            yield root
            continue
        for path in sorted(root.rglob("*")):
            parts = path.relative_to(root).parts
            if any(part in SKIP_DIRS or part.startswith(".") for part in parts):
                continue
            if path.is_symlink() or not path.is_file():
                continue
            if path.suffix.lower() not in TEXT | JSONL:
                continue
            count += 1
            if count > MAX_FILES:
                raise ValueError(f"More than {MAX_FILES} files. Name a narrower path.")
            yield path


def _content(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [item["text"] for item in value if isinstance(item, dict)
                and item.get("type") in {"text", "input_text", "output_text"}
                and isinstance(item.get("text"), str)]
    return []


def messages(entry: object) -> list[tuple[str, str]]:
    """Role and text pairs from Claude Code, Codex or generic chat JSONL entries."""
    if not isinstance(entry, dict) or entry.get("isMeta") or entry.get("isSidechain"):
        return []
    payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else None
    if payload and payload.get("type") in {"user_message", "agent_message"}:
        role = "user" if payload["type"] == "user_message" else "assistant"
        return [(role, text) for text in _content(payload.get("message"))]
    if isinstance(entry.get("message"), dict):
        message = entry["message"]
    elif payload and payload.get("type") == "message":
        message = payload
    else:
        message = entry
    role = message.get("role")
    if role not in {"user", "assistant"}:
        return []
    return [(role, text) for text in _content(message.get("content", message.get("text")))]


def segments(path: Path, roles: set[str], report: Report):
    """Yield text blocks from one file. Exact repeats within a file count once."""
    suffix = path.suffix.lower()
    seen = set()
    try:
        with path.open("rb") as stream:
            head = stream.read(1)
            stream.seek(0)
            transcript = suffix in JSONL or (suffix not in TEXT and head == b"{")
            if transcript:
                blocks = _jsonl(stream, roles)
            else:
                raw = stream.read(MAX_TEXT_BYTES + 1)
                if len(raw) > MAX_TEXT_BYTES:
                    raise ValueError("File too large")
                blocks = [raw.decode("utf-8")]
            report.files += 1
            for block in blocks:
                block = WRAPPED.sub("", block).strip()
                if not block or transcript and block.startswith(("# AGENTS.md instructions", "<")):
                    continue
                digest = hashlib.sha256(block.encode()).digest()
                if digest not in seen:
                    seen.add(digest)
                    yield block
    except (OSError, UnicodeError, ValueError):
        report.skipped["unreadable"] += 1


def _jsonl(stream, roles: set[str]):
    for line in stream:
        if len(line) > MAX_LINE_BYTES or not line.strip():
            continue
        try:
            entry = json.loads(line)
        except (UnicodeError, json.JSONDecodeError, RecursionError):
            continue
        for role, text in messages(entry):
            if role in roles:
                yield text


def extract(text: str, source: str) -> list[Draft]:
    """Rule sentences and step lists from one block of Markdown or plain text."""
    drafts = []
    heading, intro, items = None, None, []

    def rule(sentence: str):
        sentence = _plain(sentence)
        if 15 <= len(sentence) <= 300 and RULE.search(_fold(sentence)):
            drafts.append(Draft("rule", {
                "title": _clip(sentence, 100), "summary": sentence,
                "guards": [sentence], "tags": ["harvested", "rule"],
            }, [source]))

    def flush():
        if len(items) >= 2:
            guards = [item for item in items if GUARD.search(_fold(item))]
            steps = [item for item in items if item not in guards] or guards
            title = heading or intro or f"Procedure from {source}"
            drafts.append(Draft("procedure", {
                "title": _clip(title.rstrip(":"), 120),
                "summary": _clip(intro or f"{len(steps)} steps harvested from {source}.", 500),
                "steps": [_clip(step, 2000) for step in steps[:32]],
                "guards": [_clip(guard, 2000) for guard in guards[:32] if guard not in steps],
                "tags": ["harvested", "procedure"],
            }, [source]))
        else:
            for item in items:
                rule(item)

    in_code = False
    for line in text.splitlines():
        if FENCE.match(line):
            in_code = not in_code
            continue
        if in_code or not line.strip():
            continue
        if match := HEADING.match(line):
            flush()
            heading, intro, items = _plain(match.group(1)), None, []
        elif match := LIST_ITEM.match(line):
            items.append(_plain(match.group(1)))
        else:
            if intro is None and not items:
                intro = _plain(line)
            for sentence in SENTENCE.split(line.strip()):
                rule(sentence)
    flush()
    return drafts


def is_secret(values) -> bool:
    return records.has_secret(values) or any(TOKEN.search(value) for value in values)


def _key(proposal: dict) -> str:
    """Drafts merge only when every field an agent acts on matches after folding.

    Title, summary, steps, guards and the review trigger all count, so two notes
    that share a title and steps but differ in a condition stay separate drafts.
    Lead-ins such as "from now on" are ignored, so restated rules still merge.
    """
    def norm(value: str) -> str:
        return LEAD.sub("", _fold(value))

    parts = [norm(proposal["title"]), norm(proposal["summary"]),
             norm(proposal.get("refresh_when", REFRESH))]
    parts += ["s:" + norm(step) for step in proposal.get("steps", [])]
    parts += ["g:" + norm(guard) for guard in proposal.get("guards", [])]
    return "\x1f".join(parts)


def _finish(draft: Draft, report: Report, skip_secrets: bool = False) -> dict | None:
    proposal = {"refresh_when": REFRESH, **draft.proposal}
    values = [proposal["title"], proposal["summary"], *proposal.get("steps", []),
              *proposal.get("guards", []), proposal["refresh_when"]]
    draft.secret = is_secret(values)
    if draft.secret and skip_secrets:
        report.skipped["secret"] += 1
        return None
    if any(PRIVATE.search(value) for value in values):
        report.skipped["private"] += 1
        return None
    slug = ""
    for word in (word for word in _words(proposal["title"]) if word.isascii()):
        if len(longer := f"{slug}-{word}" if slug else word) > 60:
            break
        slug = longer
    digest = hashlib.sha256(proposal["title"].encode()).hexdigest()[:8]
    proposal["id"] = slug or f"harvested-{digest}"
    try:
        checked = records.proposal(proposal)
    except ValueError:
        report.skipped["invalid"] += 1
        return None
    order = ("id", "title", "summary", "aliases", "tags", "steps", "guards", "refresh_when", "related")
    return {key: checked[key] for key in order}


def harvest(paths: list[Path], *, roles: set[str], limit: int = 20,
            skip_secrets: bool = False) -> tuple[list[Draft], Report]:
    if not 1 <= limit <= 200:
        raise ValueError("Limit must be 1–200")
    if not paths:
        raise ValueError("Name at least one file or directory")
    report = Report()
    merged: dict[str, Draft] = {}
    for path in walk(paths):
        for block in segments(path, roles, report):
            report.messages += 1
            for draft in extract(block, path.name):
                key = _key(draft.proposal)
                if key in merged:
                    known = merged[key]
                    known.seen += 1
                    if path.name not in known.sources:
                        known.sources.append(path.name)
                else:
                    merged[key] = draft
    ranked = sorted(merged.values(), key=lambda d: (-d.seen, d.kind != "procedure"))
    results, ids = [], set()
    for draft in ranked:
        proposal = _finish(draft, report, skip_secrets)
        if proposal is None:
            continue
        base, number = proposal["id"], 2
        while proposal["id"] in ids:
            proposal["id"] = f"{base[:76]}-{number}"
            number += 1
        ids.add(proposal["id"])
        draft.proposal = proposal
        results.append(draft)
        if len(results) == limit:
            break
    return results, report


def run(store, paths: list[Path], project: Path | None, *, dry_run: bool, limit: int,
        include_assistant: bool = False, skip_secrets: bool | None = None) -> dict:
    roles = {"user", "assistant"} if include_assistant else {"user"}
    if skip_secrets is None:
        skip_secrets = getattr(store, "skip_secrets", False)
    drafts, report = harvest(paths, roles=roles, limit=limit, skip_secrets=skip_secrets)
    candidates = []
    for draft in drafts:
        if store.exists(draft.proposal["id"]):
            status = "exists"
        elif dry_run:
            status = "preview"
        else:
            store.propose(draft.proposal, project)
            status = "saved"
        candidate = {"status": status, "kind": draft.kind, "seen": draft.seen,
                     "sources": sorted(draft.sources)[:5], "proposal": draft.proposal}
        if draft.secret:
            candidate["contains_secret"] = True
        candidates.append(candidate)
    return {
        "dry_run": dry_run, "scope": str(project.resolve()) if project else "global",
        "files": report.files, "messages": report.messages, "skipped": report.skipped,
        "candidates": candidates,
    }
