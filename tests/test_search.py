import unittest
from pathlib import Path
from unittest.mock import patch

from ai_deck.search import rank
from ai_deck.semantic import local_scores


def note(key, **fields):
    return {
        "id": key, "title": "Build notes", "summary": "", "tags": [], "aliases": [],
        "scope": "global", "status": "verified",
        **fields,
    }


class SearchTests(unittest.TestCase):
    def test_exact_alias_beats_incidental_mentions(self):
        target = note("a", aliases=["Işık ölçümü"])
        mention = note("b", summary="Ölçümü bitir ve ışık ayarını kaydet.")
        noise = note("c", summary="Işık ayarları")
        self.assertEqual(rank([mention, noise, target], "ISIK olcumu"), [target, mention])

    def test_whole_words_and_long_prefixes(self):
        target = note("package", tags=["packaging"])
        self.assertEqual(rank([target], "pack"), [target])
        self.assertEqual(rank([target], "ack"), [])
        self.assertEqual(rank([target], "pa"), [])

    def test_ties_and_limit(self):
        local = note("z", scope="/demo")
        records = [note("a", status="candidate"), note("b"), local]
        self.assertEqual(rank(records, "build", limit=2), [local, records[1]])
        self.assertIs(rank(records, "build", limit=1)[0], local)

    def test_empty_query_prefers_the_active_project(self):
        local = note("z", scope="/demo", status="candidate")
        records = [note("b"), note("a"), local]
        self.assertEqual(rank(records, ""), [local, records[1], records[0]])
        self.assertEqual(rank(records, "", limit=0), [])

    def test_semantic_neighbors_respect_exact_matches_and_noise_floor(self):
        exact = note("disk", aliases=["no space left"])
        neighbor = note("quota", title="Storage limits")
        weak = note("unrelated", summary="Preview on the server")
        scores = {"quota": 0.85, "unrelated": 0.28}
        self.assertEqual(rank([weak, neighbor, exact], "no space left", similarities=scores),
                         [exact, neighbor])
        self.assertEqual(rank([weak, neighbor], "insufficient free capacity on the drive",
                              similarities=scores), [neighbor])

    def test_optional_model_failure_keeps_offline_results(self):
        records = [note("disk", title="Disk capacity")]
        with patch("ai_deck.semantic._local", side_effect=ConnectionRefusedError):
            scores = local_scores(records, "disk", Path("unused"))
        self.assertEqual(scores, {})
        self.assertEqual(rank(records, "disk", similarities=scores), records)
