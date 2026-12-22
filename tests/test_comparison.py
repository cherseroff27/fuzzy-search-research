"""Only synthetic catalogue: read-only comparison and hybrid regressions."""
from pathlib import Path
import json

from fastapi.testclient import TestClient

from test_annotation import Base
from fuzzy_search_research.annotation_web import create_app
from fuzzy_search_research.client import ResearchError
from fuzzy_search_research.hybrid import HYBRID, HybridRanker
from fuzzy_search_research.hybrid_experiment import run_hybrid_pilot
from fuzzy_search_research.pilot_experiment import run_pilot, expand, load_run
from fuzzy_search_research.search import METHODS, prepare_documents


class ComparisonTests(Base):
    nid = "B2-P001"

    def frozen(self, complete=False):
        for pid in self.ws.pools[self.nid]:
            self.judge(pid=pid, label="relevant" if pid=="p1" else "not_relevant")
        self.store.review(self.nid, "pool_reviewed", "Тест.")
        archive = self.root/"export.zip"
        archive.write_bytes(self.store.export())
        run = Path(run_pilot(self.ws, archive, ["B1B-P001"], self.root/"results", 1)["run"])
        if complete:
            expand(self.ws, run, self.path, True)
            self.judge(pid="p3", label="not_relevant")
            self.store.review(self.nid, "pool_reviewed", "Расширение проверено.")
            archive = self.root/"final.zip"
            archive.write_bytes(self.store.export())
        return run, archive

    def test_comparison_frozen_and_read_only(self):
        run, archive = self.frozen(True)
        before = self.store.export()
        with TestClient(create_app(self.ws, self.store, run, archive), base_url="http://127.0.0.1:8765") as client:
            self.assertIn("Сравнение алгоритмов", client.get("/").text)
            self.assertEqual(client.get("/compare").status_code, 200)
            self.assertEqual(client.get("/compare.js").status_code, 200)
            summary = client.get("/api/compare").json()
            self.assertEqual(len(summary["queries"]), 2)
            result = client.get("/api/compare/frozen/B2-P001").json()
            self.assertEqual(set(result["methods"]), set(METHODS))
            self.assertEqual(result["methods"]["bm25"]["hits"][0]["product_id"], "p1")
            self.assertEqual(result["methods"]["bm25"]["hits"][0]["label"], "relevant")
            self.assertIn("стакан", result["methods"]["bm25"]["hits"][0]["name"])
            self.assertEqual(client.get("/api/compare/frozen/B1B-P001").status_code, 400)
            live = client.get("/api/compare/live", params={"q":"стакан 100"}).json()
            self.assertEqual(set(live["methods"]), {*METHODS, HYBRID})
            self.assertTrue(all(h["label"] is None for m in live["methods"].values() for h in m["hits"]))
            self.assertEqual(client.get("/api/compare/live", params={"q":"!!!"}).status_code, 400)
            self.assertEqual(client.get("/api/compare/live", params={"q":"x"*201}).status_code, 422)
        # Exports have timestamps, compare judgments/events/status instead.
        import zipfile, io
        with zipfile.ZipFile(io.BytesIO(before)) as a, zipfile.ZipFile(io.BytesIO(self.store.export())) as b:
            for name in ("qrels.csv", "events.jsonl", "need_status.csv", "pool.csv"):
                self.assertEqual(a.read(name), b.read(name))

    def test_live_without_run(self):
        with TestClient(create_app(self.ws, self.store), base_url="http://localhost") as client:
            self.assertIsNone(client.get("/api/compare").json()["frozen"])
            self.assertEqual(client.get("/api/compare/frozen/B2-P001").status_code, 400)
            self.assertEqual(client.get("/api/compare/live", params={"q":"салфетка"}).status_code, 200)

    def test_require_both_inputs_and_validate_hashes(self):
        run, archive = self.frozen()
        with self.assertRaises(ResearchError):
            create_app(self.ws, self.store, run)
        with (run/"rankings.json").open("a") as f: f.write(" ")
        with self.assertRaises(ResearchError):
            create_app(self.ws, self.store, run, archive)

    def test_hybrid_subset_and_stable(self):
        docs = prepare_documents((pid,p["name"]) for pid,p in self.ws.products.items())
        r = HybridRanker(docs)
        q="тестовый стакан"
        a=[x.product_id for x in r.bm25.search(q,10)]
        b=[x.product_id for x in r.char_tfidf.search(q,10)]
        matches = r.search(q)
        self.assertEqual(r.fuse(q,a,b),matches)
        self.assertTrue(set(x.product_id for x in matches)<=set(a)|set(b))
        self.assertEqual(r.fuse(q,a,b),r.fuse(q,a,b))
        self.assertEqual(r.search("!!!"),[])
        self.assertEqual(r.search("無"),[])
        self.assertEqual(r.search(q,1),matches[:1])

    def test_fusion_tie_and_overlap(self):
        docs=prepare_documents([("b","abc"),("a","abc"),("c","xyz")])
        r=HybridRanker(docs)
        self.assertEqual([h.product_id for h in r.fuse("abc",["b","a"],["a","b"])],["a","b"])
        self.assertEqual(r.fuse("abc",[],[]),[])
        with self.assertRaises(ValueError):r.fuse("abc",["a","a"],[])

    def test_hybrid_pilot_requires_complete_and_preserves_base(self):
        run, archive=self.frozen()
        before={p.name:p.read_bytes() for p in run.iterdir()}
        with self.assertRaises(ResearchError):
            run_hybrid_pilot(self.ws,run,archive,self.root/"results",1)
        expand(self.ws,run,self.path,True)
        self.judge(pid="p3",label="not_relevant")
        self.store.review(self.nid,"pool_reviewed","Готово.")
        archive=self.root/"final.zip";archive.write_bytes(self.store.export())
        result=run_hybrid_pilot(self.ws,run,archive,self.root/"results",1)
        self.assertEqual(result["additional_unjudged_pairs"],0)
        dest=Path(result["run"])
        scores=json.loads((dest/"metrics.json").read_text())
        self.assertEqual(set(scores),{*METHODS,HYBRID})
        self.assertEqual(scores[HYBRID]["all"]["queries"],2)
        hybrid=json.loads((dest/"rankings.json").read_text())[HYBRID]
        _, ranks, _=load_run(self.ws,run)
        for qid,hits in hybrid.items():
            self.assertTrue({h["product_id"] for h in hits} <=
                            {h["product_id"] for m in ("bm25","char_tfidf") for h in ranks[m][qid]})
        self.assertEqual(before,{p.name:p.read_bytes() for p in run.iterdir()})
