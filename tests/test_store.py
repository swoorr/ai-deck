import json
import unittest
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ai_deck import records
from ai_deck.store import Store

SAMPLE = Path(__file__).resolve().parents[1] / "examples" / "disk-space.json"


class StoreTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.project = self.base / "orchard"
        self.store = Store(self.base / "memory")
        self.data = json.loads(SAMPLE.read_text())
        self.key = self.data["id"]

    def test_accept_then_expire_without_rewriting_history(self):
        self.store.propose(self.data, self.project)
        self.assertEqual(self.store.search("disk", self.project), [])
        verified = self.store.review(self.key, 1, evidence="Observed in a fixture", days=1)
        self.assertEqual(self.store.search("disk doldu", self.project / "src"), [verified])
        self.assertFalse(self.store.search("disk", self.base / "orchard-2"))
        with patch.object(records, "now", return_value=records.now() + timedelta(days=2)):
            self.assertFalse(self.store.search("disk", self.project))
            self.assertEqual(self.store.get(self.key)["status"], "stale")
            self.assertEqual(self.store.history(self.key)[-1], verified)

    def test_edit_conflict_and_reverification(self):
        self.store.propose(self.data, None)
        self.store.review(self.key, 1, evidence="Checked on a fixture")
        with self.assertRaises(ValueError):
            self.store.review(self.key, 1, reason="Outdated edit")
        with self.assertRaises(ValueError):
            self.store.propose(self.data, None)
        new = self.store.propose({**self.data, "title": "New title"}, None, expected=2)
        self.assertEqual(new["status"], "candidate")
        self.assertIsNone(new["evidence"])
        self.store.review(self.key, 3, reason="Replaced")
        self.assertEqual(self.store.search("", self.base, include_all=True)[0]["status"], "stale")
        self.assertEqual(self.store.check(), {"records": 1, "revisions": 4, "unresolved_links": []})

    def test_reject_unsafe_or_self_verified_input(self):
        for fields in ({"id": "../escape"}, {"status": "verified"}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.store.propose({**self.data, **fields}, None)
        self.assertFalse(self.store.root.exists())

    def test_secrets_are_stored_by_default_and_rejected_on_request(self):
        strict = Store(self.base / "memory", skip_secrets=True)
        secret = {**self.data, "steps": ["Log in with password=placeholder"]}
        with self.assertRaises(ValueError):
            strict.propose(secret, None)
        self.assertFalse(self.store.root.exists())
        saved = self.store.propose(secret, None)
        self.assertEqual(saved["steps"], ["Log in with password=placeholder"])
        with self.assertRaises(ValueError):
            strict.review(self.key, 1, evidence="token=placeholder-value")
        self.store.review(self.key, 1, evidence="Logged in with token=placeholder-value")
        # A strict reader still reads records a permissive writer saved.
        self.assertEqual(strict.search("disk", self.base)[0]["steps"], secret["steps"])
        self.assertEqual(self.store.check()["records"], 1)
        modes = {p.stat().st_mode & 0o777 for p in self.store.root.rglob("*")}
        self.assertEqual(modes, {0o700, 0o600})

    def test_turkish_and_prose_credentials_are_recognized(self):
        for text in ("Panele şifre: Hunter2024 ile girilir", "parola Kirmizi77 ile giriş yapılmalı",
                     "ŞİFRE = gizli", "parolası: kalem", "sifremiz su Hunter2024",
                     "The password is Hunter2024"):
            with self.subTest(text=text):
                self.assertTrue(records.has_secret([text]))
        for text in ("Şifre sıfırlama sayfası /reset altında", "Parola politikası 90 günde bir değişir",
                     "Şifreleme: AES-256 kullanılır", "Parola sha256 ile saklanır", "Şifre kasada durur",
                     "Use the password manager for logins"):
            with self.subTest(text=text):
                self.assertFalse(records.has_secret([text]))

    def test_hints_add_candidates_but_never_likely_credentials(self):
        self.store.propose(self.data, None)
        self.store.propose({**self.data, "id": "disk-login", "steps": ["password=placeholder"]}, None)
        self.store.propose({**self.data, "id": "disk-old"}, None)
        self.store.review("disk-old", 1, reason="Replaced")
        self.assertEqual(self.store.search("disk", self.base), [])
        self.assertEqual([r["id"] for r in self.store.search("disk", self.base, hints=True)], [self.key])

    def test_agent_confirmation_is_marked_and_a_person_can_take_over(self):
        self.store.propose(self.data, None)
        mine = self.store.review(self.key, 1, evidence="Ran it", days=30, by_agent=True)
        self.assertEqual(mine["verified_by"], "agent")
        self.store.review(self.key, 2, evidence="Ran it again", days=30, by_agent=True)
        human = self.store.review(self.key, 3, evidence="Checked by hand")
        self.assertNotIn("verified_by", human)
        with self.assertRaises(ValueError):
            self.store.review(self.key, 4, reason="Disagree", by_agent=True)
        with self.assertRaises(ValueError):
            records.validate({**human, "verified_by": "someone"})
        self.assertEqual(self.store.check()["revisions"], 4)

    def test_one_damaged_record_does_not_break_search(self):
        for key in ("alpha-disk", "beta-disk"):
            self.store.propose({**self.data, "id": key}, None)
            self.store.review(key, 1, evidence="Checked")
        # An edit that skipped review, an unparsable file and a stray folder name.
        second = self.store.root / "alpha-disk" / "000000000002.json"
        second.write_bytes(records.encode({**self.store.get("alpha-disk"), "summary": "Tampered"}))
        (self.store.root / "beta-disk" / "000000000003.json").write_text("{broken")
        (self.store.root / "Not_An_Id").mkdir()
        (self.store.root / "Not_An_Id" / "000000000001.json").write_text("{}")
        self.store.propose({**self.data, "id": "gamma-disk"}, None)
        self.store.review("gamma-disk", 1, evidence="Checked")
        with self.assertLogs("ai_deck", "WARNING") as logged:
            found = self.store.search("disk", self.base)
        self.assertEqual([r["id"] for r in found], ["gamma-disk"])
        self.assertEqual(self.store.skipped, ["Not_An_Id", "alpha-disk", "beta-disk"])
        self.assertIn("ai-deck check", logged.output[0])
        self.assertNotIn("Tampered", " ".join(logged.output))
        listed = self.store.list_visible(self.base, include_all=True)
        self.assertEqual([r["id"] for r in listed], ["gamma-disk"])
        # Direct reads and the audit still fail loudly.
        with self.assertRaises(ValueError):
            self.store.get("alpha-disk")
        self.assertEqual(len(self.store.check()["errors"]), 3)

    def test_visibility_across_several_workspaces(self):
        other = self.base / "other"
        self.store.propose(self.data, self.project)
        self.store.review(self.key, 1, evidence="Checked")
        self.assertEqual(self.store.search("disk", [other]), [])
        self.assertEqual(len(self.store.search("disk", [other, self.project / "src"])), 1)

    def test_missing_first_revision_blocks_overwrite_and_review(self):
        self.store.propose(self.data, None)
        self.store.review(self.key, 1, evidence="Checked")
        first = self.store.root / self.key / "000000000001.json"
        first.rename(first.with_suffix(".bak"))
        with self.assertRaises(ValueError):
            self.store.propose(self.data, None)
        with self.assertRaises(ValueError):
            self.store.review(self.key, 2, evidence="Rechecked")
        self.assertEqual(self.store.check()["errors"][0]["error"], "Revision gap")

    def test_audit_collects_errors_without_exposing_contents(self):
        self.store.propose(self.data, None)
        reviewed = self.store.review(self.key, 1, evidence="Checked")
        second = self.store.root / self.key / "000000000002.json"
        second.write_bytes(records.encode({**reviewed, "summary": "Unreviewed edit"}))
        self.store.propose({**self.data, "id": "other"}, None)
        other = self.store.root / "other" / "000000000001.json"
        other.write_text('{"updated_at":"private value"')
        report = self.store.check()
        self.assertEqual([e["file"] for e in report["errors"]],
                         [str(p.relative_to(self.store.root)) for p in (second, other)])
        self.assertNotIn("private value", json.dumps(report))
        self.assertNotIn("Unreviewed edit", json.dumps(report))


class CLITests(unittest.TestCase):
    def test_search_warns_on_stderr_and_check_still_fails(self):
        import os
        import subprocess
        import sys
        root = Path(__file__).resolve().parents[1]
        with TemporaryDirectory() as tmp:
            env = {**os.environ, "AI_DECK_HOME": tmp}
            store = Store(Path(tmp))
            data = json.loads(SAMPLE.read_text())
            store.propose(data, None)
            (store.root / data["id"] / "000000000002.json").write_text("{broken")
            run = [sys.executable, "-m", "ai_deck"]
            found = subprocess.run([*run, "search", "--all", "disk"], env=env, cwd=root,
                                   capture_output=True, text=True)
            self.assertEqual((found.returncode, json.loads(found.stdout)), (0, []))
            self.assertIn("warning: Skipped 1 inconsistent record(s): disk-space", found.stderr)
            checked = subprocess.run([*run, "check"], env=env, cwd=root, capture_output=True, text=True)
            self.assertEqual(checked.returncode, 1)
            strict = subprocess.run([*run, "propose", "-", "--global", "--skip-secrets"], env=env, cwd=root,
                                    input=json.dumps({**data, "id": "other", "summary": "token=abc12345"}),
                                    capture_output=True, text=True)
            self.assertEqual(strict.returncode, 1)
            self.assertIn("Possible secret", strict.stderr)
