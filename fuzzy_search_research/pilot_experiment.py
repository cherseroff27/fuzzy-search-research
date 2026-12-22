"""Private, frozen pilot rankings, incomplete-judgment metrics and blind expansion."""
from collections import Counter, defaultdict
from contextlib import closing
import csv
import hashlib
import io
import json
import math
from pathlib import Path
import platform
import random
import sqlite3
import statistics
import subprocess
import time
import zipfile

import rapidfuzz

from . import __version__
from .annotation_data import POOL_VERSION
from .annotation_store import AnnotationStore, SCHEMA_VERSION
from .annotation_correction import _backup
from .client import ResearchError
from .search import METHODS, PARAMETERS, NORMALIZATION, Ranker, prepare_documents
from .snapshot import sha256, utc_now

K = 10
SEED = 42
EXPORT_FILES = ("qrels.csv", "need_status.csv", "pool.csv", "events.jsonl")
RUN_FILES = ("rankings.json", "metrics.json", "pool_additions.json")


def require(ok, message):
    if not ok:
        raise ResearchError(message)


def identity(ws):
    return {"fingerprint": ws.fingerprint, "snapshot_sha256": ws.snapshot_hash,
            "dataset_sha256": ws.dataset_hash, "source_manifest_sha256": ws.manifest_hash,
            "provenance_sha256": ws.provenance_hash, "pool_version": ws.pool_version}


def digest(data):
    return {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}


def csv_rows(data, fields):
    reader = csv.DictReader(io.StringIO(data.decode("utf-8")), delimiter=";")
    require(tuple(reader.fieldnames or ()) == fields, "Неверные поля CSV экспорта.")
    rows = list(reader)
    require(all(None not in row and None not in row.values() for row in rows), "Некорректный CSV.")
    return rows


def load_export(ws, path):
    """Validate identities, set membership, counts, completion and checksums."""
    try:
        # Hash the same bytes actually parsed, including the ZIP container.
        raw = path.read_bytes()
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            require(sorted(z.namelist()) == sorted((*EXPORT_FILES, "manifest.json")),
                    "Некорректный состав ZIP.")
            manifest = json.loads(z.read("manifest.json"))
            require(manifest["schema_version"] == 1 and manifest["stage"] == ws.stage
                    and all(manifest[key] == value for key, value in identity(ws).items()),
                    "Экспорт принадлежит другой версии каталога или пилота.")
            content = {name: z.read(name) for name in EXPORT_FILES}
            require(manifest["files"] == {name: digest(data) for name, data in content.items()},
                    "Нарушена контрольная сумма экспорта.")
        pools = defaultdict(set)
        for row in csv_rows(content["pool.csv"], ("need_id", "product_id")):
            nid, pid = row["need_id"], row["product_id"]
            require(nid in ws.needs and pid in ws.products and pid not in pools[nid],
                    "Некорректная или повторная пара пула.")
            pools[nid].add(pid)
        require(all(ws.pools[nid] <= pools[nid] for nid in ws.needs), "Исходный пул неполон.")
        if ws.stage == "validation":
            require(all(pools[nid] == ws.pools[nid] for nid in ws.needs), "Независимый пул изменён.")
        labels = {nid: {} for nid in ws.needs}
        for row in csv_rows(content["qrels.csv"], ("need_id", "product_id", "label", "preference",
                                                    "evidence_type", "rationale", "revision", "updated_utc")):
            nid, pid, label = row["need_id"], row["product_id"], row["label"]
            require(nid in ws.needs and pid in pools[nid] and pid not in labels[nid]
                    and label in ("relevant", "not_relevant", "unknown"), "Некорректная метка.")
            labels[nid][pid] = label
        states = {}
        fields = ("need_id", "pool_size", "pool_judged", "catalog_size", "judged", "unjudged",
                  "relevant", "not_relevant", "unknown", "review_state", "review_rationale",
                  "review_updated_utc", "outcome")
        for row in csv_rows(content["need_status.csv"], fields):
            nid, state = row["need_id"], row["review_state"]
            require(nid in ws.needs and nid not in states and state in
                    ("in_progress", "pool_reviewed", "catalog_exhaustive"), "Некорректное состояние проверки.")
            counts = Counter(labels[nid].values())
            n = len(labels[nid])
            expected = {"pool_size": len(pools[nid]), "pool_judged": n, "catalog_size": len(ws.products),
                        "judged": n, "unjudged": len(ws.products)-n,
                        **{label: counts[label] for label in ("relevant", "not_relevant", "unknown")}}
            require(all(int(row[key]) == val for key, val in expected.items()), "Численность экспорта не совпадает.")
            require(state != "pool_reviewed" or (pools[nid] and n == len(pools[nid])), "Пул не завершён.")
            require(state != "catalog_exhaustive" or n == len(ws.products), "Каталог не завершён.")
            outcome = ("has_relevant" if counts["relevant"] else "no_relevant_confirmed"
                       if state == "catalog_exhaustive" and not counts["unknown"] else "not_established")
            require(row["outcome"] == outcome, "Некорректный итог проверки.")
            states[nid] = state
        require(set(states) == set(ws.needs), "Неполный список потребностей.")
        event_lines = content["events.jsonl"].splitlines()
        for line in event_lines:
            json.loads(line)
        require(manifest["counts"] == {"needs": len(ws.needs), "products": len(ws.products),
                "queries": sum(map(len, ws.queries.values())), "judgments": sum(map(len, labels.values())),
                "events": len(event_lines), "pool_pairs": sum(map(len, pools.values()))},
                "Численность манифеста не совпадает.")
        return labels, states, hashlib.sha256(raw).hexdigest()
    except (ValueError, KeyError, TypeError, AttributeError, OSError, zipfile.BadZipFile, UnicodeError):
        raise ResearchError("Не удалось проверить экспорт разметки.") from None


def query_index(ws):
    return {q["query_id"]: q for rows in ws.queries.values() for q in rows}


def eligible(ws, labels, states, excluded):
    require(set(excluded) <= ws.needs.keys() and len(set(excluded)) == len(excluded),
            "Неизвестная или повторная исключённая потребность.")
    require(all(state != "in_progress" or nid in excluded for nid, state in states.items()),
            "Есть незавершённые потребности: завершите их либо явно исключите.")
    qs = query_index(ws)
    ids = sorted(qid for qid, q in qs.items() if q["need_id"] not in excluded)
    require(bool(ids), "Пустая выборка.")
    positive = [qid for qid in ids if "relevant" in labels[qs[qid]["need_id"]].values()]
    return ids, positive


def query_metrics(ranking, labels):
    """Bounds over possible binary judgments of every unresolved returned pair."""
    values = [labels.get(pid, "unjudged") for pid in ranking[:K]]
    out = {"returned": len(values), "definite": sum(v in ("relevant", "not_relevant") for v in values),
           "unknown": values.count("unknown"), "unjudged": values.count("unjudged")}
    for k in (1, 5, K):
        top = values[:k]
        lo = top.count("relevant")
        hi = len(top) - top.count("not_relevant")
        out.update({f"hit@{k}_lower": int(lo > 0), f"hit@{k}_upper": int(hi > 0),
                    f"precision@{k}_lower": lo/k, f"precision@{k}_upper": hi/k})
    for key, allowed in (("lower", ("relevant",)), ("upper", ("relevant", "unknown", "unjudged"))):
        out[f"mrr@10_{key}"] = next((1/i for i, v in enumerate(values, 1) if v in allowed), 0.0)
    positives = list(labels.values()).count("relevant")
    # Descriptive recall relative ONLY to confirmed positives, not catalogue-wide recall.
    out["recall_known@10"] = values.count("relevant")/positives if positives else None
    return out


def evaluate(ws, rankings, labels, ids, positive, methods=METHODS):
    queries = query_index(ws)
    if ws.stage == "validation":
        cohorts = {"all": ids, "confirmed_positive": positive}
        cohorts.update({src: [qid for qid in ids if queries[qid]["query_source"] == src]
                        for src in ("natural", "variant")})
        for cls in sorted({q["variant_class"] for q in queries.values()}):
            cohorts["paired_class_" + cls] = [qid for qid in ids if queries[qid]["variant_class"] == cls]
    else:
        cohorts = {"all": ids, "initial_positive": positive}
        cohorts.update({src: [qid for qid in ids if queries[qid]["query_source"] == src]
                        for src in ("B2", "B1a", "B1b")})
    report = {}
    for method in methods:
        rows = {qid: query_metrics([hit["product_id"] for hit in rankings[method][qid]],
                                   labels[queries[qid]["need_id"]]) for qid in ids}
        groups = {}
        for name, cohort in cohorts.items():
            n = len(cohort)
            by_need = defaultdict(list)
            for qid in cohort:
                by_need[queries[qid]["need_id"]].append(rows[qid])
            subset = [rows[qid] for qid in cohort]
            returned = sum(r["returned"] for r in subset)
            recall = [r["recall_known@10"] for r in subset if r["recall_known@10"] is not None]
            metrics = {key: statistics.mean(r[key] for r in subset) if n else None
                       for key in next(iter(rows.values())) if key.endswith(("_lower", "_upper"))}
            groups[name] = {"queries": n, "needs": len(by_need), "returned": returned,
                            "unjudged": sum(r["unjudged"] for r in subset),
                            "unknown": sum(r["unknown"] for r in subset),
                            "definite_coverage": sum(r["definite"] for r in subset)/returned if returned else None,
                            **metrics, "recall_known@10": statistics.mean(recall) if recall else None,
                            "recall_known_queries": len(recall),
                            "need_macro_mrr@10_lower": statistics.mean(
                                statistics.mean(r["mrr@10_lower"] for r in group) for group in by_need.values()) if n else None,
                            "need_macro_mrr@10_upper": statistics.mean(
                                statistics.mean(r["mrr@10_upper"] for r in group) for group in by_need.values()) if n else None}
        report[method] = groups
    return report


def additions(ws, rankings, labels):
    queries = query_index(ws)
    pairs = {(queries[qid]["need_id"], hit["product_id"])
             for results in rankings.values() for qid, hits in results.items() for hit in hits
             if hit["product_id"] not in labels[queries[qid]["need_id"]]}
    return [{"need_id": nid, "product_id": pid} for nid, pid in sorted(pairs)]


def write_json(path, obj):
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.write("\n")


def git_version():
    try:
        return {"commit": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True,
                                                  stderr=subprocess.DEVNULL).strip(),
                "dirty": bool(subprocess.check_output(["git", "status", "--porcelain"], text=True))}
    except (OSError, subprocess.SubprocessError):
        return None


def run_pilot(ws, archive, excluded, output_dir, repeats=3):
    require(type(repeats) is int and 1 <= repeats <= 20, "repeats: от 1 до 20.")
    labels, states, archive_hash = load_export(ws, archive)
    ids, positive = eligible(ws, labels, states, excluded)
    qs = query_index(ws)
    t = time.perf_counter_ns()
    docs = prepare_documents((pid, p["name"]) for pid, p in ws.products.items())
    prepare_ms = (time.perf_counter_ns()-t)/1e6
    rankings, timing = {}, {}
    order = ids.copy()
    random.Random(SEED).shuffle(order)
    for method in METHODS:
        t = time.perf_counter_ns()
        ranker = Ranker(method, docs)
        build_ms = (time.perf_counter_ns()-t)/1e6
        # Full warm-up; not measured. Same order on every repeat, no result cache.
        for qid in order:
            ranker.search(qs[qid]["query_raw"], K)
        ranks, samples = {}, []
        for iteration in range(repeats):
            for qid in order:
                t = time.perf_counter_ns()
                hits = ranker.search(qs[qid]["query_raw"], K)
                samples.append((time.perf_counter_ns()-t)/1e6)
                row = [dict(product_id=h.product_id, score=h.score) for h in hits]
                if iteration == 0:
                    ranks[qid] = row
                else:
                    require(row == ranks[qid], "Нестабильное ранжирование.")
        rankings[method] = ranks
        timing[method] = {"build_ms": build_ms, "median_ms": statistics.median(samples),
                          "p95_ms": sorted(samples)[math.ceil(.95*len(samples))-1], "samples": len(samples)}
    metrics = evaluate(ws, rankings, labels, ids, positive)
    pairs = additions(ws, rankings, labels)
    run = output_dir / ("pilot_run_" + utc_now().replace(":", ""))
    run.mkdir(parents=True, exist_ok=False)
    for name, obj in zip(RUN_FILES, (rankings, metrics, pairs)):
        write_json(run/name, obj)
    manifest = {"schema": 1, "stage": "pilot", **identity(ws), "created_utc": utc_now(),
                "annotation_sha256": archive_hash, "software_version": __version__, "git": git_version(),
                "platform": platform.platform(), "python": platform.python_version(),
                "processor": platform.processor(), "rapidfuzz": rapidfuzz.__version__,
                "normalization": NORMALIZATION, "parameters": PARAMETERS, "methods": list(METHODS),
                "top_k": K, "seed": SEED, "repeats": repeats, "excluded_needs": sorted(excluded),
                "queries": ids, "initial_positive_queries": positive,
                "prepare_ms": prepare_ms, "timing": timing,
                "files": {name: digest((run/name).read_bytes()) for name in RUN_FILES}}
    write_json(run/"manifest.json", manifest)
    return {"run": str(run), "queries": len(ids), "initial_positive_queries": len(positive),
            "additional_pairs": len(pairs), "affected_needs": len({r["need_id"] for r in pairs}),
            "metrics": str(run/"metrics.json"), "manifest": str(run/"manifest.json")}


def load_run(ws, run):
    try:
        m = json.loads((run/"manifest.json").read_text(encoding="utf-8"))
        require(m["schema"] == 1 and m["stage"] == "pilot" and m["methods"] == list(METHODS)
                and m["top_k"] == K and all(m[key] == val for key, val in identity(ws).items()),
                "Запуск принадлежит другой версии эксперимента.")
        data = {name: (run/name).read_bytes() for name in RUN_FILES}
        require(m["files"] == {name: digest(raw) for name, raw in data.items()}, "Файл запуска изменён.")
        ranks, pairs = json.loads(data["rankings.json"]), json.loads(data["pool_additions.json"])
        qs = query_index(ws)
        ids = m["queries"]
        require(ids and ids == sorted(set(ids)) and set(ids) ==
                {qid for qid, q in qs.items() if q["need_id"] not in m["excluded_needs"]}
                and set(m["excluded_needs"]) <= ws.needs.keys()
                and set(m["initial_positive_queries"]) <= set(ids)
                and len(set(m["initial_positive_queries"])) == len(m["initial_positive_queries"])
                and set(ranks) == set(METHODS), "Неверная выборка запуска.")
        returned = set()
        for method in METHODS:
            require(set(ranks[method]) == set(ids), "Неполное ранжирование.")
            for qid, hits in ranks[method].items():
                require(len(hits) <= K and len({h["product_id"] for h in hits}) == len(hits)
                        and all(h["product_id"] in ws.products and type(h["score"]) in (int, float)
                                and math.isfinite(h["score"]) and h["score"] > 0 for h in hits)
                        and hits == sorted(hits, key=lambda h: (-h["score"], h["product_id"])),
                        "Некорректное ранжирование.")
                returned.update((qs[qid]["need_id"], h["product_id"]) for h in hits)
        parsed = [(r["need_id"], r["product_id"]) for r in pairs]
        require(parsed == sorted(set(parsed)) and set(parsed) <= returned
                and all(set(r) == {"need_id", "product_id"} for r in pairs), "Некорректное расширение пула.")
        return m, ranks, parsed
    except (ValueError, KeyError, TypeError, OSError, AttributeError):
        raise ResearchError("Не удалось проверить сохранённый запуск.") from None


def reevaluate(ws, run, archive):
    m, ranks, _ = load_run(ws, run)
    labels, states, archive_hash = load_export(ws, archive)
    qs = query_index(ws)
    result = {"stage": "pilot", "evaluation_software_version": __version__,
              "evaluation_git": git_version(), "annotation_sha256": archive_hash,
              "run_manifest_sha256": sha256(run/"manifest.json"),
              "incomplete_needs": sorted({qs[qid]["need_id"] for qid in m["queries"]
                                          if states[qs[qid]["need_id"]] == "in_progress"}),
              "remaining_unjudged_pairs": len(additions(ws, ranks, labels)),
              "metrics": evaluate(ws, ranks, labels, m["queries"], m["initial_positive_queries"])}
    path = run/("evaluation_" + utc_now().replace(":", "") + ".json")
    write_json(path, result)
    return {"evaluation": str(path), "remaining_unjudged_pairs": result["remaining_unjudged_pairs"],
            "incomplete_needs": result["incomplete_needs"]}


def expand(ws, run, database, apply=False):
    """Only add blind candidate pins; never alter a judgment or its revision."""
    _, _, pairs = load_run(ws, run)
    require(database.is_file(), "База разметки не найдена.")
    def pending(con):
        require(dict(con.execute("SELECT key,value FROM metadata")) ==
                {"schema_version": SCHEMA_VERSION, "fingerprint": ws.fingerprint}, "Другая база разметки.")
        pins = set(map(tuple, con.execute("SELECT need_id,product_id FROM pins")))
        # Existing judgments are always pinned. Already pooled pairs need no insertion.
        return [(nid, pid) for nid, pid in pairs if pid not in ws.pools[nid] and (nid, pid) not in pins]
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as con:
            con.execute("BEGIN")
            new = pending(con)
        if not apply:
            return {"mode": "preview", "new_pins": len(new), "affected_needs": len({n for n, _ in new}),
                    "database_modified": False}
        # No constructor/migration: the existing database was validated above.
        with closing(sqlite3.connect(database, timeout=10)) as con, con:
            con.row_factory = sqlite3.Row
            con.execute("BEGIN IMMEDIATE")
            new = pending(con)
            backup = _backup(database) if new else None
            for nid, pid in new:
                con.execute("INSERT INTO pins VALUES (?,?)", (nid, pid))
                AnnotationStore._event(con, nid, pid, "pilot_expansion", None, {"product_id": pid})
            for nid in sorted({n for n, _ in new}):
                AnnotationStore._invalidate_review(con, nid)
        return {"mode": "apply", "new_pins": len(new), "affected_needs": len({n for n, _ in new}),
                "database_modified": bool(new), "backup": str(backup) if backup else None}
    except sqlite3.Error:
        raise ResearchError("Не удалось проверить или атомарно расширить базу разметки.") from None
