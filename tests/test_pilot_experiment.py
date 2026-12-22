"""Synthetic tests: no company data or real benchmark inputs."""
from contextlib import closing
from pathlib import Path
import json
import sqlite3
import unittest
import zipfile

from test_annotation import Base
from fuzzy_search_research.client import ResearchError
from fuzzy_search_research.pilot_experiment import (additions, eligible, expand, load_export,
    load_run, query_metrics, reevaluate, run_pilot, evaluate)
from fuzzy_search_research.search import METHODS, Ranker, normalize_name, prepare_documents


class SearchTests(unittest.TestCase):
    def test_normalization(self):
        self.assertEqual(normalize_name("ЁЖ 2,5КГ / 33Х33см 72,5%"), "еж 2.5 кг 33 x 33 см 72.5 %")
        self.assertEqual(normalize_name("５００г"), "500 г")
        self.assertNotEqual(normalize_name("12,5"), normalize_name("125"))
        self.assertNotEqual(normalize_name("100г"), normalize_name("100кг"))

    def test_methods_exact_and_ties(self):
        docs = prepare_documents([("b", "тест"), ("a", "тест"), ("c", "совсем иной")])
        for method in METHODS:
            with self.subTest(method=method):
                ranker = Ranker(method, docs)
                result = ranker.search("ТЕСТ", 2)
                self.assertEqual([x.product_id for x in result], ["a", "b"])
                self.assertEqual(ranker.search("!!!"), [])
                self.assertEqual(ranker.search("ТЕСТ", 2), result)

    def test_substring_baseline(self):
        docs = prepare_documents([("a", "стакан"), ("b", "стакан 100"), ("c", "салфетка")])
        r = Ranker("substring", docs)
        self.assertEqual([m.product_id for m in r.search("стакан")], ["a", "b"])
        self.assertEqual(r.search("сткан"), [])
        with self.assertRaises(ValueError):
            r.search("стакан", 0)

    def test_transposition(self):
        d = prepare_documents([("a", "abcd")])
        self.assertGreater(Ranker("damerau_levenshtein", d).search("abdc")[0].score,
                           Ranker("levenshtein", d).search("abdc")[0].score)

    def test_index_no_overlap_or_short_ngram(self):
        d = prepare_documents([("a", "abc"), ("b", "def")])
        self.assertEqual(Ranker("char_tfidf", d).search("ab"), [])
        self.assertEqual(Ranker("bm25", d).search("z"), [])

    def test_token_reorder(self):
        docs = prepare_documents([("a", "синий тестовый стакан")])
        self.assertEqual(Ranker("token_set", docs).search("стакан синий")[0].score, 1)


class MetricTests(unittest.TestCase):
    def test_bounds_and_unknown(self):
        m = query_metrics(["a", "b", "c", "d"], {"a": "not_relevant", "b": "unknown", "d": "relevant", "e": "relevant"})
        self.assertEqual((m["mrr@10_lower"], m["mrr@10_upper"]), (.25, .5))
        self.assertEqual((m["hit@1_lower"], m["hit@1_upper"]), (0, 0))
        self.assertEqual((m["precision@5_lower"], m["precision@5_upper"]), (.2, .6))
        self.assertEqual(m["recall_known@10"], .5)
        self.assertEqual((m["definite"], m["unknown"], m["unjudged"]), (2, 1, 1))

    def test_no_return_and_no_known_positive(self):
        m = query_metrics([], {})
        self.assertEqual((m["mrr@10_lower"], m["mrr@10_upper"]), (0, 0))
        self.assertIsNone(m["recall_known@10"])
        m = query_metrics(["a"], {})
        self.assertEqual((m["hit@1_lower"], m["hit@1_upper"]), (0, 1))


class WorkflowTests(Base):
    nid = "B2-P001"
    excluded = ["B1B-P001"]

    def setup_archive(self):
        for pid in self.ws.pools[self.nid]:
            self.judge(pid=pid, label="relevant" if pid == "p1" else "not_relevant")
        self.store.review(self.nid, "pool_reviewed", "Тест.")
        archive = self.root/"export.zip"
        archive.write_bytes(self.store.export())
        return archive

    def start(self):
        archive = self.setup_archive()
        report = run_pilot(self.ws, archive, self.excluded, self.root/"results", repeats=2)
        return archive, Path(report["run"]), report

    def test_aggregate_bounds_all_cohorts(self):
        # Paired B1a/B2 queries count once at need level and twice at query level.
        ids = ["B1A-P001", "B2-P001", "B1B-P001"]
        labels = {self.nid: {"p1": "relevant", "p2": "not_relevant"},
                  "B1B-P001": {}}
        ranks = {method: {
            ids[0]: [{"product_id": "p1"}],
            ids[1]: [{"product_id": "p2"}, {"product_id": "p1"}],
            ids[2]: [{"product_id": "p3"}]
        } for method in METHODS}
        report = evaluate(self.ws, ranks, labels, ids, ids[:2])
        for method in METHODS:
            groups = report[method]
            for group in groups.values():
                for k in (1, 5, 10):
                    for metric in ("hit", "precision"):
                        for bound in ("lower", "upper"):
                            self.assertIn(f"{metric}@{k}_{bound}", group)
                self.assertIn("mrr@10_lower", group)
                self.assertIn("mrr@10_upper", group)
            a = groups["all"]
            self.assertAlmostEqual(a["mrr@10_lower"], .5)
            self.assertAlmostEqual(a["mrr@10_upper"], 5/6)
            self.assertAlmostEqual(a["need_macro_mrr@10_lower"], .375)
            self.assertAlmostEqual(a["hit@1_lower"], 1/3)
            self.assertAlmostEqual(a["hit@1_upper"], 2/3)
            self.assertAlmostEqual(a["precision@5_lower"], 2/15)
            self.assertAlmostEqual(groups["initial_positive"]["mrr@10_lower"], .75)

    def test_export_and_eligibility(self):
        archive = self.setup_archive()
        labels, states, _ = load_export(self.ws, archive)
        with self.assertRaises(ResearchError):
            eligible(self.ws, labels, states, [])
        ids, positives = eligible(self.ws, labels, states, self.excluded)
        self.assertEqual(ids, ["B1A-P001", "B2-P001"])
        self.assertEqual(ids, positives)

    def test_export_checksum_tamper(self):
        archive = self.setup_archive()
        with zipfile.ZipFile(archive) as z:
            contents = {name: z.read(name) for name in z.namelist()}
        contents["qrels.csv"] += b"\n"
        with zipfile.ZipFile(archive, "w") as z:
            for name, data in contents.items():
                z.writestr(name, data)
        with self.assertRaises(ResearchError):
            load_export(self.ws, archive)

    def test_run_frozen_and_expansion_atomic(self):
        archive, run, report = self.start()
        self.assertEqual(report["queries"], 2)
        m, rankings, pairs = load_run(self.ws, run)
        self.assertEqual(set(rankings), set(METHODS))
        self.assertEqual(rankings["bm25"]["B1A-P001"], rankings["bm25"]["B2-P001"])
        self.assertEqual(pairs, [(self.nid, "p3")])
        self.assertEqual(report["additional_pairs"], 1)
        original = self.store.list_candidates(self.nid,"pool","","","all",0,10)
        before = self.store.history(self.nid)
        preview = expand(self.ws, run, self.path)
        self.assertEqual(preview["new_pins"], 1)
        self.assertEqual(self.store.history(self.nid), before)
        applied = expand(self.ws, run, self.path, True)
        self.assertEqual(applied["new_pins"], 1)
        with closing(sqlite3.connect(applied["backup"])) as con:
            self.assertEqual(con.execute("select count(*) from judgments").fetchone()[0], len(original["items"]))
        self.assertEqual(self.store.summary(self.nid)["review_state"], "in_progress")
        rows = self.store.list_candidates(self.nid,"pool","","","all",0,10)["items"]
        self.assertEqual([r for r in rows if r["product"]["id"] != "p3"], original["items"])
        self.assertEqual(expand(self.ws, run, self.path, True)["new_pins"], 0)
        self.judge(pid="p3", label="not_relevant")
        self.store.review(self.nid, "pool_reviewed", "Проверено.")
        updated = self.root/"updated.zip"
        updated.write_bytes(self.store.export())
        final = reevaluate(self.ws, run, updated)
        self.assertEqual(final["remaining_unjudged_pairs"], 0)
        self.assertEqual(final["incomplete_needs"], [])
        self.assertEqual(load_run(self.ws, run)[0], m)
        data = json.loads(Path(final["evaluation"]).read_text())
        self.assertEqual(data["metrics"]["levenshtein"]["initial_positive"]["queries"], 2)
        self.assertEqual(data["metrics"]["levenshtein"]["all"]["definite_coverage"], 1)
        self.assertEqual(data["metrics"]["substring"]["all"]["hit@1_lower"], 1)
        self.assertEqual(data["metrics"]["substring"]["all"]["hit@1_upper"], 1)
        self.assertIn("evaluation_software_version", data)
        self.assertIn("evaluation_git", data)

    def test_rankings_tamper(self):
        _, run, _ = self.start()
        with (run/"rankings.json").open("a") as f:
            f.write(" ")
        with self.assertRaises(ResearchError):
            expand(self.ws, run, self.path, True)

    def test_expansion_wrong_database(self):
        _, run, _ = self.start()
        other = self.root/"wrong.db"
        with closing(sqlite3.connect(other)) as con, con:
            con.execute("create table metadata (key,value)")
        with self.assertRaises(ResearchError):
            expand(self.ws, run, other, True)

    def test_blind_union_deduplicates_variants_and_algorithms(self):
        ranks = {k: {"B1A-P001": [{"product_id": "p3"}], "B2-P001": [{"product_id": "p3"}]} for k in METHODS}
        self.assertEqual(additions(self.ws, ranks, {self.nid: {}}),
                         [{"need_id": self.nid, "product_id": "p3"}])
        self.assertEqual(additions(self.ws, ranks, {self.nid: {"p3": "unknown"}}), [])
