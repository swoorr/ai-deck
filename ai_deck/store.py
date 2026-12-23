"""An append-only JSON store. A revision becomes visible in one filesystem operation."""

import json
import logging
import os
import tempfile
from collections.abc import Iterable
from datetime import timedelta
from pathlib import Path

from . import records
from .search import rank
from .semantic import local_scores

log = logging.getLogger("ai_deck")


def default_home() -> Path:
    if home := os.environ.get("AI_DECK_HOME"):
        return Path(home).expanduser().resolve()
    return Path.home() / ".local" / "share" / "ai-deck"


def _workspaces(project: Path | Iterable[Path]) -> list[Path]:
    return [project] if isinstance(project, Path) else list(project)


def visible(item: dict, project: Path | Iterable[Path]) -> bool:
    """Global records, and workspace records whose scope contains any given workspace."""
    return item["scope"] == "global" or any(
        path.is_relative_to(item["scope"]) for path in _workspaces(project))


class Store:
    def __init__(self, home: Path, *, semantic: bool = False, skip_secrets: bool = False):
        self.root = home / "records"
        self.semantic = semantic
        # Credentials are stored by default. This opt-in rejects likely ones on write.
        self.skip_secrets = skip_secrets
        # IDs left out of the last listing because their history failed validation.
        self.skipped: list[str] = []

    def _dir(self, key: str) -> Path:
        directory = self.root / records.check_id(key)
        if self.root.is_symlink() or directory.is_symlink():
            raise ValueError("Refusing a symlink in the memory store")
        return directory

    def _versions(self, key: str) -> list[Path]:
        return sorted(self._dir(key).glob("*.json"))

    @staticmethod
    def _read(path: Path) -> dict:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > records.MAX_BYTES:
            raise ValueError(f"Unsafe record file for {path.parent.name}")
        try:
            data = json.loads(path.read_bytes())
            records.validate(data)
        except (UnicodeError, json.JSONDecodeError, RecursionError):
            raise ValueError("Invalid record encoding or JSON") from None
        if data["id"] != path.parent.name or path.name != f"{data['revision']:012d}.json":
            raise ValueError("Revision does not match its filename")
        return data

    def exists(self, key: str) -> bool:
        return bool(self._versions(key))

    def get(self, key: str) -> dict:
        return records.effective(self.history(key)[-1], records.now())

    def history(self, key: str) -> list[dict]:
        versions = self._versions(key)
        if not versions:
            raise ValueError(f"No record with ID {key}")
        history, errors = self._inspect(versions)
        if errors:
            raise ValueError(f"Inconsistent history for {key}. Run ai-deck check.")
        return history

    def _inspect(self, versions: list[Path]) -> tuple[list[dict], list[dict]]:
        history, errors = [], []
        expected = 1
        for path in versions:
            try:
                current = self._read(path)
                number = current["revision"]
                if number != expected:
                    errors.append({"file": str(path.relative_to(self.root)), "error": "Revision gap"})
                elif history and history[-1]["revision"] == number - 1:
                    records.validate_transition(history[-1], current)
                expected = number + 1
                history.append(current)
            except (OSError, ValueError, OverflowError):
                # Parser exceptions can contain raw text. Only report relative filenames.
                errors.append({"file": str(path.relative_to(self.root)), "error": "Invalid revision"})
                expected += 1
        return history, errors

    def _append(self, data: dict, expected: int, previous: dict | None = None) -> dict:
        if type(expected) is not int or expected < 0:
            raise ValueError("Expected revision must be a non-negative integer")
        item = {**data, "revision": expected + 1}
        records.validate(item)
        if previous is not None:
            records.validate_transition(previous, item)
        elif self._versions(item["id"]):
            raise ValueError("ID already exists. Read the latest record and retry.")
        directory = self._dir(item["id"])
        self.root.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
        self.root.mkdir(mode=0o700, exist_ok=True)
        directory.mkdir(mode=0o700, exist_ok=True)
        target = directory / f"{item['revision']:012d}.json"
        # The temp file is private, on the same volume, and invisible to readers.
        # Two writers with the same parent revision cannot both publish the link.
        with tempfile.NamedTemporaryFile(dir=directory) as handle:
            handle.write(records.encode(item))
            handle.flush()
            os.fsync(handle.fileno())
            try:
                os.link(handle.name, target)
            except FileExistsError:
                raise ValueError("Revision conflict. Read the latest record and retry.") from None
        return item

    def propose(self, data: dict, project: Path | None, expected: int = 0) -> dict:
        item = records.proposal(data, skip_secrets=self.skip_secrets)
        scope = str(project.resolve()) if project else "global"
        old = None
        if expected:
            old = self.get(item["id"])
            if old["revision"] != expected or old["scope"] != scope:
                raise ValueError("Revision or scope mismatch. Check the current record.")
        return self._append({
            **item, "scope": scope, "updated_at": records.now().isoformat(),
            "status": "candidate", "evidence": None, "expires_at": None, "reason": None,
        }, expected, old)

    def review(self, key: str, expected: int, *, evidence: str | None = None,
               reason: str | None = None, days: int = 90, by_agent: bool = False) -> dict:
        current = self.get(key)
        source = current.pop("verified_by", None)
        if by_agent and current["status"] != "candidate" and source != "agent":
            raise ValueError("Agents can only review candidates and records an agent confirmed")
        if current["revision"] != expected:
            raise ValueError("Revision conflict. Review the latest record and retry.")
        if (evidence is None) == (reason is None):
            raise ValueError("Provide evidence to verify or a reason to mark stale")
        if type(days) is not int or not 1 <= days <= 3650:
            raise ValueError("Verification lifetime must be 1–3650 days")
        if self.skip_secrets and records.has_secret([evidence, reason]):
            raise ValueError("Possible secret in the review. Remove it, or omit --skip-secrets.")
        timestamp = records.now()
        return self._append({
            **current, "updated_at": timestamp.isoformat(), "reason": reason,
            "status": "verified" if evidence is not None else "stale",
            "evidence": evidence,
            "expires_at": (timestamp + timedelta(days=days)).isoformat() if evidence else None,
            **({"verified_by": "agent"} if by_agent and evidence is not None else {}),
        }, expected, current)

    def _keys(self):
        if self.root.is_symlink():
            raise ValueError("Refusing a symlink in the memory store")
        if self.root.exists():
            for directory in sorted(self.root.iterdir()):
                if directory.is_dir():
                    yield directory.name

    def list_visible(self, project: Path | Iterable[Path], *,
                     include_all: bool = False, hints: bool = False) -> list[dict]:
        """Current records visible from the workspaces. One damaged record never hides the rest.

        Verified records only, unless `hints` adds candidates or `include_all` adds everything.
        A record whose history fails validation is left out, logged as a warning
        and listed in `self.skipped`. Only `check` reports the failure in detail.
        """
        projects = [path.resolve() for path in _workspaces(project)]
        found, skipped = [], []
        for key in self._keys():
            try:
                if not self._versions(key):
                    continue
                record = self.get(key)
            except (OSError, ValueError, OverflowError, RecursionError):
                skipped.append(key)
                continue
            if visible(record, projects) and (include_all or record["status"] == "verified"
                                              or hints and records.is_hint(record)):
                found.append(record)
        self.skipped = skipped
        if skipped:
            log.warning("Skipped %d inconsistent record(s): %s. Run ai-deck check.",
                        len(skipped), ", ".join(skipped[:10]))
        return found

    def search(self, query: str, project: Path | Iterable[Path], *, include_all: bool = False,
               hints: bool = False, limit: int = 5) -> list[dict]:
        if not 1 <= limit <= 50:
            raise ValueError("Limit must be 1–50")
        candidates = self.list_visible(project, include_all=include_all, hints=hints)
        scores = {}
        if self.semantic and not records.SECRET.search(query):
            scores = local_scores(candidates, query, self.root.parent / ".vectors-v1.json")
        return rank(candidates, query, limit=limit, similarities=scores)

    def check(self) -> dict:
        if self.root.is_symlink():
            raise ValueError("Refusing a symlink in the memory store")
        latest, errors = {}, []
        count = 0
        for directory in sorted(self.root.iterdir()) if self.root.exists() else ():
            key = directory.name
            try:
                if directory.is_symlink() or not directory.is_dir():
                    raise ValueError("Expected a record directory")
                versions = self._versions(key)
            except (OSError, ValueError):
                errors.append({"file": key, "error": "Invalid record directory"})
                continue
            count += len(versions)
            history, issues = self._inspect(versions)
            errors.extend(issues)
            if history and not issues:
                latest[key] = history[-1]
        missing = [
            [key, target] for key, item in latest.items()
            for target in sorted(set(item["related"]) - latest.keys())
        ]
        result = {"records": len(latest), "revisions": count, "unresolved_links": missing}
        if errors:
            result["errors"] = errors
        return result
