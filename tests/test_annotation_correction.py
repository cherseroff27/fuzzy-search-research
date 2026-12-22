"""Transactional audit corrections. All fixtures are artificial."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
from unittest.mock import patch
import zipfile

from fuzzy_search_research.annotation_correction import correct_annotations, judgment_digest
from fuzzy_search_research.annotation_store import AnnotationStore
from fuzzy_search_research.client import ResearchError
from test_annotation import Base


class CorrectionTests(Base):
    def setUp(self):
        super().setUp()
        self.a, self.b = "B2-P001", "B1B-P001"
        for nid in (self.a, self.b):
            for pid in self.ws.products:
                self.judge(pid=pid, nid=nid)
            self.store.review(nid, "pool_reviewed", "Тестовый пул проверен.")
        self.before_a = self.store.summary(self.a)
        self.before_b = self.store.summary(self.b)

    def plan(self, withdraw=False):
        def review(nid, new_state):
            s = self.store.summary(nid)
            return {"expected_state": s["review_state"], "expected_updated_utc": s["review_updated_utc"],
                    "state": new_state, "rationale": "Тест аудита."}
        result = {"format_version": 1, "fingerprint": self.ws.fingerprint,
                  "changes": [{"need_id": self.a, "product_id": "p1",
                               "product_name": self.ws.products["p1"]["name"], "expected_label": "relevant",
                               "expected_revision": 1, "label": "unknown", "evidence_type": "insufficient",
                               "rationale": "Нет подтверждения признака."}],
                  "withdrawals": [], "reviews": {self.a: review(self.a, "pool_reviewed")}}
        if withdraw:
            with self.store.connect() as con:
                rows = con.execute("SELECT * FROM judgments WHERE need_id=?", (self.b,)).fetchall()
            result["withdrawals"].append({"need_id": self.b, "expected_count": len(rows),
                                         "expected_digest": judgment_digest(rows), "reason": "Тестовые оценки."})
            result["reviews"][self.b] = review(self.b, "in_progress")
        return result

    def test_preview_no_writes_or_backup(self):
        before = self.path.read_bytes()
        result = correct_annotations(self.ws, self.path, self.plan(True))
        self.assertEqual(result["changed_pairs"], 4)
        self.assertEqual(result["withdrawn_test_pairs"], 3)
        self.assertFalse(result["database_modified"])
        self.assertEqual(before, self.path.read_bytes())
        self.assertFalse(list(self.dataset.glob("*.before_audit_*.sqlite3")))

    def test_apply_and_backup_preserve_history_and_other_need(self):
        history = self.store.history(self.b)
        result = correct_annotations(self.ws, self.path, self.plan(), apply=True)
        self.assertEqual(result["changed_pairs"], 1)
        backup = AnnotationStore(Path(result["backup"]), self.ws)
        self.assertEqual(backup.summary(self.a), self.before_a)
        self.assertEqual(self.store.summary(self.a)["unknown"], 1)
        self.assertEqual(self.store.summary(self.a)["review_state"], "pool_reviewed")
        self.assertEqual(self.store.summary(self.b), self.before_b)
        self.assertEqual(self.store.history(self.b), history)
        self.assertGreater(len(self.store.history(self.a)), len(backup.history(self.a)))

    def test_withdrawal_is_unjudged_not_negative(self):
        result = correct_annotations(self.ws, self.path, self.plan(True), apply=True)
        s = self.store.summary(self.b)
        self.assertEqual((s["judged"], s["not_relevant"], s["unjudged"]), (0, 0, 3))
        self.assertEqual(s["review_state"], "in_progress")
        self.assertEqual(s["pool_size"], self.before_b["pool_size"])
        self.assertEqual(result["excluded_until_reverified"], [self.b])
        with zipfile.ZipFile(io.BytesIO(self.store.export())) as z:
            self.assertNotIn(self.b.encode(), z.read("qrels.csv"))
            self.assertIn(self.b.encode(), z.read("events.jsonl"))

    def test_stale_revisions_reject_entire_plan(self):
        plan = self.plan(True)
        self.judge(pid="p1", nid=self.a, revision=1, label="not_relevant")
        before = self.path.read_bytes()
        with self.assertRaises(ResearchError):
            correct_annotations(self.ws, self.path, plan, apply=True)
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual(self.store.summary(self.b), self.before_b)

    def test_wrong_digest_rejects_all(self):
        plan = self.plan(True)
        plan["withdrawals"][0]["expected_digest"] = "0"*64
        with self.assertRaises(ResearchError):
            correct_annotations(self.ws, self.path, plan, apply=True)
        self.assertEqual(self.store.summary(self.a), self.before_a)

    def test_wrong_name_or_review_rejected(self):
        for kind in ("name", "review"):
            plan = self.plan()
            if kind == "name":
                plan["changes"][0]["product_name"] = "Другой товар"
            else:
                plan["reviews"][self.a]["expected_updated_utc"] = ""
            with self.subTest(kind=kind), self.assertRaises(ResearchError):
                correct_annotations(self.ws, self.path, plan, apply=True)
        self.assertEqual(self.store.summary(self.a), self.before_a)

    def test_rollback_with_backup_after_failure(self):
        plan = self.plan(True)
        history = self.store.history(self.a)
        with patch.object(AnnotationStore, "_write_review", side_effect=ResearchError("Сбой теста")):
            with self.assertRaises(ResearchError):
                correct_annotations(self.ws, self.path, plan, apply=True)
        self.assertEqual(self.store.summary(self.a), self.before_a)
        self.assertEqual(self.store.summary(self.b), self.before_b)
        self.assertEqual(self.store.history(self.a), history)
        self.assertEqual(len(list(self.dataset.glob("*.before_audit_*.sqlite3"))), 1)

    def test_cli_apply_creates_export(self):
        from fuzzy_search_research.__main__ import main
        plan_path = self.dataset / "plan.json"
        plan_path.write_text(json.dumps(self.plan()), encoding="utf-8")
        with patch("sys.argv", [
            "fuzzy_search_research", "annotation-correct", str(plan_path), "--snapshot",
            str(self.snapshot), "--dataset", str(self.dataset), "--apply"
        ]), redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(main(), 0)
        result = json.loads(stdout.getvalue())
        self.assertTrue(result["database_modified"])
        self.assertTrue(zipfile.is_zipfile(result["export"]))
