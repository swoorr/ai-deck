"""Recent-chat harvest with a fake chat reader and a fake model."""

import os
import stat
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from ai_deck import harvest_model, recent
from ai_deck.store import Store

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


class RecentTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.proj = self.base / "proj"
        (self.proj / "sub").mkdir(parents=True)
        self.store = Store(self.base / "memory")
        day = timedelta(days=1)
        self.messages = [
            (NOW - day, self.proj / "sub", "Run the linter before every commit"),
            (NOW - day, self.proj / "sub", "Run  the linter before every commit"),  # duplicate
            (NOW - 2 * day, None, "Prefer short Turkish replies"),
            (NOW - 200 * day, self.proj, "Too old to keep"),
            (NOW - day, self.proj, "mail me at someone@example.test"),
            (NOW - day, self.proj, "şifre: Hunter2024 olarak gir"),
            (NOW - day, self.proj, "password=placeholder-value"),
            (NOW - day, self.proj, "<system-reminder>injected</system-reminder>"),
            (NOW - day, self.proj, "x" * 5000),
            (NOW - day, self.base / "elsewhere", "Use pnpm in the other repo"),
        ]
        self.sent = []
        patch = mock.patch.object(recent, "_reader", lambda client: self.read)
        patch.start()
        self.addCleanup(patch.stop)

    def read(self, client, *, home, env, since, until, stats):
        stats["files"] = 1
        yield from self.messages

    def infer(self, model, texts):
        self.sent.append(list(texts))
        return [{"index": i, "scope": "global" if "Turkish" in t else "project",
                 "title": t[:40], "summary": "Summary: " + t, "refresh_when": "When tools change."}
                for i, t in enumerate(texts)]

    def run_local(self, **kw):
        with mock.patch.object(harvest_model, "choose", return_value="qwen3:8b"), \
                mock.patch.object(harvest_model, "infer", side_effect=self.infer):
            return recent.run(self.store, "claude", home=self.base, env={}, now=NOW, **kw)

    def test_filters_dedupes_saves_and_does_not_resend(self):
        result = self.run_local()
        self.assertTrue(result["ok"] and result["done"])
        self.assertEqual(len(self.sent), 1)
        texts = self.sent[0]
        self.assertEqual(sorted(texts), ["Prefer short Turkish replies", "Run the linter before every commit",
                                         "Use pnpm in the other repo"])
        c = result["counts"]
        for key in ("duplicate", "private", "secret", "injected", "oversized"):
            self.assertGreaterEqual(c[key], 1, key)
        self.assertEqual(c["secret"], 2)
        self.assertNotIn("no_project", c)
        scopes = {self.store.get(k)["title"]: self.store.get(k)["scope"] for k in result["saved"]}
        self.assertEqual(scopes["Prefer short Turkish replies"], "global")
        self.assertEqual(scopes["Run the linter before every commit"], str(self.proj / "sub"))
        for key in result["saved"]:
            self.assertEqual(self.store.get(key)["status"], "candidate")
        state = self.base / "memory" / recent.STATE_DIR / recent.STATE_FILE
        self.assertEqual(stat.S_IMODE(os.stat(state).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(state.parent).st_mode), 0o700)
        self.assertEqual(sorted(p.name for p in state.parent.iterdir()), ["state.json"])
        raw = state.read_text()
        self.assertNotIn("linter", raw)
        self.assertNotIn(str(self.proj), str(result))
        again = self.run_local()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(again["counts"]["already_handled"], 3)

    def test_project_filter_pins_scope(self):
        result = self.run_local(project=self.proj)
        self.assertEqual(self.sent, [["Run the linter before every commit"]])
        self.assertEqual(self.store.get(result["saved"][0])["scope"], str(self.proj))

    def test_unknown_project_is_skipped(self):
        self.messages = [(NOW, None, "Always rebuild the index")]
        result = self.run_local()
        self.assertEqual(result["counts"]["no_project"], 1)
        self.assertEqual(result["saved"], [])

    def test_dry_run_counts_only(self):
        result = self.run_local(dry_run=True)
        self.assertEqual(self.sent, [])
        self.assertEqual((result["batches"], result["saved"]), (1, []))
        self.assertNotIn("messages", str(result.keys()))
        self.assertFalse((self.base / "memory" / recent.STATE_DIR / recent.STATE_FILE).exists())

    def test_no_local_model_blocks_without_moving_cursor(self):
        with mock.patch.object(harvest_model, "choose", side_effect=harvest_model.ModelError("no_local_model")):
            result = recent.run(self.store, "codex", home=self.base, env={}, now=NOW)
        self.assertEqual((result["ok"], result["blocked"]), (False, "no_local_model"))
        self.assertFalse((self.base / "memory" / recent.STATE_DIR / recent.STATE_FILE).exists())

    def test_model_error_leaks_no_text_and_marks_nothing(self):
        with mock.patch.object(harvest_model, "choose", return_value="qwen3:8b"), \
                mock.patch.object(harvest_model, "infer", side_effect=harvest_model.ModelError("Run the linter")):
            result = recent.run(self.store, "claude", home=self.base, env={}, now=NOW)
        self.assertEqual(result["error"], "model_error")
        self.assertFalse((self.base / "memory" / recent.STATE_DIR / recent.STATE_FILE).exists())

    def test_agent_engine_round_trip(self):
        first = recent.run(self.store, "cursor", home=self.base, env={}, now=NOW, engine="agent")
        batch = first["batch"]
        self.assertEqual(batch["prompt"], harvest_model.PROMPT)
        self.assertEqual(len(batch["messages"]), 3)
        self.assertEqual(batch["remaining"], 0)
        self.assertEqual(batch["requested_profile"], {"effort": "medium", "mode": "fast"})
        wrong_client = recent.run(self.store, "claude", home=self.base, env={}, now=NOW, engine="agent",
                                  decisions={"batch_id": batch["batch_id"], "items": []})
        self.assertEqual(wrong_client["error"], "stale_batch")
        stale = recent.run(self.store, "cursor", home=self.base, env={}, now=NOW, engine="agent",
                           decisions={"batch_id": "0" * 32, "items": []})
        self.assertEqual(stale["error"], "stale_batch")
        items = [{"index": 0, "scope": "global", "title": "Short replies",
                  "summary": "Keep replies short.", "refresh_when": "When asked otherwise."}]
        done = recent.run(self.store, "cursor", home=self.base, env={}, now=NOW, engine="agent",
                          decisions={"batch_id": batch["batch_id"], "items": items})
        self.assertTrue(done["ok"] and done["done"])
        self.assertEqual(len(done["saved"]), 1)
        self.assertEqual(self.store.get(done["saved"][0])["scope"], "global")

    def test_agent_bad_item_keeps_batch_pending(self):
        first = recent.run(self.store, "claude", home=self.base, env={}, now=NOW, engine="agent")
        bad = [{"index": 0, "scope": "global", "title": "x"}]
        result = recent.run(self.store, "claude", home=self.base, env={}, now=NOW, engine="agent",
                            decisions={"batch_id": first["batch"]["batch_id"], "items": bad})
        self.assertEqual((result["ok"], result["error"]), (False, "bad_items"))
        again = recent.run(self.store, "claude", home=self.base, env={}, now=NOW, engine="agent")
        self.assertEqual(again["batch"]["batch_id"], first["batch"]["batch_id"])

    def test_all_batches_case_kept_and_state_pruned(self):
        self.messages = [(NOW - timedelta(minutes=i), self.proj, f"Rule number {i}") for i in range(500)]
        self.messages += [(NOW, self.proj, "Use C++ here"), (NOW, self.proj, "Use C here")]
        result = self.run_local()
        self.assertTrue(result["done"])
        self.assertEqual(sum(map(len, self.sent)), 502)
        self.assertEqual(len(result["saved"]), 502)
        state = self.base / "memory" / recent.STATE_DIR / recent.STATE_FILE
        later = NOW + timedelta(days=100)
        self.messages = [(later, self.proj, "A new rule")]
        self.run_local_at(later)
        self.assertEqual(len(recent._load(state)), 1)

    def run_local_at(self, now):
        with mock.patch.object(harvest_model, "choose", return_value="qwen3:8b"), \
                mock.patch.object(harvest_model, "infer", side_effect=self.infer):
            return recent.run(self.store, "claude", home=self.base, env={}, now=now)

    def test_rejects_unknown_client(self):
        with self.assertRaises(ValueError):
            recent.run(self.store, "all", home=self.base, env={}, now=NOW)


if __name__ == "__main__":
    unittest.main()
