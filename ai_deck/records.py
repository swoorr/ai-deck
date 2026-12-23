"""Validate proposals and derive the trust state at read time."""

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

MAX_BYTES = 32_768
TEXT = {"id", "title", "summary", "refresh_when"}
LISTS = {"tags", "aliases", "steps", "guards", "related"}
META = {"revision", "scope", "updated_at", "status", "evidence", "expires_at", "reason"}
# Present only on records an agent confirmed. Verified records without it were checked by a person.
OPTIONAL = {"verified_by"}
SECRET = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:gh[pousr]_|github_pat_|sk-)[\w-]{16,}"
    r"|\bAKIA[A-Z0-9]{16}\b|\bbearer\s+[\w./+=-]{8,}|://[^/\s:@]+:[^/\s]+@"
    r"|\b(?:api[_-]?key|access[_-]?token|password|passwd|secret|token|cookie)"
    r"""['"]?\s*[:=]\s*['"]?\S+"""
    # Turkish labels with their common endings: "şifre: x", "parolası = x".
    r"|\b(?:[sş]ifre|parola)(?:m|n|s[iı]|m[iı]z|n[iı]z|ler[iı]?|lar[iı]?)?"
    r"""['"]?\s*[:=]\s*['"]?\S+"""
    # Prose: the word followed by a token mixing letters and digits, except algorithm names.
    r"|\b(?:password|passwd|(?:[sş]ifre|parola)(?:m|n|s[iı]|m[iı]z|n[iı]z)?)\s+"
    r"(?:(?:olarak|[sş]u|is|was)\s+)?"
    r"""['"]?(?!(?:sha|md|aes|rsa|pbkdf|argon|utf|base)-?\d)(?=\S*\d)(?=\S*[^\W\d_])\S{6,}""",
    re.IGNORECASE,
)


def now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def check_id(key: str) -> str:
    if not isinstance(key, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", key) or len(key) > 80:
        raise ValueError("ID must be 1–80 lowercase letters, numbers or single hyphens")
    return key


def _text(value: str, field: str, skip_secrets: bool = False) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > 2000:
        raise ValueError(f"{field} must be non-empty text of at most 2000 characters")
    if skip_secrets and SECRET.search(value):
        raise ValueError(f"Possible secret in {field}. Remove it, or save without --skip-secrets.")


def has_secret(values) -> bool:
    """True when any text resembles a credential. Detection is a hint, not a guarantee."""
    return any(isinstance(value, str) and SECRET.search(value) for value in values)


def is_hint(record: dict) -> bool:
    """A candidate an agent may see as an unverified hint. Likely credentials need a person first."""
    return record["status"] == "candidate" and not has_secret(
        [*(record[field] for field in TEXT), *(value for field in LISTS for value in record[field])])


def proposal(data: dict, *, skip_secrets: bool = False) -> dict:
    """Check a proposal's shape. Credentials are stored as given unless `skip_secrets` is set."""
    if not isinstance(data, dict) or data.keys() - (TEXT | LISTS):
        raise ValueError("Use a proposal object with only the documented fields")
    for field in TEXT:
        _text(data.get(field), field, skip_secrets)
    key = check_id(data["id"])
    result = dict(data)
    for field in LISTS:
        values = result.setdefault(field, [])
        if not isinstance(values, list) or len(values) > 32:
            raise ValueError(f"{field} must be a list of at most 32 strings")
        for value in values:
            _text(value, field, skip_secrets)
            if field == "related" and check_id(value) == key:
                raise ValueError("A record cannot reference itself")
    return result


def validate(record: dict) -> None:
    if not isinstance(record, dict) or set(record) - OPTIONAL != TEXT | LISTS | META:
        raise ValueError("Invalid record fields")
    if "verified_by" in record and (record["verified_by"], record["status"]) != ("agent", "verified"):
        raise ValueError("Invalid verification source")
    proposal({k: record[k] for k in TEXT | LISTS})
    if type(record["revision"]) is not int or not 1 <= record["revision"] < 10**12:
        raise ValueError("Invalid revision")
    if record["revision"] == 1 and record["status"] != "candidate":
        raise ValueError("The first revision must be a candidate")
    scope = record["scope"]
    _text(scope, "scope")
    if scope != "global" and (not Path(scope).is_absolute() or ".." in Path(scope).parts):
        raise ValueError("Expected an absolute project path")
    updated = _timestamp(record["updated_at"])
    if updated > now() + timedelta(minutes=5):
        raise ValueError("Revision timestamp is in the future")
    evidence, expires, reason = record["evidence"], record["expires_at"], record["reason"]
    match record["status"]:
        case "verified" if reason is None:
            _text(evidence, "evidence")
            lifetime = _timestamp(expires) - updated
            if not timedelta(days=1) <= lifetime <= timedelta(days=3650):
                raise ValueError("Verification lifetime must be 1–3650 days")
        case "stale" if evidence is None and expires is None:
            _text(reason, "reason")
        case "candidate" if evidence is None and expires is None and reason is None:
            pass
        case _:
            raise ValueError("Invalid status or inconsistent evidence fields")
    if len(encode(record)) > MAX_BYTES:
        raise ValueError("Record exceeds 32 KiB")


def validate_transition(previous: dict, current: dict) -> None:
    if previous["scope"] != current["scope"]:
        raise ValueError("Workspace scope changed")
    if _timestamp(previous["updated_at"]) > _timestamp(current["updated_at"]):
        raise ValueError("Revision timestamps out of order")
    if current["status"] != "candidate" and any(
        current[field] != previous[field] for field in TEXT | LISTS
    ):
        raise ValueError("Changed content requires a new candidate revision")


def encode(record: dict) -> bytes:
    return (json.dumps(record, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def _timestamp(value: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Missing timestamp")
    try:
        result = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("Invalid timestamp") from None
    if result.tzinfo is None:
        raise ValueError("Timestamp requires a time zone")
    return result


def effective(record: dict, at: datetime) -> dict:
    if record["status"] == "verified" and _timestamp(record["expires_at"]) <= at:
        return {**record, "status": "stale", "reason": "Verification expired"}
    return record
