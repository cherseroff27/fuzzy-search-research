"""End-to-end independent test on tiny synthetic data, never real inputs."""
import copy
import json
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient

from test_annotation import Base
from fuzzy_search_research.annotation_store import AnnotationStore
from fuzzy_search_research.annotation_web import create_app
from fuzzy_search_research.client import ResearchError
from fuzzy_search_research.hybrid import HYBRID
from fuzzy_search_research.pilot_experiment import digest
from fuzzy_search_research.snapshot import sha256
from fuzzy_search_research.validation_experiment import (prepare,load_validation,evaluate_validation,paired_bounds,ALL_METHODS)
from fuzzy_search_research.validation_sales import POLICY


class ValidationTests(Base):
    def setup_inputs(self):
        for pid in self.ws.pools["B2-P001"]:
            self.judge(pid=pid,label="relevant" if pid=="p1" else "not_relevant")
        self.store.review("B2-P001","pool_reviewed","Тест.")
        archive=self.root/"pilot.zip";archive.write_bytes(self.store.export())
        seed=self.root/"seed";seed.mkdir()
        preview={"anchors":[{"anchor_id":"S001","name":self.ws.products["p3"]["name"],"group":self.ws.products["p3"]["pathName"]}]}
        p=seed/"candidate_preview.json";p.write_text(json.dumps(preview),encoding="utf-8")
        manifest={"policy":POLICY,"snapshot_sha256":self.ws.snapshot_hash,"pilot_dataset_sha256":self.ws.dataset_hash,
                  "candidate_preview":digest(p.read_bytes()),"pilot_annotation_sha256":sha256(archive),
                  "pilot_excluded_needs":["B1B-P001"],"anchor_product_ids":{"S001":"p3"}}
        (seed/"anchor_manifest.json").write_text(json.dumps(manifest),encoding="utf-8")
        draft={"schema":1,"stage":"validation_scenario_draft","generation":{},
               "candidate_preview_sha256":sha256(p),"scenarios":[{"anchor_id":"S001","variant_class":"typo",
               "user_role":"Эксперт","information_need":"Красная салфетка","mandatory_constraints":"Красная салфетка",
               "optional_preferences":"","intent_type":"multi_item","query_natural":"красная салфетка",
               "query_variant":"красная салфтека"}],"decisions":[{"anchor_id":"S001","decision":"selected","reason":""}]}
        dp=self.root/"draft.json";dp.write_text(json.dumps(draft),encoding="utf-8")
        return archive,seed,dp

    def test_end_to_end_and_blinding(self):
        archive,seed,dp=self.setup_inputs()
        run=self.root/"validation"
        with patch("fuzzy_search_research.validation_experiment.TARGET",1),patch("fuzzy_search_research.validation_experiment.CLASSES",("typo",)),patch("fuzzy_search_research.validation_experiment.BOOTSTRAP_N",20):
            with self.assertRaises(ResearchError):prepare(self.ws,archive,seed,dp,run)
            self.assertFalse(run.exists())
            result=prepare(self.ws,archive,seed,dp,run,confirmed=True)
            self.assertEqual(result["queries"],2)
            ws,m,r=load_validation(self.ws,run)
            self.assertIn("p3",ws.pools["V-S001"])
            self.assertEqual(set(r),set(ALL_METHODS))
            self.assertEqual(set(m["timing"]),set(ALL_METHODS))
            with self.assertRaises(ResearchError): AnnotationStore(self.path,ws)
            store=AnnotationStore(run/"annotations.sqlite3",ws)
            with TestClient(create_app(ws,store),base_url="http://localhost") as client:
                self.assertEqual(client.get("/compare").status_code,404)
                self.assertEqual(client.get("/api/compare/live?q=abc").status_code,404)
                self.assertEqual(client.get("/api/overview").json()["stage"],"validation")
                self.assertEqual(client.get("/api/needs/V-S001/candidates?mode=catalog").status_code,400)
                self.assertNotIn("score",client.get("/api/needs/V-S001/candidates").text)
            ex=run/"incomplete.zip";ex.write_bytes(store.export())
            with self.assertRaises(ResearchError):evaluate_validation(self.ws,run,ex,self.root)
            for pid in ws.pools["V-S001"]:
                store.judge("V-S001",pid,"relevant" if pid=="p3" else "not_relevant",
                            "not_assessed","catalog","Синтетический тест",0)
            store.review("V-S001","pool_reviewed","Тест")
            ex=run/"complete.zip";ex.write_bytes(store.export())
            evaluated=evaluate_validation(self.ws,run,ex,self.root)
            self.assertEqual(evaluated["anchor_labels"],{"relevant":1})
            self.assertEqual(evaluated["queries"],2)
            (run/"rankings.json").write_text("{}")
            with self.assertRaises(ResearchError):load_validation(self.ws,run)

    def test_invalid_preview_or_pilot_query(self):
        archive,seed,dp=self.setup_inputs()
        with patch("fuzzy_search_research.validation_experiment.TARGET",1),patch("fuzzy_search_research.validation_experiment.CLASSES",("typo",)):
            d=json.loads(dp.read_text());d["scenarios"][0]["query_natural"]="стакан 100"
            dp.write_text(json.dumps(d))
            with self.assertRaises(ResearchError):prepare(self.ws,archive,seed,dp,self.root/"v",confirmed=True)
            self.assertFalse((self.root/"v").exists())
            d["scenarios"][0]["query_natural"]="салфетка красная";d["candidate_preview_sha256"]="0"*64
            dp.write_text(json.dumps(d))
            with self.assertRaises(ResearchError):prepare(self.ws,archive,seed,dp,self.root/"v",confirmed=True)

    def test_paired_bounds(self):
        ws=copy.copy(self.ws)
        ws.needs={"n":{}};ws.queries={"n":[{"query_id":"a"},{"query_id":"b"}]}
        h=lambda pid:[{"product_id":pid}]
        ranks={HYBRID:{"a":h("p1"),"b":h("p2")},"token_set":{"a":h("p3"),"b":h("p3")}}
        report=paired_bounds(ws,ranks,{"n":{"p1":"relevant","p2":"unknown","p3":"not_relevant"}})
        self.assertEqual(report["lower"],.5)
        self.assertEqual(report["upper"],1)
        self.assertEqual(report["conservative_bootstrap_95"],[.5,1])
