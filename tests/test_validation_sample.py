"""Only synthetic anchors; no names or identifiers from real catalogues."""
import hashlib
import json
from unittest.mock import patch, Mock

from test_annotation import Base
from fuzzy_search_research.client import ResearchError
from fuzzy_search_research.validation_sample import select_anchors, sample_validation


class ValidationSampleTests(Base):
    def archive(self):
        for pid in self.ws.pools["B2-P001"]:
            self.judge(pid=pid, label="relevant" if pid == "p1" else "not_relevant")
        self.store.review("B2-P001", "pool_reviewed", "Тест.")
        p = self.root/"archive.zip"
        p.write_bytes(self.store.export())
        return p

    def test_select_excludes_group_name_and_duplicates(self):
        self.ws.products.update({
            "same_group": {"name": "Иная посуда", "pathName": "  посуда "},
            "same_name": {"name": "СИНИЙ тестовый стакан 100 мл", "pathName": "Другая группа"},
            "duplicate": {"name": "Красная тестовая салфетка", "pathName": "Еще группа"},
            "other": {"name": "Тестовый объект 53", "pathName": "Хозяйственное"},
            "unassigned": {"name": "Тестовый объект 54", "pathName": None},
        })
        labels = {"B2-P001": {"p1": "relevant", "p2": "not_relevant"}}
        chosen, _, used = select_anchors(self.ws, labels, [])
        self.assertEqual(used, 1)
        self.assertEqual(len(chosen), 2)
        self.assertTrue({"other"} <= {r["product_id"] for r in chosen})
        self.assertFalse({"p1", "p2", "same_group", "same_name", "unassigned"} &
                         {r["product_id"] for r in chosen})
        self.ws.products = dict(reversed(list(self.ws.products.items())))
        self.assertEqual(chosen, select_anchors(self.ws, labels, [])[0])

    def test_export_and_no_overwrite(self):
        archive = self.archive()
        before = archive.read_bytes()
        dest = self.root/"anchors"
        with patch("fuzzy_search_research.validation_sample.TARGET", 1):
            result = sample_validation(self.ws, archive, ["B1B-P001"], dest)
            self.assertEqual(result["candidates"], 1)
            self.assertFalse(result["search_performed"])
            self.assertFalse(result["judgments_modified"])
            preview = json.loads((dest/"candidate_preview.json").read_text(encoding="utf-8"))
            self.assertEqual(set(preview["anchors"][0]), {"anchor_id", "name", "group"})
            manifest = json.loads((dest/"anchor_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["anchor_product_ids"], {"A001": "p3"})
            self.assertEqual(manifest["pilot_annotation_sha256"], hashlib.sha256(before).hexdigest())
            self.assertEqual(manifest["candidate_preview"]["sha256"],
                             hashlib.sha256((dest/"candidate_preview.json").read_bytes()).hexdigest())
            with self.assertRaises(FileExistsError):
                sample_validation(self.ws, archive, ["B1B-P001"], dest)
        self.assertEqual(before, archive.read_bytes())

    def test_unfinished_and_too_few_fail_before_writing(self):
        archive = self.archive()
        dest = self.root/"anchors"
        with self.assertRaises(ResearchError):
            sample_validation(self.ws, archive, [], dest)
        with self.assertRaises(ResearchError):
            sample_validation(self.ws, archive, ["B1B-P001"], dest)
        self.assertFalse(dest.exists())

    def test_seeded_cap(self):
        ws = Mock()
        ws.products = {f"p{i}": {"name": f"Объект {i}", "pathName": f"Группа {i}"} for i in range(90)}
        chosen, groups, _ = select_anchors(ws, {}, [])
        self.assertEqual(groups, 90)
        self.assertEqual(len(chosen), 60)
        self.assertEqual(len({r["group"] for r in chosen}), 60)
