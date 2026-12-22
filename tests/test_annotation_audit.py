"""Read-only audit tests using the synthetic annotation fixture."""
from contextlib import redirect_stdout
import io
import json
import sqlite3
from unittest.mock import patch

from fuzzy_search_research.annotation_audit import find_snapshot, inspect_judgments, write_inspection
from fuzzy_search_research.client import ResearchError
from test_annotation import Base


class InspectionTests(Base):
    def test_scoped_inspection_and_unchanged_database(self):
        self.judge(pid="p1")
        self.judge(pid="p2", label="not_relevant")
        self.judge(pid="p3", nid="B1B-P001")
        before = self.path.read_bytes()
        report = inspect_judgments(self.ws, self.path, ["B2-P001"], [])
        self.assertEqual(len(report["rows"]), 2)
        self.assertEqual({row["need_id"] for row in report["rows"]}, {"B2-P001"})
        self.assertEqual({row["product_name"] for row in report["rows"]},
                         {"Синий тестовый стакан 100 мл", "Синий тестовый стакан 200 мл"})
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(report["fingerprint"], self.ws.fingerprint)

    def test_exact_pair_and_combined_scope(self):
        self.judge(pid="p1")
        self.judge(pid="p2")
        self.judge(pid="p3", nid="B1B-P001")
        report = inspect_judgments(self.ws, self.path, ["B1B-P001"], ["B2-P001:p2"])
        self.assertEqual({(r["need_id"], r["product_id"]) for r in report["rows"]},
                         {("B1B-P001", "p3"), ("B2-P001", "p2")})

    def test_missing_database_does_not_create(self):
        missing = self.root / "missing.sqlite3"
        with self.assertRaises(ResearchError):
            inspect_judgments(self.ws, missing, ["B2-P001"], [])
        self.assertFalse(missing.exists())

    def test_wrong_fingerprint_rejected(self):
        with sqlite3.connect(self.path) as con:
            con.execute("UPDATE metadata SET value='wrong' WHERE key='fingerprint'")
        with self.assertRaises(ResearchError):
            inspect_judgments(self.ws, self.path, ["B2-P001"], [])

    def test_invalid_or_empty_scope(self):
        for needs, pairs in (([], []), (["invalid"], []), ([], ["B2-P001:p4"]),
                            ([], ["B2-P001:p1"]), ([], ["not-a-pair"])):
            with self.subTest(needs=needs, pairs=pairs), self.assertRaises(ResearchError):
                inspect_judgments(self.ws, self.path, needs, pairs)

    def test_snapshot_is_chosen_by_hash_not_latest(self):
        raw = self.root / "raw"
        raw.mkdir()
        good = raw / "catalog_product_a.jsonl"
        good.write_bytes(self.snapshot.read_bytes())
        good.with_suffix(".manifest.json").write_bytes(b"{}")
        bad = raw / "catalog_product_z.jsonl"
        bad.write_bytes(b"wrong")
        bad.with_suffix(".manifest.json").write_bytes(b"{}")
        self.assertEqual(find_snapshot(self.dataset, raw), good)
        good.unlink()
        with self.assertRaises(ResearchError):
            find_snapshot(self.dataset, raw)

    def test_inspection_no_overwrite(self):
        self.judge()
        report = inspect_judgments(self.ws, self.path, ["B2-P001"], [])
        path = self.root / "audit.json"
        write_inspection(report, path)
        initial = path.read_bytes()
        with self.assertRaises(FileExistsError):
            write_inspection(report, path)
        self.assertEqual(path.read_bytes(), initial)


    def test_cli_inspection_explicit_path(self):
        from fuzzy_search_research.__main__ import main
        self.judge()
        output = self.root / "cli_audit.json"
        with patch("sys.argv", [
            "fuzzy_search_research", "annotation-inspect", str(self.snapshot),
            "--dataset", str(self.dataset), "--needs", "B2-P001", "--output", str(output)
        ]), redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(main(), 0)
        self.assertEqual(json.loads(stdout.getvalue())["rows"], 1)
        self.assertEqual(json.loads(output.read_text(encoding="utf-8"))["rows"][0]["product_id"], "p1")
