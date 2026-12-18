"""Unify global client instruction files into one shared RULES.md via symlinks.

Every supported client (Claude Code, Codex, OpenCode) reads its own global
markdown file. During user-scope setup, ai-deck merges any existing non-empty
instruction files losslessly into `<memory>/RULES.md` (mode 0600) and links
each client's file directly to that single source of truth.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

MASTER_NAME = "RULES.md"
STARTER = (
    "# Shared Agent Rules\n\n"
    "Single source of truth for your local coding agents.\n"
    "Edit this file once; every linked client reads it directly.\n"
)


@dataclass
class RuleChange:
    client: str
    kind: str
    path: Path
    action: str
    detail: str = ""
    content: bytes | None = None
    target: Path | None = None
    backup: Path | None = None

    def report(self) -> dict:
        item = {"client": self.client, "kind": self.kind, "path": str(self.path), "action": self.action}
        if self.detail:
            item["detail"] = self.detail
        if self.backup:
            item["backup"] = str(self.backup)
        return item


@dataclass
class RulesPlan:
    master: Path
    changes: list[RuleChange] = field(default_factory=list)
    clients: list[str] = field(default_factory=list)
    merged_from: list[str] = field(default_factory=list)
    needs_dedupe: bool = False

    @property
    def blocked(self) -> bool:
        return any(change.action in {"error", "conflict"} for change in self.changes)

    def summary(self) -> dict:
        return {
            "master": str(self.master),
            "clients": list(self.clients),
            "merged_from": list(self.merged_from),
            "needs_dedupe": self.needs_dedupe,
        }


def client_rules_path(client: str, home: Path, env: dict) -> Path | None:
    """Global markdown instruction path for one client, or None if unsupported."""
    if client == "claude":
        base = Path(env["CLAUDE_CONFIG_DIR"]) if env.get("CLAUDE_CONFIG_DIR") else home / ".claude"
        return base / "CLAUDE.md"
    if client == "codex":
        base = Path(env.get("CODEX_HOME") or home / ".codex")
        return base / "AGENTS.md"
    if client == "opencode":
        base = Path(env.get("XDG_CONFIG_HOME") or home / ".config") / "opencode"
        return base / "AGENTS.md"
    return None


def _is_linked(path: Path, master: Path) -> bool:
    if not path.is_symlink():
        return False
    try:
        return path.resolve() == master.resolve()
    except OSError:
        return False


def _read_utf8(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _combine_rules(master_text: str | None, sources: list[tuple[str, str, str]]) -> tuple[str, list[str], bool]:
    """Combine existing client instruction bodies without dropping user rules.

    `sources` holds `(client, filename, text)` tuples with distinct non-empty bodies.
    Returns `(new_master_text, merged_client_names, needs_dedupe)`.
    """
    if master_text is not None:
        base = master_text
        base_norm = base.strip()
        added: list[tuple[str, str, str]] = []
        for client, filename, text in sources:
            norm = text.strip()
            if norm and norm != base_norm and norm not in base:
                added.append((client, filename, norm))
        if not added:
            return base, [], False
        chunks = [base.rstrip()] if base.rstrip() else []
        for client, filename, norm in added:
            chunks.append(f"## Imported from {client} ({filename})\n\n{norm}")
        merged = "\n\n".join(chunks) + "\n"
        return merged, [client for client, _, _ in added], bool(base_norm) or len(added) > 1

    if not sources:
        return STARTER, [], False
    if len(sources) == 1:
        client, _, text = sources[0]
        return text.rstrip() + "\n", [client], False

    parts = [
        "# Shared Agent Rules\n\n"
        "Combined from existing client instruction files by ai-deck.\n"
        "Edit this file once; every linked client reads it directly."
    ]
    for client, filename, text in sources:
        parts.append(f"## From {client} ({filename})\n\n{text.strip()}")
    return "\n\n".join(parts) + "\n", [client for client, _, _ in sources], True


def plan(clients: list[str], *, memory: Path, user_home: Path, env: dict) -> RulesPlan:
    """Compute a complete, side-effect-free plan to unify supported clients onto RULES.md."""
    master = memory.expanduser().resolve() / MASTER_NAME
    supported = [(c, path) for c in dict.fromkeys(clients)
                 if (path := client_rules_path(c, user_home, env)) is not None]
    result = RulesPlan(master=master, clients=[c for c, _ in supported])
    if not supported:
        return result

    master_text: str | None = None
    master_change = RuleChange("ai-deck", "rules", master, "unchanged")
    if master.is_symlink() or master.exists():
        if not master.is_file():
            master_change.action = "error"
            master_change.detail = "Expected RULES.md to be a regular file"
            result.changes.append(master_change)
            return result
        try:
            master_text = _read_utf8(master)
        except (OSError, UnicodeError) as error:
            master_change.action = "error"
            master_change.detail = f"Unreadable RULES.md: {error}"
            result.changes.append(master_change)
            return result

    distinct_sources: list[tuple[str, str, str]] = []
    seen_bodies: set[str] = set()
    link_changes: list[RuleChange] = []

    for client, path in supported:
        if _is_linked(path, master):
            link_changes.append(RuleChange(client, "rules", path, "unchanged", detail=f"symlink -> {master}"))
            continue
        if path.is_symlink():
            try:
                old_target = str(path.readlink())
            except OSError as error:
                link_changes.append(RuleChange(client, "rules", path, "error", detail=str(error)))
                continue
            if path.exists():
                if not path.is_file():
                    link_changes.append(RuleChange(client, "rules", path, "error",
                                                   detail="Expected a regular file or symlink"))
                    continue
                try:
                    text = _read_utf8(path)
                except (OSError, UnicodeError) as error:
                    link_changes.append(RuleChange(client, "rules", path, "error",
                                                   detail=f"Unreadable rules file: {error}"))
                    continue
                norm = text.strip()
                if norm and norm not in seen_bodies:
                    seen_bodies.add(norm)
                    distinct_sources.append((client, path.name, text))
            link_changes.append(RuleChange(
                client, "rules", path, "replace",
                detail=f"symlink -> {master} (was -> {old_target})", target=master,
            ))
            continue
        if path.exists():
            if not path.is_file():
                link_changes.append(RuleChange(client, "rules", path, "error",
                                               detail="Expected a regular file or symlink"))
                continue
            try:
                text = _read_utf8(path)
            except (OSError, UnicodeError) as error:
                link_changes.append(RuleChange(client, "rules", path, "error",
                                               detail=f"Unreadable rules file: {error}"))
                continue
            norm = text.strip()
            if norm and norm not in seen_bodies:
                seen_bodies.add(norm)
                distinct_sources.append((client, path.name, text))
            link_changes.append(RuleChange(
                client, "rules", path, "replace", detail=f"symlink -> {master}", target=master,
            ))
            continue
        link_changes.append(RuleChange(
            client, "rules", path, "create", detail=f"symlink -> {master}", target=master,
        ))

    if any(change.action == "error" for change in link_changes):
        result.changes = [master_change, *link_changes]
        return result

    new_text, merged_from, needs_dedupe = _combine_rules(master_text, distinct_sources)
    result.merged_from = merged_from
    result.needs_dedupe = needs_dedupe
    if master_text is None:
        master_change.action = "create"
        master_change.content = new_text.encode("utf-8")
        if merged_from:
            master_change.detail = "merged from " + ", ".join(merged_from)
    elif new_text != master_text:
        master_change.action = "update"
        master_change.content = new_text.encode("utf-8")
        master_change.detail = "appended from " + ", ".join(merged_from)
    result.changes = [master_change, *link_changes]
    return result


def _write_master(change: RuleChange, stamp: str, backup: bool) -> None:
    path = change.path
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = 0o600
    if path.exists():
        mode = path.stat().st_mode & 0o777
        if backup:
            change.backup = path.with_name(f"{path.name}.ai-deck-{stamp}.bak")
            shutil.copy2(path, change.backup)
    handle = tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False)
    try:
        with handle:
            handle.write(change.content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(handle.name, mode)
        os.replace(handle.name, path)
    except BaseException:
        Path(handle.name).unlink(missing_ok=True)
        raise


def _link_client(change: RuleChange, stamp: str, backup: bool) -> None:
    path = change.path
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        if backup:
            change.backup = path.with_name(f"{path.name}.ai-deck-{stamp}.symlink.bak")
            change.backup.write_text(str(path.readlink()) + "\n", encoding="utf-8")
            os.chmod(change.backup, 0o600)
        path.unlink()
    elif path.exists():
        if backup:
            change.backup = path.with_name(f"{path.name}.ai-deck-{stamp}.bak")
            shutil.copy2(path, change.backup)
        path.unlink()
    path.symlink_to(change.target)


def apply(rules_plan: RulesPlan, *, stamp: str | None = None, backup: bool = False) -> None:
    """Apply an unblocked rules plan: write RULES.md first, then link each client."""
    if rules_plan.blocked or not rules_plan.changes:
        return
    stamp = stamp or datetime.now().strftime("%Y%m%d%H%M%S")
    for change in rules_plan.changes:
        if change.content is not None and change.action in {"create", "update", "replace"}:
            _write_master(change, stamp, backup)
    for change in rules_plan.changes:
        if change.target is not None and change.action in {"create", "replace"}:
            _link_client(change, stamp, backup)


def agent_instructions(rules_plan: RulesPlan, env: dict, *, dry_run: bool, ok: bool) -> list[dict]:
    """Ask the installing AI to tidy merged rules when multiple distinct files were combined."""
    if not ok or dry_run or not rules_plan.needs_dedupe:
        return []
    turkish = any(env.get(key, "").lower().startswith("tr")
                  for key in ("LC_ALL", "LC_MESSAGES", "LANG") if env.get(key))
    sources = ", ".join(rules_plan.merged_from)
    message = (
        f"Farklı istemcilerdeki mevcut talimatlar ({sources}) tek dosyada birleştirildi: {rules_plan.master}. "
        "Dosyayı incele, yinelenen kuralları sadeleştir ve çelişen maddeleri tek net kurala indir; "
        "kullanıcının güvenlik sınırlarını ve kalıcı tercihlerini silme."
        if turkish else
        f"Existing instruction files from multiple clients ({sources}) were combined into one file: "
        f"{rules_plan.master}. Review it, remove duplicate rules and reconcile overlapping wording "
        "without dropping any user preference or safety boundary."
    )
    return [{
        "action": "deduplicate_rules",
        "path": str(rules_plan.master),
        "merged_from": list(rules_plan.merged_from),
        "message": message,
    }]


def status(clients: list[str], *, memory: Path, user_home: Path, env: dict) -> dict:
    """Report whether every supported client points directly to the shared RULES.md."""
    master = memory.expanduser().resolve() / MASTER_NAME
    master_exists = master.is_file()
    report = {}
    all_linked = master_exists
    for client in dict.fromkeys(clients):
        path = client_rules_path(client, user_home, env)
        if path is None:
            report[client] = {"supported": False, "state": "unsupported"}
            continue
        if _is_linked(path, master):
            state = "linked"
            detail = str(master)
        elif path.is_symlink():
            state = "foreign_symlink"
            detail = str(path.readlink())
            all_linked = False
        elif path.exists():
            state = "separate_file" if path.is_file() else "invalid"
            detail = ""
            all_linked = False
        else:
            state = "missing"
            detail = ""
            all_linked = False
        entry = {"supported": True, "path": str(path), "state": state}
        if detail:
            entry["target"] = detail
        report[client] = entry
    return {
        "ok": all_linked,
        "master": str(master),
        "master_exists": master_exists,
        "clients": report,
    }


def sync(clients: list[str], *, memory: Path, user_home: Path, env: dict,
         dry_run: bool = False, backup: bool = False) -> dict:
    """Standalone rules unification command."""
    planned = plan(clients, memory=memory, user_home=user_home, env=env)
    applied = not dry_run and not planned.blocked
    if applied:
        apply(planned, backup=backup)
    return {
        "dry_run": dry_run,
        "applied": applied,
        "ok": not planned.blocked,
        "rules": planned.summary(),
        "changes": [change.report() for change in planned.changes],
        "agent_instructions": agent_instructions(planned, env, dry_run=dry_run, ok=not planned.blocked),
    }
