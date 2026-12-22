"""Load a frozen catalogue and pilot dataset; generate candidates, never labels."""
from __future__ import annotations

from collections import Counter, defaultdict
import csv
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import unicodedata

from .client import ResearchError
from .snapshot import load_snapshot, sha256

NEED_FIELDS = ("need_id", "need_source", "user_role", "information_need",
               "mandatory_constraints", "optional_preferences", "intent_type", "notes")
QUERY_FIELDS = ("query_id", "need_id", "query_source", "query_raw", "split")
POOL_VERSION = "lexical-pool-v1"
POOL_PER_CHANNEL = 15
LABELS = ("relevant", "not_relevant", "unknown", "unjudged")
ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
STOP = set("найти подобрать покупателю товар товары нужен нужна нужно необходим для под "
           "подходит пригодность подходит фасовка масса упаковка объём объем размер "
           "предпочтительно желательно примерно около от до или без на в с и по "
           "конкретный любой любая производителя бренд производитель обязательный "
           "типовой типичная именно товарный мм см кг гр г мл л шт".split())


def read_csv(path: Path, fields: tuple[str, ...]) -> list[dict]:
    try:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream, delimiter=";")
            if tuple(reader.fieldnames or ()) != fields:
                raise ResearchError(f"Неверные столбцы: {path.name}.")
            rows = list(reader)
        if not rows or any(None in r or None in r.values() for r in rows):
            raise ResearchError(f"Пустой или некорректный CSV: {path.name}.")
        return rows
    except (UnicodeError, OSError, csv.Error):
        raise ResearchError(f"Не удалось прочитать {path.name}.") from None


def normalize(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text)
                               .casefold().replace("ё", "е"), flags=re.UNICODE))


def tokens(text: str) -> set[str]:
    return {t for t in normalize(text).split() if len(t) >= 3 and not t.isdigit() and t not in STOP}


def stable_json(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


@dataclass
class Workspace:
    snapshot_hash: str
    dataset_hash: str
    manifest_hash: str
    provenance_hash: str | None
    needs: dict[str, dict]
    queries: dict[str, list[dict]]
    products: dict[str, dict]
    fingerprint: str
    pools: dict[str, frozenset[str]]
    groups: tuple[str, ...]
    stage: str = "pilot"
    pool_version: str = POOL_VERSION

    def product_order(self, pid: str):
        row = self.products[pid]
        return (normalize(row["name"]), pid)

    def candidates(self, need_id: str, mode: str, manual: set[str], query: str = "",
                   group: str = "") -> list[str]:
        if self.stage == "validation" and mode != "pool":
            raise ResearchError("Независимая разметка ограничена зафиксированным пулом.")
        if mode not in ("pool", "catalog"):
            raise ResearchError("Неизвестный режим подбора.")
        ids = (self.pools[need_id] | manual) if mode == "pool" else self.products.keys()
        terms = normalize(query).split()
        result = []
        for pid in ids:
            row = self.products[pid]
            if group and row["pathName"] != group:
                continue
            haystack = normalize(" ".join(row[k] or "" for k in ("name", "pathName", "code", "article")))
            if all(word in haystack for word in terms):
                result.append(pid)
        return sorted(result, key=self.product_order)


def _verify_manifest(dataset: Path):
    try:
        info = json.loads((dataset / "manifest.json").read_text(encoding="utf-8"))
        files = info["files"]
        if not isinstance(files, dict) or not {"pilot_queries.csv", "pilot_needs.csv"} <= files.keys():
            raise ValueError()
        for name, entry in files.items():
            if not isinstance(name, str) or Path(name).name != name or "/" in name or "\\" in name:
                raise ValueError()
            path = dataset / name
            if (not path.is_file() or path.stat().st_size != entry["bytes"]
                    or sha256(path) != entry["sha256"]):
                raise ResearchError(f"Файл набора изменён или отсутствует: {name}.")
        if info["stage"] != "pilot_unlabelled" or info["format_version"] != 1:
            raise ResearchError("Поддерживается только пилотный набор формата v1.")
        return info
    except (ValueError, KeyError, TypeError, OSError, UnicodeError, AttributeError):
        raise ResearchError("Некорректный manifest.json пилотного набора.") from None


def load_workspace(snapshot: Path, dataset: Path) -> Workspace:
    records, snapshot_info = load_snapshot(snapshot)
    manifest = _verify_manifest(dataset)
    if snapshot_info.get("scope") != "product":
        raise ResearchError("Для пилота требуется снимок product.")
    if manifest.get("catalog_snapshot_expected_sha256") != snapshot_info["sha256"]:
        raise ResearchError("Снимок не соответствует ожидаемой SHA-256 пилота. Не смешивайте версии.")
    products = {}
    counts = Counter()
    for r in records:
        if (not isinstance(r, dict) or not isinstance(r.get("id"), str) or not r["id"]
                or not ID_PATTERN.fullmatch(r["id"]) or not isinstance(r.get("name"), str)
                or not r["name"].strip() or type(r.get("archived")) is not bool
                or r.get("type") != "product"
                or any(r.get(k) is not None and not isinstance(r[k], str)
                       for k in ("code", "article", "pathName"))):
            raise ResearchError("Некорректная запись каталога product.")
        counts["archived" if r["archived"] else "active"] += 1
        if not r["archived"]:
            products[r["id"]] = {k: r.get(k) for k in ("id", "name", "pathName", "code", "article")}
    if not products or any(counts[k] != snapshot_info.get("counts", {}).get(k) for k in ("active", "archived")):
        raise ResearchError("Активная/архивная численность не соответствует манифесту.")

    needs, queries = {}, defaultdict(list)
    need_rows = read_csv(dataset / "pilot_needs.csv", NEED_FIELDS)
    query_rows = read_csv(dataset / "pilot_queries.csv", QUERY_FIELDS)
    for r in need_rows:
        nid = r["need_id"]
        if (not ID_PATTERN.fullmatch(nid) or nid in needs
                or r["need_source"] not in ("B2", "B1b")
                or r["intent_type"] not in ("multi_item", "known_item", "unsure")
                or not all(r[k].strip() for k in ("information_need", "mandatory_constraints", "user_role"))):
            raise ResearchError("Некорректная или повторная информационная потребность.")
        needs[nid] = r
    seen = set()
    for r in query_rows:
        qid, nid, source = r["query_id"], r["need_id"], r["query_source"]
        if (not ID_PATTERN.fullmatch(qid) or qid in seen or nid not in needs
                or source not in ("B2", "B1a", "B1b") or r["split"] != "pilot"
                or not r["query_raw"].strip()):
            raise ResearchError("Некорректный, повторный или несвязанный запрос.")
        seen.add(qid)
        queries[nid].append(r)
    for nid, need in needs.items():
        expected = ["B1a", "B2"] if need["need_source"] == "B2" else ["B1b"]
        if sorted(q["query_source"] for q in queries[nid]) != expected:
            raise ResearchError("Нарушена связь B1a/B2 или B1b с потребностью.")
    actual = {"queries": len(query_rows), "need_ids": len(needs),
              "distinct_query_strings": len({r["query_raw"] for r in query_rows}),
              **Counter(r["query_source"] for r in query_rows)}
    try:
        if any(manifest["counts"][key] != value for key, value in actual.items()):
            raise ResearchError("Численность пилота не совпадает с манифестом.")
    except (KeyError, TypeError):
        raise ResearchError("В манифесте нет численности пилота.") from None

    snapshot_hash = snapshot_info["sha256"]
    dataset_hash = hashlib.sha256(stable_json({
        k: sha256(dataset / k) for k in ("pilot_needs.csv", "pilot_queries.csv")
    })).hexdigest()
    fingerprint = hashlib.sha256(stable_json({
        "snapshot": snapshot_hash, "dataset": dataset_hash, "catalog_scope": "active_product",
        "pool_version": POOL_VERSION
    })).hexdigest()
    provenance = dataset / "generation_metadata.json"
    provenance_hash = sha256(provenance) if provenance.name in manifest["files"] else None
    ws = Workspace(snapshot_hash, dataset_hash, sha256(dataset / "manifest.json"),
                   provenance_hash, needs, dict(queries), products, fingerprint, {},
                   tuple(sorted({r["pathName"] for r in products.values() if r["pathName"]}, key=normalize)))
    ws.pools = build_pools(ws)
    return ws


def build_pools(ws: Workspace) -> dict[str, frozenset[str]]:
    """Union of three deliberately simple channels. No automatic relevance."""
    names = {pid: tokens(r["name"]) for pid, r in ws.products.items()}
    paths = {pid: tokens(r["pathName"] or "") for pid, r in ws.products.items()}
    # Inverted index limits broad prefix matching; ID is stable tie-break.
    inverted = defaultdict(set)
    prefixes = defaultdict(set)
    path_index = defaultdict(set)
    for pid, ts in names.items():
        for t in ts:
            inverted[t].add(pid)
            if len(t) >= 4:
                prefixes[t[:4]].add(pid)
    for pid, ts in paths.items():
        for t in ts:
            path_index[t].add(pid)

    def top(scores: Counter):
        return sorted(scores, key=lambda pid: (-scores[pid], pid))[:POOL_PER_CHANNEL]

    pools = {}
    for nid, need in ws.needs.items():
        terms = tokens(" ".join([need["information_need"], need["mandatory_constraints"],
                                 *(q["query_raw"] for q in ws.queries[nid])]))
        exact, prefix, category = Counter(), Counter(), Counter()
        for t in sorted(terms):
            exact.update(inverted[t])
            if len(t) >= 4:
                prefix.update(prefixes[t[:4]])
            category.update(path_index[t])
        pools[nid] = frozenset(top(exact) + top(prefix) + top(category))
    return pools
