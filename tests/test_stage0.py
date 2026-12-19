import gzip
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from fuzzy_search_research.client import (
    ReadOnlyClient, ResearchError, project_catalog_row, probe,
    token_from_environment, validate_page,
)
from fuzzy_search_research.snapshot import collect, write_snapshot, load_snapshot
from fuzzy_search_research.profile import profile, describe


def row(id, name, archived=False, **kw):
    return {"id": id, "name": name, "archived": archived,
            "meta": {"type": "product"}, **kw}


class FakeClient:
    def __init__(self, groups):
        self.groups = groups
        self.calls = []

    def page(self, scope, archived, limit, offset):
        self.calls.append((scope, archived, limit, offset))
        group = self.groups[archived]
        return len(group), group[offset:offset + limit]


class FakeResponse:
    def __init__(self, data):
        self.headers = {"Content-Encoding": "gzip"}
        self.data = gzip.compress(json.dumps(data).encode())

    def read(self):
        return self.data

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass


class ClientTests(unittest.TestCase):
    def test_get_headers_and_gzip(self):
        client = ReadOnlyClient("test-secret", retries=0)
        with patch.object(client._opener, "open", return_value=FakeResponse(
            {"meta": {"size": 1}, "rows": [row("a", "Чай")]}
        )) as opened:
            total, rows = client.page("product", False, 5)
        req = opened.call_args.args[0]
        self.assertEqual(req.get_method(), "GET")
        self.assertIn("filter=archived%3Dfalse", req.full_url)
        self.assertIn("limit=5", req.full_url)
        self.assertEqual(req.get_header("Authorization"), "Bearer test-secret")
        self.assertEqual(total, 1)
        self.assertEqual(rows[0]["name"], "Чай")

    def test_http_error_does_not_print_payload(self):
        client = ReadOnlyClient("test-secret", retries=0)
        err = HTTPError("https://api.moysklad.ru", 401, "test-secret", {}, io.BytesIO(b"private"))
        with patch.object(client._opener, "open", side_effect=err):
            with self.assertRaisesRegex(ResearchError, "HTTP 401") as ctx:
                client.page("product", False)
        self.assertNotIn("test-secret", str(ctx.exception))
        self.assertNotIn("private", str(ctx.exception))

    def test_retry_after_rate_limit(self):
        client = ReadOnlyClient("test-secret", retries=1)
        err = HTTPError("https://api.moysklad.ru", 429, "limited", {"Retry-After": "2"}, io.BytesIO(b""))
        response = FakeResponse({"meta": {"size": 0}, "rows": []})
        with patch.object(client._opener, "open", side_effect=[err, response]) as opened:
            with patch("fuzzy_search_research.client.time.sleep") as sleep:
                self.assertEqual(client.page("product", False), (0, []))
        sleep.assert_called_once_with(2)
        self.assertEqual(opened.call_count, 2)

    def test_no_redirect(self):
        from fuzzy_search_research.client import NoRedirect
        self.assertIsNone(NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.com"))

    def test_privacy_allowlist_and_literal_name(self):
        projected = project_catalog_row(row("a", "  Чай  АБВ  ", salePrices=[100],
                                              stock=200, accountId="secret"), False, "product")
        self.assertEqual(projected["name"], "  Чай  АБВ  ")
        for key in ("salePrices", "stock", "accountId", "meta"):
            self.assertNotIn(key, projected)

    def test_invalid_archive_rejected(self):
        with self.assertRaises(ResearchError):
            project_catalog_row(row("a", "Чай", True), False, "product")

    def test_archive_from_filter_is_flagged(self):
        record = row("a", "Чай")
        record.pop("archived")
        self.assertEqual(project_catalog_row(record, True, "product")["archived_source"], "filter")

    def test_validate_rejects_bad_page(self):
        for invalid in [None, {}, {"meta": {"size": "2"}, "rows": []}]:
            with self.assertRaises(ResearchError):
                validate_page(invalid)

    def test_probe_does_not_expose_names(self):
        fake = FakeClient({False: [row("a", "private-name")], True: []})
        report = probe(fake, "product")
        self.assertEqual(report["groups"][0]["meta_size"], 1)
        self.assertNotIn("private-name", json.dumps(report))
        self.assertEqual(len(fake.calls), 2)

    def test_token_from_dotenv(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / ".env"
            f.write_text("MOYSKLAD_TOKEN=fake-token\n", encoding="utf8")
            with patch.dict(os.environ, {"MOYSKLAD_TOKEN": ""}):
                self.assertEqual(token_from_environment(f), "fake-token")


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeClient({
            False: [row("b", "Товар B"), row("a", "Товар B"), row("c", "Чай 250 г")],
            True: [row("z", "Архив", True)],
        })

    def test_pagination_and_order(self):
        rows, counts = collect(self.fake, "product", 2)
        self.assertEqual([r["id"] for r in rows], ["a", "b", "c", "z"])
        self.assertEqual(counts, {"active": 3, "archived": 1})
        self.assertEqual(self.fake.calls, [("product", False, 2, 0),
            ("product", False, 2, 2), ("product", True, 2, 0)])

    def test_duplicate_id_rejects_snapshot(self):
        fake = FakeClient({False: [row("a", "1"), row("a", "2")], True: []})
        with self.assertRaisesRegex(ResearchError, "Повторный ID"):
            collect(fake, "product", 1)

    def test_size_change_rejects_snapshot(self):
        # Initial page reports two items, second page reports one.
        class Changed:
            def page(self, scope, archived, limit, offset):
                return (2, [row("a", "1")]) if offset == 0 else (1, [])
        with self.assertRaisesRegex(ResearchError, "изменился"):
            collect(Changed(), "product", 1)

    def test_incomplete_page_rejects_snapshot(self):
        class Incomplete:
            def page(self, scope, archived, limit, offset):
                return 2, []
        with self.assertRaisesRegex(ResearchError, "Неполная"):
            collect(Incomplete(), "product", 2)

    def test_snapshot_integrity_and_profile(self):
        with tempfile.TemporaryDirectory() as d:
            data, manifest, info = write_snapshot(self.fake, "product", Path(d), 2)
            rows, verified = load_snapshot(data)
            self.assertEqual(info, verified)
            self.assertTrue(manifest.exists())
            stats = profile(rows, verified)
            self.assertEqual(stats["all"]["positions"], 4)
            self.assertEqual(stats["active"]["exact_duplicate_name_groups"], 1)
            self.assertEqual(stats["active"]["names_with_mixed_cyrillic_latin"], 2)
            self.assertEqual(stats["archived"]["positions"], 1)
            data.write_text("{}", encoding="utf8")
            with self.assertRaisesRegex(ResearchError, "Контрольная сумма"):
                load_snapshot(data)

    def test_empty_profile(self):
        self.assertEqual(describe([])["positions"], 0)
        self.assertIsNone(describe([])["name_length_chars"]["mean"])


if __name__ == "__main__":
    unittest.main()
