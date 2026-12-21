"""Only synthetic fixtures; no catalogue or real queries in Git."""
import csv
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from fastapi.testclient import TestClient

from fuzzy_search_research.annotation_data import (NEED_FIELDS, QUERY_FIELDS, load_workspace)
from fuzzy_search_research.annotation_store import AnnotationStore, ConflictError
from fuzzy_search_research.annotation_web import create_app
from fuzzy_search_research.client import ResearchError
from fuzzy_search_research.snapshot import sha256


def csv_file(path, fields, rows):
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, delimiter=";")
        w.writeheader()
        w.writerows(rows)


def fixture(root):
    root.mkdir(exist_ok=True, parents=True)
    snapshot = root / "catalog.jsonl"
    rows = [
        {"id":"p1","name":"Синий тестовый стакан 100 мл","archived":False,"type":"product","pathName":"Посуда","code":"X1","article":None},
        {"id":"p2","name":"Синий тестовый стакан 200 мл","archived":False,"type":"product","pathName":"Посуда","code":"X2","article":"Y2"},
        {"id":"p3","name":"Красная тестовая салфетка","archived":False,"type":"product","pathName":"Бумага","code":"X3","article":None},
        {"id":"p4","name":"Архивный тестовый стакан","archived":True,"type":"product","pathName":"Посуда","code":"X4","article":None},
    ]
    snapshot.write_text("".join(json.dumps(r,ensure_ascii=False)+"\n" for r in rows),encoding="utf-8")
    info = {"data_file":snapshot.name,"sha256":sha256(snapshot),"total":4,"scope":"product",
            "counts":{"active":3,"archived":1}}
    snapshot.with_suffix(".manifest.json").write_text(json.dumps(info),encoding="utf-8")
    dataset = root/"pilot";dataset.mkdir(exist_ok=True)
    needs = [
        dict(zip(NEED_FIELDS,("B2-P001","B2","Эксперт","Стакан 100 мл","100 мл","синий","multi_item",""))),
        dict(zip(NEED_FIELDS,("B1B-P001","B1b","Роль","Салфетка","салфетка","","multi_item",""))),
    ]
    queries = [
        dict(zip(QUERY_FIELDS,("B2-P001","B2-P001","B2","стакан 100","pilot"))),
        dict(zip(QUERY_FIELDS,("B1A-P001","B2-P001","B1a","стакан 100","pilot"))),
        dict(zip(QUERY_FIELDS,("B1B-P001","B1B-P001","B1b","салфетка","pilot"))),
    ]
    csv_file(dataset/"pilot_needs.csv",NEED_FIELDS,needs)
    csv_file(dataset/"pilot_queries.csv",QUERY_FIELDS,queries)
    manifest = {"format_version":1,"stage":"pilot_unlabelled","catalog_snapshot_expected_sha256":sha256(snapshot),
                "counts":{"queries":3,"need_ids":2,"distinct_query_strings":2,"B2":1,"B1a":1,"B1b":1},
                "files":{}}
    def update():
        for path in (dataset/"pilot_needs.csv",dataset/"pilot_queries.csv"):
            manifest["files"][path.name]={"bytes":path.stat().st_size,"sha256":sha256(path)}
        (dataset/"manifest.json").write_text(json.dumps(manifest),encoding="utf-8")
    update()
    return snapshot,dataset,manifest,update,needs,queries


class Base(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name)
        self.snapshot,self.dataset,self.manifest,self.update,self.needs,self.queries=fixture(self.root)
        self.ws=load_workspace(self.snapshot,self.dataset)
        self.path=self.dataset/"annotations.sqlite3"
        self.store=AnnotationStore(self.path,self.ws)
    def tearDown(self):
        self.temp.cleanup()
    def judge(self,pid="p1",label="relevant",pref="not_assessed",evidence="catalog",rationale="Тестовое основание",revision=0,nid="B2-P001"):
        return self.store.judge(nid,pid,label,pref,evidence,rationale,revision)


class LoadTests(Base):
    def test_active_only_and_paired_duplicate_text(self):
        self.assertEqual(len(self.ws.products),3)
        self.assertNotIn("p4",self.ws.products)
        self.assertEqual(len(self.ws.queries["B2-P001"]),2)
    def test_manual_catalog_search_and_group(self):
        ids=self.ws.candidates("B2-P001","catalog",set(),"СТАКАН 200","Посуда")
        self.assertEqual(ids,["p2"])
        self.assertEqual(self.ws.candidates("B2-P001","catalog",set(),"Y2"),["p2"])
    def test_pool_deterministic_and_no_archived(self):
        self.assertEqual(self.ws.pools,load_workspace(self.snapshot,self.dataset).pools)
        self.assertIn("p1",self.ws.pools["B2-P001"])
        self.assertNotIn("p4",self.ws.pools["B2-P001"])
    def test_tampered_dataset(self):
        with (self.dataset/"pilot_queries.csv").open("a") as f:f.write("\n")
        with self.assertRaises(ResearchError):load_workspace(self.snapshot,self.dataset)
    def test_wrong_expected_snapshot(self):
        self.manifest["catalog_snapshot_expected_sha256"]="0"*64;self.update()
        with self.assertRaises(ResearchError):load_workspace(self.snapshot,self.dataset)
    def test_tampered_snapshot(self):
        with self.snapshot.open("a") as f:f.write(" ")
        with self.assertRaises(ResearchError):load_workspace(self.snapshot,self.dataset)
    def test_orphan_query(self):
        self.queries[0]["need_id"]="unknown"
        csv_file(self.dataset/"pilot_queries.csv",QUERY_FIELDS,self.queries);self.update()
        with self.assertRaises(ResearchError):load_workspace(self.snapshot,self.dataset)
    def test_unpaired_sources(self):
        self.queries[1]["query_source"]="B2"
        csv_file(self.dataset/"pilot_queries.csv",QUERY_FIELDS,self.queries);self.update()
        with self.assertRaises(ResearchError):load_workspace(self.snapshot,self.dataset)
    def test_manifest_count_mismatch(self):
        self.manifest["counts"]["need_ids"]=3;self.update()
        with self.assertRaises(ResearchError):load_workspace(self.snapshot,self.dataset)
    def test_duplicate_need(self):
        csv_file(self.dataset/"pilot_needs.csv",NEED_FIELDS,self.needs+[self.needs[0]]);self.update()
        with self.assertRaises(ResearchError):load_workspace(self.snapshot,self.dataset)
    def test_invalid_fingerprint_on_resume(self):
        self.needs[0]["notes"]="изменено"
        csv_file(self.dataset/"pilot_needs.csv",NEED_FIELDS,self.needs);self.update()
        other=load_workspace(self.snapshot,self.dataset)
        with self.assertRaises(ResearchError):AnnotationStore(self.path,other)
    def test_path_traversal_manifest(self):
        self.manifest["files"]["../z"]={"bytes":0,"sha256":"0"}
        self.update()
        with self.assertRaises(ResearchError):load_workspace(self.snapshot,self.dataset)


class StoreTests(Base):
    def test_initial_labels(self):
        s=self.store.summary("B2-P001")
        self.assertEqual((s["judged"],s["unjudged"],s["outcome"]),(0,3,"not_established"))
    def test_write_and_resume(self):
        r=self.judge(pref="met")
        self.assertEqual(r["revision"],1)
        s=AnnotationStore(self.path,self.ws).summary("B2-P001")
        self.assertEqual((s["relevant"],s["outcome"]),(1,"has_relevant"))
    def test_unknown_not_negative(self):
        self.judge(label="unknown",evidence="insufficient")
        s=self.store.summary("B2-P001")
        self.assertEqual((s["unknown"],s["not_relevant"],s["outcome"]),(1,0,"not_established"))
    def test_evidence_required(self):
        for evidence,rationale in [("catalog"," "),("","reason"),("insufficient","reason")]:
            with self.subTest(evidence=evidence,rationale=rationale),self.assertRaises(ResearchError):
                self.judge(evidence=evidence,rationale=rationale)
        self.assertEqual(self.store.summary("B2-P001")["judged"],0)
    def test_preferences_only_relevant(self):
        with self.assertRaises(ResearchError):self.judge(label="unknown",pref="met")
        with self.assertRaises(ResearchError):self.judge(nid="B1B-P001",pref="met")
    def test_revision_and_history(self):
        self.judge()
        with self.assertRaises(ConflictError):self.judge(label="not_relevant")
        self.judge(label="not_relevant",revision=1)
        events=self.store.history("B2-P001")
        self.assertEqual(len(events),2)
        self.assertEqual(json.loads(events[0]["old_json"])["label"],"relevant")
        self.assertEqual(json.loads(events[0]["new_json"])["label"],"not_relevant")
    def test_clear_label_preserves_revision(self):
        self.judge()
        r=self.judge(label="unjudged",evidence="",rationale="",revision=1)
        self.assertEqual(r["revision"],2)
        self.assertEqual(self.store.summary("B2-P001")["judged"],0)
        self.assertEqual(len(self.store.history("B2-P001")),2)
    def test_repeat_same_judgment_idempotent(self):
        self.judge()
        r=self.judge(revision=1)
        self.assertEqual(r["revision"],1)
        self.assertEqual(len(self.store.history("B2-P001")),1)
    def test_pin_and_manual_judgment(self):
        self.store.pin("B2-P001","p3")
        self.store.pin("B2-P001","p3")
        self.assertEqual(len(self.store.history("B2-P001")),1)
        self.assertIn("p3",[i["product"]["id"] for i in self.store.list_candidates("B2-P001","pool","","","all",0,25)["items"]])
        self.judge(pid="p3",label="not_relevant")
        self.assertEqual(self.store.summary("B2-P001")["judged"],1)
    def test_incomplete_review_rejected(self):
        for state in ("pool_reviewed","catalog_exhaustive"):
            with self.subTest(state=state),self.assertRaises(ResearchError):
                self.store.review("B2-P001",state,"проверка")
    def test_closed_pool_not_proof_of_no_match(self):
        for pid in self.ws.pools["B2-P001"]:
            self.judge(pid=pid,label="not_relevant")
        s=self.store.review("B2-P001","pool_reviewed","Пул просмотрен.")
        self.assertEqual(s["outcome"],"not_established")
    def test_review_invalidated(self):
        for pid in self.ws.pools["B2-P001"]:
            self.judge(pid=pid,label="not_relevant")
        self.store.review("B2-P001","pool_reviewed","Пул просмотрен.")
        pid=next(iter(self.ws.pools["B2-P001"]))
        self.judge(pid=pid,label="unknown",revision=1)
        self.assertEqual(self.store.summary("B2-P001")["review_state"],"in_progress")
        self.assertEqual(self.store.history("B2-P001")[0]["action"],"review_invalidated")
    def test_exhaustive_no_match(self):
        for pid in self.ws.products:self.judge(pid=pid,label="not_relevant")
        s=self.store.review("B2-P001","catalog_exhaustive","Все позиции просмотрены.")
        self.assertEqual(s["outcome"],"no_relevant_confirmed")
    def test_exhaustive_unknown_not_no_match(self):
        for pid in self.ws.products:self.judge(pid=pid,label="unknown" if pid=="p2" else "not_relevant")
        self.assertEqual(self.store.review("B2-P001","catalog_exhaustive","Все позиции просмотрены.")["outcome"],"not_established")
    def test_archived_rejected(self):
        with self.assertRaises(KeyError):self.judge(pid="p4")
    def test_export_coverage_and_checksums(self):
        self.judge()
        self.judge(pid="p2",label="unknown")
        with zipfile.ZipFile(io.BytesIO(self.store.export())) as z:
            m=json.loads(z.read("manifest.json"))
            for name,entry in m["files"].items():
                self.assertEqual(hashlib.sha256(z.read(name)).hexdigest(),entry["sha256"])
            q=list(csv.DictReader(io.StringIO(z.read("qrels.csv").decode()),delimiter=";"))
            self.assertEqual({r["label"] for r in q},{"relevant","unknown"})
            self.assertEqual(m["counts"]["judgments"],2)
            self.assertIn("pool.csv",z.namelist())
            self.assertIn("events.jsonl",z.namelist())
    def test_filter_and_pagination(self):
        self.judge()
        data=self.store.list_candidates("B2-P001","catalog","","","unjudged",0,1)
        self.assertEqual(data["total"],2)
        self.assertEqual(len(data["items"]),1)


class QuickStoreTests(Base):
    nid = "B2-P001"

    def items(self, *ids, revision=0):
        return [{"product_id": pid, "expected_revision": revision} for pid in ids]

    def quick(self, items, label="not_relevant", pref="not_assessed",
              evidence="catalog", rationale="Другой тип товара.", nid=None):
        return self.store.judge_many(nid or self.nid, items, label, pref, evidence, rationale)

    def test_batch_is_explicit_and_unselected_unchanged(self):
        r=self.quick(self.items("p2","p3"))
        self.assertEqual((r["count"],r["summary"]["not_relevant"],r["summary"]["unjudged"]),(2,2,1))
        events=self.store.history(self.nid)
        self.assertEqual(len(events),2)
        self.assertEqual({e["action"] for e in events},{"quick_judgment"})
        self.assertEqual({json.loads(e["new_json"])["batch_id"] for e in events},{r["batch_id"]})
        self.assertEqual({e["product_id"] for e in events},{"p2","p3"})

    def test_existing_judgment_protected_and_batch_atomic(self):
        original=self.judge(pid="p2")
        before=self.store.history(self.nid)
        with self.assertRaises(ConflictError):
            self.quick([*self.items("p1"),*self.items("p2",revision=1)])
        self.assertEqual(self.store.summary(self.nid)["judged"],1)
        self.assertEqual(self.store.history(self.nid),before)
        rows=self.store.list_candidates(self.nid,"catalog","","","all",0,10)["items"]
        self.assertEqual(next(x for x in rows if x["product"]["id"]=="p2")["judgment"],original)

    def test_stale_revision_rolls_back_first_row(self):
        self.judge(pid="p2",label="unjudged")
        before=self.store.history(self.nid)
        with self.assertRaises(ConflictError):self.quick(self.items("p1","p2"))
        self.assertEqual(self.store.summary(self.nid)["judged"],0)
        self.assertEqual(self.store.history(self.nid),before)

    def test_duplicate_invalid_and_archived_rejected(self):
        for entries in ([], self.items("p1","p1"), self.items("p1")*101):
            with self.subTest(entries=len(entries)),self.assertRaises(ResearchError):self.quick(entries)
        with self.assertRaises(KeyError):self.quick(self.items("p1","p4"))
        self.assertEqual(self.store.summary(self.nid)["judged"],0)

    def test_unknown_not_negative_or_confirmed_absence(self):
        r=self.quick(self.items("p1","p2","p3"),label="unknown",evidence="insufficient")
        self.assertEqual((r["summary"]["unknown"],r["summary"]["not_relevant"]),(3,0))
        self.assertEqual(r["summary"]["outcome"],"not_established")

    def test_batch_rejects_bad_evidence_preference_rationale(self):
        for kwargs in ({"evidence":"insufficient"},{"rationale":" "},{"pref":"met"},{"label":"unjudged"}):
            with self.subTest(kwargs=kwargs),self.assertRaises(ResearchError):self.quick(self.items("p1","p2"),**kwargs)
        self.assertEqual(self.store.summary(self.nid)["judged"],0)

    def test_undo_restores_unjudged_and_keeps_history(self):
        self.judge(pid="p1",label="unjudged",rationale="Прежний комментарий")
        r=self.quick([*self.items("p1",revision=1),*self.items("p2")])
        undone=self.store.undo_batch(self.nid,r["batch_id"])
        self.assertEqual((undone["count"],undone["summary"]["judged"]),(2,0))
        rows=self.store.list_candidates(self.nid,"catalog","","","all",0,10)["items"]
        old=next(x for x in rows if x["product"]["id"]=="p1")["judgment"]
        self.assertEqual((old["label"],old["rationale"],old["revision"]),("unjudged","Прежний комментарий",3))
        self.assertEqual(len([e for e in self.store.history(self.nid) if e["action"]=="quick_undo"]),2)
        with self.assertRaises(ConflictError):self.store.undo_batch(self.nid,r["batch_id"])

    def test_undo_conflict_atomic(self):
        r=self.quick(self.items("p1","p2"))
        self.judge(pid="p2",revision=1)
        with self.assertRaises(ConflictError):self.store.undo_batch(self.nid,r["batch_id"])
        self.assertEqual(self.store.summary(self.nid)["judged"],2)
        self.assertEqual(self.store.summary(self.nid)["not_relevant"],1)

    def test_undo_other_need_forbidden(self):
        r=self.quick(self.items("p1"))
        with self.assertRaises(ConflictError):self.store.undo_batch("B1B-P001",r["batch_id"])
        self.assertEqual(self.store.summary(self.nid)["judged"],1)

    def test_completed_review_invalidated_on_undo(self):
        r=self.quick(self.items("p1","p2","p3"))
        self.store.review(self.nid,"catalog_exhaustive","Все проверены.")
        self.assertEqual(self.store.undo_batch(self.nid,r["batch_id"])["summary"]["review_state"],"in_progress")

    def test_resume_legacy_judgments_and_export(self):
        original=self.judge(pid="p1")
        self.store=AnnotationStore(self.path,self.ws)
        r=self.quick(self.items("p2","p3"))
        self.store.undo_batch(self.nid,r["batch_id"])
        with zipfile.ZipFile(io.BytesIO(self.store.export())) as z:
            q=list(csv.DictReader(io.StringIO(z.read("qrels.csv").decode()),delimiter=";"))
            self.assertEqual(len(q),1)
            self.assertEqual((q[0]["product_id"],q[0]["label"],q[0]["revision"]),(original["product_id"],original["label"],"1"))



class WebTests(Base):
    def setUp(self):
        super().setUp()
        self.client=TestClient(create_app(self.ws,self.store),base_url="http://127.0.0.1:8765")
        self.uri="/api/needs/B2-P001/judgments/p1"
        self.headers={"X-Annotation-Client":"local","Origin":"http://127.0.0.1:8765"}
        self.body={"label":"relevant","preference":"met","evidence_type":"catalog","rationale":"Тест","expected_revision":0}
    def tearDown(self):
        self.client.close();super().tearDown()
    def test_assets_and_headers(self):
        for url in ("/","/app.js","/style.css"):
            r=self.client.get(url)
            self.assertEqual(r.status_code,200)
            self.assertEqual(r.headers["cache-control"],"no-store")
            self.assertIn("frame-ancestors 'none'",r.headers["content-security-policy"])
    def test_overview_and_candidate_api(self):
        r=self.client.get("/api/overview")
        self.assertEqual(r.json()["products"],3)
        rows=self.client.get("/api/needs/B2-P001/candidates?mode=catalog&query=200").json()["items"]
        self.assertEqual(rows[0]["product"]["id"],"p2")
        self.assertNotIn("score",rows[0])
    def test_save_and_conflict(self):
        self.assertEqual(self.client.put(self.uri,json=self.body,headers=self.headers).status_code,200)
        self.assertEqual(self.client.put(self.uri,json=self.body,headers=self.headers).status_code,409)
    def test_required_mutation_header_and_origin(self):
        self.assertEqual(self.client.put(self.uri,json=self.body).status_code,403)
        self.assertEqual(self.client.put(self.uri,json=self.body,headers={**self.headers,"Origin":"http://other.example"}).status_code,403)
        self.assertEqual(self.store.summary("B2-P001")["judged"],0)
    def test_bad_host(self):
        self.assertEqual(self.client.get("/api/overview",headers={"Host":"external.example"}).status_code,400)
    def test_validation(self):
        self.assertEqual(self.client.put(self.uri,json={**self.body,"expected_revision":"0"},headers=self.headers).status_code,422)
        self.assertEqual(self.client.get("/api/needs/B2-P001/candidates?limit=999").status_code,422)
        self.assertEqual(self.client.get("/api/needs/bogus").status_code,404)
    def test_review_and_export_http(self):
        self.assertEqual(self.client.put("/api/needs/B2-P001/review",json={"state":"pool_reviewed","rationale":"test"},headers=self.headers).status_code,400)
        r=self.client.get("/api/export")
        self.assertEqual(r.status_code,200)
        self.assertTrue(zipfile.is_zipfile(io.BytesIO(r.content)))


    def test_quick_api_and_undo(self):
        uri="/api/needs/B2-P001/quick-judgments"
        body={"items":[{"product_id":"p1","expected_revision":0},{"product_id":"p2","expected_revision":0}],
              "label":"unknown","evidence_type":"insufficient","rationale":"Нет подтверждения"}
        self.assertEqual(self.client.post(uri,json=body).status_code,403)
        self.assertEqual(self.client.post(uri,json=body,headers={**self.headers,"Origin":"http://bad.example"}).status_code,403)
        response=self.client.post(uri,json=body,headers=self.headers)
        self.assertEqual(response.status_code,200)
        result=response.json()
        self.assertEqual(result["summary"]["unknown"],2)
        self.assertEqual(self.client.post(uri,json=body,headers=self.headers).status_code,409)
        undo=uri+"/"+result["batch_id"]+"/undo"
        self.assertEqual(self.client.post(undo).status_code,403)
        self.assertEqual(self.client.post(undo,headers=self.headers).json()["summary"]["judged"],0)

    def test_quick_api_schema_validation(self):
        uri="/api/needs/B2-P001/quick-judgments"
        body={"items":[{"product_id":"p1","expected_revision":"0"}],"label":"unknown",
              "evidence_type":"insufficient","rationale":"Нет подтверждения"}
        self.assertEqual(self.client.post(uri,json=body,headers=self.headers).status_code,422)
        self.assertEqual(self.client.post(uri,json={**body,"items":[]},headers=self.headers).status_code,422)
        self.assertEqual(self.store.summary("B2-P001")["judged"],0)

    def test_quick_controls_present(self):
        html=self.client.get("/").text
        for control in ("select-page","batch-relevant","batch-not_relevant","batch-unknown","undo-quick","quick-reason","quick-unknown-reason","quick-evidence"):
            self.assertIn('id="'+control+'"',html)


if __name__=="__main__":
    unittest.main()
