"""Field-aware lexical ranking with optional local semantic scores."""

import re
import statistics
import unicodedata


_STATUS = {"verified": 0, "candidate": 1, "stale": 2}


def _words(text: str) -> tuple[str, ...]:
    folded = unicodedata.normalize("NFKD", text.casefold()).replace("ı", "i")
    plain = "".join(c for c in folded if not unicodedata.combining(c))
    return tuple(re.findall(r"[^\W_]+", plain))


def _score(record: dict, phrase: tuple[str, ...]) -> tuple[float, int]:
    weights = {}
    exact = False
    for weight, values in (
        (8, [record["title"], *record["aliases"]]),
        (7, record["tags"]),
        (6, [record["id"]]),
        (2, [record["summary"]]),
        (1, record.get("extra", [])),
    ):
        for value in values:
            words = _words(value)
            if weight >= 6 and words == phrase:
                exact = True
            for word in words:
                weights.setdefault(word, weight)

    terms = set(phrase)
    hits = []
    for term in terms:
        if term in weights:
            hits.append(weights[term])
        elif len(term) >= 4 and term.isalpha():
            # Either the query or the stored term may carry an inflection.
            prefix = max((w for word, w in weights.items() if len(word) >= 4 and
                          (word.startswith(term) or term.startswith(word))), default=0)
            if prefix:
                hits.append(prefix / 2)

    if not hits:
        return 0.0, 0
    coverage = len(hits) / len(terms)
    # A couple of incidental words in a summary can swamp a natural-language query.
    if len(terms) > 1 and max(hits) < 6 and (len(hits) == 1 or coverage < 0.5):
        return 0.0, 0
    strength = sum(hits) / (8 * len(terms))
    return 0.42 * coverage + 0.38 * strength + 0.85 * exact, len(hits)


def matches(records: list[dict], query: str, similarities: dict[str, float] | None = None):
    """Yield (record, score, reasons). Keep weak vector neighbors out of results."""
    phrase = _words(query)
    if not phrase:
        return
    similarities = similarities or {}
    cutoff = 1.0
    if similarities:
        values = list(similarities.values())
        baseline = statistics.median(values) + 0.06 if len(values) >= 5 else 0
        cutoff = max(0.38, baseline, max(values) - 0.07)
    for record in records:
        score, hits = _score(record, phrase)
        reasons = [f"terms:{hits}/{len(set(phrase))}"] if hits else []
        similarity = similarities.get(record["id"], -1)
        if similarity >= cutoff:
            score += min(0.55, similarity)
            reasons.append("semantic")
        if score:
            yield record, score, reasons


def rank(records: list[dict], query: str, *, limit: int = 5,
         similarities: dict[str, float] | None = None) -> list[dict]:
    """Return original records. The caller controls scope and status eligibility."""
    if limit <= 0:
        return []
    if not query.strip():
        return sorted(records, key=lambda r: (
            r["scope"] == "global", _STATUS[r["status"]], r["id"]
        ))[:limit]

    ranked = sorted(matches(records, query, similarities), key=lambda hit: (
        -hit[1], _STATUS[hit[0]["status"]], hit[0]["scope"] == "global", hit[0]["id"]
    ))
    return [record for record, _, _ in ranked[:limit]]
