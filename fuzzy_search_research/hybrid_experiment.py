"""Development-only hybrid comparison, anchored to the frozen, reviewed pilot."""
import math
import platform
import random
import statistics
import time

import rapidfuzz

from . import __version__
from .hybrid import HYBRID, HYBRID_PARAMETERS, HybridRanker
from .pilot_experiment import (K, METHODS, SEED, additions, digest, evaluate, git_version,
                               load_export, load_run, query_index, require, write_json)
from .search import NORMALIZATION, PARAMETERS, Ranker, prepare_documents
from .snapshot import sha256, utc_now

TIMED = ("bm25", "char_tfidf", "token_set", HYBRID)


def run_hybrid_pilot(ws, base, archive, output_dir, repeats=3):
    """Use only the original pilot's top-10 union, evaluated against the final ZIP.

    Fresh full-catalogue retrieval is timed and checked against the frozen
    candidate and baseline IDs. No reranking decisions use labels.
    """
    require(type(repeats) is int and 1 <= repeats <= 20, "repeats: от 1 до 20.")
    manifest, ranks, _ = load_run(ws, base)
    require(manifest.get("normalization") == NORMALIZATION and manifest.get("parameters") == PARAMETERS
            and manifest.get("rapidfuzz") == rapidfuzz.__version__, "Изменилась конфигурация базовых алгоритмов.")
    labels, states, archive_hash = load_export(ws, archive)
    qs = query_index(ws)
    ids, positive = manifest["queries"], manifest["initial_positive_queries"]
    require(all(states[qs[qid]["need_id"]] != "in_progress" for qid in ids),
            "Сначала завершите пилотные пулы.")
    require(not additions(ws, ranks, labels), "Сначала оцените все пары из сохранённых Top-10.")
    t = time.perf_counter_ns()
    docs = prepare_documents((pid, p["name"]) for pid, p in ws.products.items())
    prepare_ms = (time.perf_counter_ns()-t)/1e6
    order = ids.copy()
    random.Random(SEED).shuffle(order)
    expected = {}
    # Use frozen rank lists for quality, without retraining or choosing on labels.
    hybrid = HybridRanker(docs)
    for qid in ids:
        expected[qid] = [
            {"product_id": h.product_id, "score": h.score} for h in hybrid.fuse(
                qs[qid]["query_raw"], [h["product_id"] for h in ranks["bm25"][qid]],
                [h["product_id"] for h in ranks["char_tfidf"][qid]], K)]
    del hybrid
    combined = {**ranks, HYBRID: expected}
    # The hybrid's candidates are a subset of baseline top-10; failure means a bug.
    require(not additions(ws, combined, labels), "Гибрид вышел за пределы проверенных пар.")
    timings = {}
    for method in TIMED:
        t = time.perf_counter_ns()
        ranker = HybridRanker(docs) if method == HYBRID else Ranker(method, docs)
        build_ms = (time.perf_counter_ns()-t)/1e6
        for qid in order:
            ranker.search(qs[qid]["query_raw"], K)
        samples = []
        for _ in range(repeats):
            for qid in order:
                t = time.perf_counter_ns()
                hits = ranker.search(qs[qid]["query_raw"], K)
                samples.append((time.perf_counter_ns()-t)/1e6)
                require([h.product_id for h in hits] ==
                        [h["product_id"] for h in combined[method][qid]],
                        "Текущая выдача не совпадает с зафиксированной; сравнение остановлено.")
        timings[method] = {"build_ms": build_ms, "median_ms": statistics.median(samples),
                           "p95_ms": sorted(samples)[math.ceil(.95*len(samples))-1], "samples": len(samples)}
        del ranker
    metrics = evaluate(ws, combined, labels, ids, positive, (*METHODS, HYBRID))
    run = output_dir/("hybrid_pilot_"+utc_now().replace(":", ""))
    run.mkdir(parents=True, exist_ok=False)
    write_json(run/"rankings.json", {HYBRID: expected})
    write_json(run/"metrics.json", metrics)
    write_json(run/"manifest.json", {
        "schema": 1, "stage": "hybrid_pilot_development_only", "created_utc": utc_now(),
        "base_run_manifest_sha256": sha256(base/"manifest.json"), "annotation_sha256": archive_hash,
        "snapshot_sha256": ws.snapshot_hash, "dataset_sha256": ws.dataset_hash,
        "software_version": __version__, "git": git_version(), "python": platform.python_version(),
        "platform": platform.platform(), "processor": platform.processor(), "rapidfuzz": rapidfuzz.__version__,
        "base_parameters": PARAMETERS, "normalization": NORMALIZATION, "hybrid_parameters": HYBRID_PARAMETERS,
        "queries": ids, "initial_positive_queries": positive, "top_k": K, "seed": SEED, "repeats": repeats,
        "prepare_ms": prepare_ms, "timing": timings,
        "files": {name: digest((run/name).read_bytes()) for name in ("rankings.json", "metrics.json")}
    })
    return {"run": str(run), "queries": len(ids), "additional_unjudged_pairs": 0,
            "metrics": str(run/"metrics.json"), "manifest": str(run/"manifest.json")}
