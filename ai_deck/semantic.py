"""Optional local embeddings via Ollama. No proxies, redirects or model downloads."""

import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import tempfile
import time

MODEL = "qwen3-embedding:0.6b"
_DIM = 1024
_BATCH = 12


def _local(path, deadline, payload=None):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    conn = http.client.HTTPConnection("127.0.0.1", 11434, timeout=min(remaining, 8))
    try:
        if payload is None:
            conn.request("GET", path)
        else:
            conn.request("POST", path, json.dumps(payload), {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError("Local model unavailable")
        return json.loads(response.read(2_000_000))
    finally:
        conn.close()


def _vector(values):
    if not isinstance(values, list) or len(values) != _DIM:
        raise ValueError("Invalid vector")
    norm = math.sqrt(sum(x * x for x in values))
    if not math.isfinite(norm) or norm <= 0:
        raise ValueError("Invalid vector")
    return [x / norm for x in values]


def _embed(inputs, deadline):
    response = _local("/api/embed", deadline, {"model": MODEL, "input": inputs})
    if len(response["embeddings"]) != len(inputs):
        raise ValueError("Unexpected embedding count")
    return [_vector(v) for v in response["embeddings"]]


def _load(path):
    try:
        if path.is_symlink() or path.stat().st_size > 32 * 1024 * 1024:
            return {}
        obj = json.loads(path.read_bytes())
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _save(path, values):
    # Only document fingerprints and vectors are persisted. Queries stay in memory.
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
            try:
                out.write(json.dumps(values, separators=(",", ":")).encode())
                out.flush()
                os.replace(out.name, path)
            finally:
                Path(out.name).unlink(missing_ok=True)
    except OSError:
        pass  # A read-only store can still use the in-memory result.


def _document(record):
    terms = " ".join([*record["aliases"], *record["tags"]])
    return f"{record['title'][:200]}\n{terms[:420]}\n{record['summary'][:320]}"


def local_scores(records: list[dict], query: str, cache: Path, *, timeout=8.0) -> dict[str, float]:
    """Only score verified, already scope-filtered data. Fall back on any local failure."""
    if not query.strip() or not any(r["status"] == "verified" for r in records):
        return {}
    deadline = time.monotonic() + timeout
    try:
        models = _local("/api/tags", deadline)["models"]
        digest = next(m["digest"] for m in models if m["name"] == MODEL)
        docs, keys = {}, {}
        for row in records:
            if row["status"] != "verified":
                continue
            doc = _document(row)
            key = hashlib.sha256((digest + "\0" + doc).encode()).hexdigest()
            keys[row["id"]] = key
            docs[key] = doc
        if not docs:
            return {}
        cached = _load(cache)
        vectors = {}
        for key in docs.keys() & cached.keys():
            try:
                vectors[key] = _vector(cached[key])
            except (ValueError, TypeError, OverflowError):
                continue
        missing = [key for key in docs if key not in vectors]
        for start in range(0, len(missing), _BATCH):
            batch = missing[start:start + _BATCH]
            result = _embed([docs[key] for key in batch], deadline)
            vectors.update(zip(batch, result))
        if missing:
            # Keep only the active set when the cache grows beyond a small-store budget.
            if len(cached) + len(missing) > 2048:
                cached = {}
            current = {key: [round(n, 6) for n in v] for key, v in vectors.items()}
            _save(cache, {**cached, **current})
        prompt = "Instruct: Retrieve the machine knowledge that answers the user request.\nQuery: "
        vector, = _embed([prompt + query[:1024]], deadline)
        return {rid: sum(a * b for a, b in zip(vector, vectors[k])) for rid, k in keys.items()}
    except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError,
            StopIteration, RecursionError, OverflowError):
        return {}
