"""Read-only comparison of validated frozen results and current free-text retrieval."""
import threading
import time

from .client import ResearchError
from .hybrid import HYBRID, HybridRanker
from .pilot_experiment import load_export, load_run, query_index, query_metrics
from .search import METHODS, Ranker, prepare_documents, normalize_name
from .snapshot import sha256

METHOD_NAMES = {"substring": "Подстрока", "levenshtein": "Левенштейн",
                "damerau_levenshtein": "Дамерау — Левенштейн", "jaro_winkler": "Джаро — Винклер",
                "token_set": "Token Set Ratio", "char_tfidf": "Символьный TF-IDF",
                "bm25": "BM25", HYBRID: "Гибрид RRF (пилот)"}


class Comparison:
    def __init__(self, ws, run=None, archive=None):
        if (run is None) != (archive is None):
            raise ResearchError("Для сохранённой выдачи укажите одновременно запуск и экспорт разметки.")
        self.ws = ws
        self.queries = query_index(ws)
        self.manifest = self.rankings = self.labels = self.archive_sha = self.run_sha = None
        if run is not None:
            self.manifest, self.rankings, _ = load_run(ws, run)
            self.labels, _, self.archive_sha = load_export(ws, archive)
            self.run_sha = sha256(run/"manifest.json")
        self.rankers = None
        self.lock = threading.Lock()

    def overview(self):
        queries = [] if self.manifest is None else [
            {key: self.queries[qid][key] for key in ("query_id", "query_source", "query_raw", "need_id")}
            for qid in self.manifest["queries"]]
        return {"products": len(self.ws.products), "snapshot_sha256": self.ws.snapshot_hash,
                "methods": METHOD_NAMES, "queries": queries,
                "frozen": None if self.manifest is None else {
                    "created_utc": self.manifest["created_utc"],
                    "run_manifest_sha256": self.run_sha, "annotation_sha256": self.archive_sha,
                    "software_version": self.manifest["software_version"]}}

    def _render(self, hits, labels=None):
        rows = []
        for rank, hit in enumerate(hits, 1):
            pid = hit["product_id"]
            p = self.ws.products[pid]
            rows.append({"rank": rank, "product_id": pid, "name": p["name"],
                         "path": p.get("pathName") or "", "code": p.get("code") or "",
                         "score": hit["score"],
                         "label": None if labels is None else labels.get(pid, "unjudged")})
        return rows

    def frozen(self, qid):
        if self.manifest is None or qid not in self.manifest["queries"]:
            raise ResearchError("Запрос отсутствует в зафиксированной выдаче.")
        q = self.queries[qid]
        nid = q["need_id"]
        labels = self.labels[nid]
        methods = {}
        for method in METHODS:
            hits = self.rankings[method][qid]
            methods[method] = {"hits": self._render(hits, labels),
                               "metrics": query_metrics([h["product_id"] for h in hits], labels)}
        need = self.ws.needs[nid]
        return {"mode": "frozen", "query_id": qid, "query": q["query_raw"],
                "need": need["information_need"], "mandatory": need["mandatory_constraints"],
                "methods": methods}

    def live(self, raw_query):
        if not normalize_name(raw_query):
            raise ResearchError("Введите непустой запрос с буквами или цифрами.")
        # Lazily build once. Serialize demonstration calls; not a benchmark.
        with self.lock:
            if self.rankers is None:
                docs = prepare_documents((pid, p["name"]) for pid, p in self.ws.products.items())
                self.rankers = {m: Ranker(m, docs) for m in METHODS}
                self.rankers[HYBRID] = HybridRanker(docs, bm25=self.rankers["bm25"],
                                                     char_tfidf=self.rankers["char_tfidf"])
            results = {}
            for method, ranker in self.rankers.items():
                t = time.perf_counter_ns()
                hits = ranker.search(raw_query, 10)
                elapsed = (time.perf_counter_ns()-t)/1e6
                rows = [{"product_id": h.product_id, "score": h.score} for h in hits]
                results[method] = {"hits": self._render(rows), "elapsed_ms": elapsed}
        # Even if this text equals a pilot query, no need/labels are inferred.
        return {"mode": "live", "query": raw_query, "methods": results}
