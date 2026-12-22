"""Synthetic report rows only: pagination, selection, privacy and unchanged pilot."""
from datetime import date
import json
from unittest.mock import patch, Mock
from urllib.parse import parse_qs, urlparse

from test_annotation import Base
from test_stage0 import FakeResponse
from fuzzy_search_research.client import ReadOnlyClient, ResearchError
from fuzzy_search_research.validation_sales import (
    collect_sales, project, sample_sales, select_sales_anchors, windows,
)

END = date(2026, 12, 20)


def row(pid, q=10, amount=1000, returns=0, kind="product", unit="шт"):
    return {"assortment": {"meta": {"type": kind, "href": f"https://api.moysklad.ru/api/remap/1.2/entity/{kind}/{pid}"},
                           "name": "PRIVATE", "uom": {"name": unit}},
            "sellQuantity": q, "returnQuantity": returns,
            "sellSum": amount, "returnSum": 0, "profit": 1999, "sellCostSum": 11}


class FakeReport:
    def __init__(self, data):
        self.data = data
        self.calls = []

    def profit_page(self, start, end, size, offset):
        self.calls.append((start, end, size, offset))
        rs = self.data[start]
        return len(rs), rs[offset:offset+size]


class SalesTests(Base):
    def archive(self):
        for pid in self.ws.pools["B2-P001"]:
            self.judge(pid=pid, label="relevant" if pid == "p1" else "not_relevant")
        self.store.review("B2-P001", "pool_reviewed", "Тест.")
        p = self.root/"archive.zip"
        p.write_bytes(self.store.export())
        return p

    def fake(self, rows):
        return FakeReport({start: rows for start, _ in windows(END)})

    def test_api_query_only_get(self):
        client = ReadOnlyClient("test-secret", retries=0)
        with patch.object(client._opener, "open", return_value=FakeResponse({"meta":{"size":0},"rows":[]})) as opened:
            client.profit_page(date(2026,9,22),date(2026,10,21),100,0)
        req = opened.call_args.args[0]
        self.assertEqual(req.get_method(), "GET")
        self.assertEqual(urlparse(req.full_url).path, "/api/remap/1.2/report/profit/byproduct")
        self.assertEqual(parse_qs(urlparse(req.full_url).query)["momentFrom"], ["2026-09-22 00:00:00"])
        self.assertEqual(parse_qs(urlparse(req.full_url).query)["momentTo"], ["2026-10-21 23:59:59"])

    def test_projection_privacy_and_validation(self):
        pid, stats = project(row("p1", q=6.5, returns=2.1))
        self.assertEqual(pid, "p1")
        self.assertEqual(stats, {"unit":"шт", "quantity":"4.4", "amount":"1000"})
        self.assertIsNone(project(row("x", kind="service")))
        for key in ("sellQuantity", "returnQuantity", "sellSum", "returnSum"):
            r = row("p1")
            del r[key]
            with self.assertRaises(ResearchError):
                project(r)
        r = row("p1")
        r["assortment"]["meta"]["href"] = "https://example.com/api/remap/1.2/entity/product/p1"
        with self.assertRaises(ResearchError):
            project(r)
        with self.assertRaises(ResearchError):
            project(row("p1", q=float("nan")))

    def test_windows_pagination_and_intersection(self):
        self.assertEqual(windows(END)[0][0],date(2026,9,22))
        self.assertEqual(windows(END)[-1][-1],END)
        fake = self.fake([row("p1"),row("p3"),row("missing"),row("a",kind="service")])
        periods = collect_sales(fake,self.ws,END,page_size=2)
        self.assertEqual(len(fake.calls),6)
        for p in periods:
            self.assertEqual(set(p["products"]),{"p1","p3"})
            self.assertEqual(p["counts"], {"matched_active_snapshot":2,"outside_active_snapshot":1,"non_product":1})
        self.assertNotIn("PRIVATE",json.dumps(periods))

    def test_duplicate_and_incomplete(self):
        with self.assertRaisesRegex(ResearchError,"Повторный"):
            collect_sales(self.fake([row("p1"),row("p1")]),self.ws,END,1)
        fake = Mock()
        fake.profit_page.return_value = (2, [])
        with self.assertRaisesRegex(ResearchError,"неполная"):
            collect_sales(fake,self.ws,END)

    def test_scope_activity_pilot_and_diversity(self):
        ws = Mock()
        ws.products = {
            "pilot":{"name":"Товар 1","pathName":"Группа A"},
            "dup":{"name":"товар 1","pathName":"Группа B"},
            "other":{"name":"Товар 2","pathName":"Группа A"},
            "more":{"name":"Товар 3","pathName":"Группа A"},
            "old":{"name":"Товар 4","pathName":"НЕ РАБОЧИЕ ТОВАРЫ/Подгруппа"},
            "menu":{"name":"Товар 5","pathName":"Ресторан Тест/Меню"},
            "service":{"name":"Товар 6","pathName":"01. Услуги тестовой группы"},
            "rare":{"name":"Товар 7","pathName":"Группа C"},
            "not_recent":{"name":"Товар 8","pathName":"Группа D"},
            "diff":{"name":"Товар 9","pathName":"Группа E"},
            "new":{"name":"Товар 10","pathName":"Группа F"},
        }
        data = {str(start): {pid:stat for pid, stat in [project(row(pid, q=20, amount=100)) for pid in ws.products]}
                for start,_ in windows(END)}
        periods = [{"products":r} for r in data.values()]
        periods[0]["products"].pop("rare")
        periods[1]["products"].pop("rare")
        periods[2]["products"].pop("not_recent")
        periods[0]["products"]["diff"]["unit"]="кг"
        chosen, counts = select_sales_anchors(ws, {"N":{"pilot":"relevant"}}, [], periods)
        self.assertEqual(set(r["product_id"] for r in chosen), {"other","more","new"})
        self.assertEqual(counts["excluded_scope"],3)
        self.assertEqual(counts["excluded_activity"],2)
        self.assertEqual(counts["excluded_changing_unit"],1)
        self.assertEqual(counts["excluded_pilot_product_or_name"],2)
        self.assertEqual(len({r["group"] for r in chosen[:2]}),2)
        self.assertEqual(counts["selected_previously_used_paths"],2)

    def test_export_and_no_overwrite(self):
        archive = self.archive()
        before = archive.read_bytes()
        dest = self.root/"sales"
        fake = self.fake([row("p1"),row("p2"),row("p3")])
        result = sample_sales(self.ws, archive, ["B1B-P001"], dest, fake, END)
        self.assertFalse(result["enough_for_target"])
        self.assertEqual(result["candidates"],2)
        preview = json.loads((dest/"candidate_preview.json").read_text(encoding="utf-8"))
        self.assertEqual(set(preview["anchors"][0]), {"anchor_id","name","group"})
        self.assertNotIn("1000",(dest/"candidate_preview.json").read_text(encoding="utf-8"))
        manifest = json.loads((dest/"anchor_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(set(manifest["anchor_product_ids"].values()),{"p2","p3"})
        self.assertEqual(before,archive.read_bytes())
        with self.assertRaises(ResearchError):
            sample_sales(self.ws, archive, ["B1B-P001"], dest, fake, END)
