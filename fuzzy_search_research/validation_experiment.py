"""Frozen independent scenarios, blind union and paired cluster evaluation."""
from collections import Counter
import hashlib
import json
import math
import platform
import random
import statistics
import time

import rapidfuzz

from . import __version__
from .annotation_data import Workspace, stable_json, normalize
from .client import ResearchError
from .hybrid import HYBRID, HYBRID_PARAMETERS, HybridRanker
from .pilot_experiment import (K, METHODS, SEED, digest, eligible, evaluate, git_version,
                               load_export, query_index, query_metrics, require, write_json)
from .search import NORMALIZATION, PARAMETERS, Ranker, prepare_documents
from .snapshot import sha256, utc_now
from .validation_sales import POLICY
from .validation_sample import TARGET

ALL_METHODS = (*METHODS, HYBRID)
POOL = "validation-union-top10-anchor-v1"
CLASSES = ("abbrev", "typo", "order", "numeric", "brand")
REPEATS = 3
BOOTSTRAP_N = 10000
BOOTSTRAP_SEED = 52026
FILES = ("design.json", "scenarios.json", "rankings.json")
FIELDS = ("user_role", "information_need", "mandatory_constraints", "optional_preferences", "intent_type")


def _json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, UnicodeError):
        raise ResearchError(f"Не удалось прочитать {path.name}.") from None


def _config():
    return {"methods": list(ALL_METHODS), "normalization": NORMALIZATION, "parameters": PARAMETERS,
            "hybrid_parameters": HYBRID_PARAMETERS, "rapidfuzz": rapidfuzz.__version__,
            "top_k": K, "seed": SEED, "repeats": REPEATS, "pool_version": POOL,
            "primary": "need_macro_mrr@10", "primary_pair": [HYBRID, "token_set"],
            "bootstrap_repeats": BOOTSTRAP_N, "bootstrap_seed": BOOTSTRAP_SEED}


def _validate_draft(pilot, draft, preview, anchor_map):
    require(draft.get("schema")==1 and draft.get("stage")=="validation_scenario_draft"
            and isinstance(draft.get("generation"),dict), "Некорректный формат сценариев.")
    anchors = {a["anchor_id"]: a for a in preview["anchors"]}
    require(len(anchors)==len(preview["anchors"]) and set(anchors)==set(anchor_map)
            and len(set(anchor_map.values()))==len(anchor_map), "Некорректное соответствие опорных товаров.")
    for aid, pid in anchor_map.items():
        p=pilot.products.get(pid)
        require(p is not None and p["name"]==anchors[aid]["name"] and p["pathName"]==anchors[aid]["group"],
                "Опорный товар не соответствует снимку.")
    rows=draft["scenarios"]
    require(isinstance(rows,list) and len(rows)==TARGET, "Нужно ровно 40 потребностей.")
    require(Counter(r["variant_class"] for r in rows)==dict.fromkeys(CLASSES,TARGET//len(CLASSES)),
            "Нужно по 8 потребностей каждого класса.")
    selected=[r["anchor_id"] for r in rows]
    require(len(set(selected))==TARGET and set(selected)<=set(anchors), "Опорные товары неизвестны или повторяются.")
    decisions=draft["decisions"]
    require(len(decisions)==len(anchors) and {r["anchor_id"] for r in decisions}==set(anchors),
            "Нужны решения по всем кандидатам.")
    for r in decisions:
        is_selected=r["anchor_id"] in selected
        require(r["decision"]==("selected" if is_selected else "skipped")
                and (is_selected or bool(r["reason"].strip())), "Некорректный журнал отбора.")
    pilot_text={normalize(q["query_raw"]) for qs in pilot.queries.values() for q in qs}
    seen={}
    needs, queries = {}, {}
    for r in rows:
        aid=r["anchor_id"]; nid="V-"+aid
        for k in (*FIELDS,"query_natural","query_variant"):
            require(isinstance(r[k],str) and (k=="optional_preferences" or bool(r[k].strip())),
                    "Пустое или неверное поле сценария.")
        require(r["intent_type"] in ("multi_item","known_item","unsure"),"Неизвестный intent_type.")
        require(r["query_natural"].strip()!=r["query_variant"].strip(),"Две формулировки должны различаться.")
        needs[nid] = {"need_id":nid,"need_source":"validation", **{k:r[k] for k in FIELDS},"notes":""}
        queries[nid]=[]
        for source,key in (("natural","query_natural"),("variant","query_variant")):
            q=r[key].strip(); norm=normalize(q)
            require(bool(norm) and len(q)<=200 and norm not in pilot_text and (norm not in seen or seen[norm]==nid),
                    "Пустой, слишком длинный или повторный пилотный/тестовый запрос.")
            seen[norm]=nid
            queries[nid].append({"query_id":nid+"-"+source,"need_id":nid,"query_raw":q,
                                 "query_source":source,"variant_class":r["variant_class"],"split":"validation"})
    return needs,queries, {nid:anchor_map[nid.removeprefix("V-")] for nid in needs}


def prepare(pilot, pilot_archive, seed_dir, draft_path, out, *, confirmed=False):
    require(confirmed,"Сначала эксперт должен проверить сценарии; затем укажите --confirm-reviewed.")
    require(not out.exists(),"Каталог независимого запуска уже существует; не перезаписываем.")
    try:
        seed,preview,draft=(_json(seed_dir/"anchor_manifest.json"),_json(seed_dir/"candidate_preview.json"),_json(draft_path))
        require(seed["policy"]==POLICY and seed["snapshot_sha256"]==pilot.snapshot_hash
                and seed["pilot_dataset_sha256"]==pilot.dataset_hash
                and seed["candidate_preview"]==digest((seed_dir/"candidate_preview.json").read_bytes())
                and draft["candidate_preview_sha256"]==sha256(seed_dir/"candidate_preview.json"),
                "Неверная версия опорной выборки или сценариев.")
        labels,states,archive_hash=load_export(pilot,pilot_archive)
        eligible(pilot,labels,states,seed["pilot_excluded_needs"])
        require(archive_hash==seed["pilot_annotation_sha256"],"ZIP пилота не совпадает с отбором.")
        needs,queries,anchors=_validate_draft(pilot,draft,preview,seed["anchor_product_ids"])
        positive_ids={pid for nid,ls in labels.items() if nid not in seed["pilot_excluded_needs"]
                      for pid,label in ls.items() if label=="relevant"}
        require(not set(anchors.values()) & positive_ids,"Опорный товар повторяет пилот.")
    except (KeyError,TypeError,AttributeError,ValueError):
        raise ResearchError("Некорректные данные подготовки теста.") from None
    data={"schema":1,"stage":"validation_frozen_design","created_utc":utc_now(),
          "snapshot_sha256":pilot.snapshot_hash,"pilot_dataset_sha256":pilot.dataset_hash,
          "pilot_annotation_sha256":archive_hash,"anchor_manifest_sha256":sha256(seed_dir/"anchor_manifest.json"),
          "scenarios_sha256":sha256(draft_path),"expert_confirmed":True,
          "software_version":__version__,"git":git_version(),"config":_config(),
          "needs":needs,"queries":queries,"anchors":anchors}
    out.mkdir(parents=True,exist_ok=False)
    (out/"scenarios.json").write_bytes(draft_path.read_bytes())
    # Freeze design/config before any test retrieval.
    write_json(out/"design.json", data)
    qs={q["query_id"]:q for rows in queries.values() for q in rows}
    order=sorted(qs);random.Random(SEED).shuffle(order)
    t=time.perf_counter_ns()
    docs=prepare_documents((pid,p["name"]) for pid,p in pilot.products.items())
    prepare_ms=(time.perf_counter_ns()-t)/1e6
    ranks,timing={},{}
    for method in ALL_METHODS:
        t=time.perf_counter_ns()
        ranker=HybridRanker(docs) if method==HYBRID else Ranker(method,docs)
        build=(time.perf_counter_ns()-t)/1e6
        for qid in order:
            ranker.search(qs[qid]["query_raw"],K)
        results,samples={},[]
        for rep in range(REPEATS):
            for qid in order:
                t=time.perf_counter_ns()
                hits=ranker.search(qs[qid]["query_raw"],K)
                samples.append((time.perf_counter_ns()-t)/1e6)
                row=[{"product_id":h.product_id,"score":h.score} for h in hits]
                if rep==0:results[qid]=row
                else:require(results[qid]==row,"Нестабильное ранжирование.")
        ranks[method]=results
        timing[method]={"build_ms":build,"median_ms":statistics.median(samples),
                        "p95_ms":sorted(samples)[math.ceil(.95*len(samples))-1],"samples":len(samples)}
        del ranker
    write_json(out/"rankings.json",ranks)
    pools=_pools(pilot,data,ranks)
    sizes=[len(v) for v in pools.values()]
    write_json(out/"manifest.json",{"schema":1,"stage":"validation_frozen_run","created_utc":utc_now(),
                "snapshot_sha256":pilot.snapshot_hash,"config":data["config"],"python":platform.python_version(),
                "platform":platform.platform(),"processor":platform.processor(),"prepare_ms":prepare_ms,
                "timing":timing,"needs":len(needs),"queries":len(qs),"pool_pairs":sum(sizes),
                "files":{n:digest((out/n).read_bytes()) for n in FILES}})
    return {"run":str(out),"needs":len(needs),"queries":len(qs),"pool_pairs":sum(sizes),
            "min_pool":min(sizes),"median_pool":statistics.median(sizes),"max_pool":max(sizes),
            "judgments_modified":False}


def _pools(pilot,design,ranks):
    qs={q["query_id"]:nid for nid,rows in design["queries"].items() for q in rows}
    anchors=design["anchors"]
    require(set(anchors)==set(design["needs"])==set(design["queries"])
            and all(pid in pilot.products for pid in anchors.values()),"Некорректные опорные ID.")
    pools={nid:{pid} for nid,pid in anchors.items()}
    require(set(ranks)==set(ALL_METHODS),"Неверный набор методов.")
    for method,rows in ranks.items():
        require(set(rows)==set(qs),"Неполная выдача запросов.")
        for qid,hits in rows.items():
            ids=[h["product_id"] for h in hits]
            require(len(ids)<=K and len(set(ids))==len(ids) and set(ids)<=pilot.products.keys()
                    and all(type(h["score"]) in (int,float) and math.isfinite(h["score"]) and h["score"]>0 for h in hits),
                    "Некорректная выдача теста.")
            pools[qs[qid]].update(ids)
    for qid in qs:
        require({h["product_id"] for h in ranks[HYBRID][qid]}<=
                {h["product_id"] for m in ("bm25","char_tfidf") for h in ranks[m][qid]},
                "Гибрид вышел за пределы объединения.")
    return {nid:frozenset(v) for nid,v in pools.items()}


def load_validation(pilot,run):
    try:
        m,d,r=(_json(run/"manifest.json"),_json(run/"design.json"),_json(run/"rankings.json"))
        require(m["schema"]==d["schema"]==1 and m["stage"]=="validation_frozen_run"
                and d["stage"]=="validation_frozen_design" and d["expert_confirmed"] is True
                and m["snapshot_sha256"]==d["snapshot_sha256"]==pilot.snapshot_hash
                and d["pilot_dataset_sha256"]==pilot.dataset_hash and m["config"]==d["config"]==_config()
                and m["files"]=={n:digest((run/n).read_bytes()) for n in FILES}
                and d["scenarios_sha256"]==sha256(run/"scenarios.json"),"Нарушена идентичность независимого запуска.")
        pools=_pools(pilot,d,r)
        require(len(d["needs"])==m["needs"]==TARGET and m["queries"]==sum(map(len,d["queries"].values()))==2*TARGET
                and m["pool_pairs"]==sum(map(len,pools.values())),"Неверная численность теста.")
        fingerprint=hashlib.sha256(stable_json({"snapshot":pilot.snapshot_hash,
                     "run_manifest":sha256(run/"manifest.json"),"pool_version":POOL})).hexdigest()
        ws=Workspace(pilot.snapshot_hash,d["scenarios_sha256"],sha256(run/"manifest.json"),
                     d["anchor_manifest_sha256"],d["needs"],d["queries"],pilot.products,
                     fingerprint,pools,pilot.groups,"validation",POOL)
        return ws,m,r
    except (KeyError,TypeError,ValueError,AttributeError,OSError):
        raise ResearchError("Не удалось проверить независимый запуск.") from None


def paired_bounds(ws,ranks,labels):
    def pair(method,nid):
        rows=[query_metrics([h["product_id"] for h in ranks[method][q["query_id"]]],labels[nid])
              for q in ws.queries[nid]]
        return tuple(statistics.mean(r[f"mrr@10_{bound}"] for r in rows) for bound in ("lower","upper"))
    diffs=[]
    for nid in sorted(ws.needs):
        hl,hu=pair(HYBRID,nid);bl,bu=pair("token_set",nid)
        diffs.append((hl-bu,hu-bl))
    n=len(diffs);rng=random.Random(BOOTSTRAP_SEED);lo=[];hi=[]
    for _ in range(BOOTSTRAP_N):
        sample=[diffs[rng.randrange(n)] for _ in range(n)]
        lo.append(statistics.mean(x[0] for x in sample));hi.append(statistics.mean(x[1] for x in sample))
    lo.sort();hi.sort()
    return {"needs":n,"contrast":"hybrid_rrf - token_set","lower":statistics.mean(x[0] for x in diffs),
            "upper":statistics.mean(x[1] for x in diffs),
            "conservative_bootstrap_95":[lo[int(.025*BOOTSTRAP_N)],hi[math.ceil(.975*BOOTSTRAP_N)-1]],
            "bootstrap_repeats":BOOTSTRAP_N,"seed":BOOTSTRAP_SEED}


def evaluate_validation(pilot,run,archive,out_dir):
    ws,m,r=load_validation(pilot,run)
    labels,states,ah=load_export(ws,archive)
    require(all(s=="pool_reviewed" for s in states.values())
            and all(set(labels[nid])==ws.pools[nid] for nid in ws.needs),"Сначала завершите все независимые пулы.")
    ids,pos=eligible(ws,labels,states,[])
    report=evaluate(ws,r,labels,ids,pos,ALL_METHODS)
    pairs=paired_bounds(ws,r,labels)
    d=_json(run/"design.json")
    anchor_labels=Counter(labels[nid][pid] for nid,pid in d["anchors"].items())
    dest=out_dir/("validation_evaluation_"+utc_now().replace(":",""))
    dest.mkdir(parents=True,exist_ok=False)
    write_json(dest/"metrics.json",report)
    write_json(dest/"paired.json",pairs)
    write_json(dest/"manifest.json",{"schema":1,"stage":"validation_evaluation","run_manifest_sha256":sha256(run/"manifest.json"),
                "annotation_sha256":ah,"judgments":sum(map(len,labels.values())),"anchor_labels":dict(anchor_labels),
                "timing":m["timing"],"search_run":m["config"],"files":{n:digest((dest/n).read_bytes()) for n in ("metrics.json","paired.json")}})
    return {"evaluation":str(dest),"queries":len(ids),"confirmed_positive_queries":len(pos),"anchor_labels":dict(anchor_labels)}
