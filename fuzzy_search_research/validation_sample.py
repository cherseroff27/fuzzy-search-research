"""Select catalogue anchors before independent scenarios, never search or judge."""
from collections import defaultdict
import hashlib

from . import __version__
from .annotation_data import normalize
from .pilot_experiment import digest, eligible, load_export, require, write_json
from .snapshot import utc_now

TARGET = 40
RESERVE = 20
SEED = 42505
POLICY = "distinct-normalized-path-anchor-v1"


def _order(domain, value):
    return (hashlib.sha256(f"{SEED}:{domain}:{value}".encode()).hexdigest(), value)


def select_anchors(ws, labels, excluded):
    """One anchor per nonempty leaf path, excluding confirmed pilot families.

    The path is only a conservative proxy for semantic family. Human review
    against all pilot needs (including excluded/unanswered ones) is still needed.
    """
    pilot_ids = {pid for nid, rows in labels.items() if nid not in excluded
                 for pid, label in rows.items() if label == "relevant"}
    pilot_paths = {normalize(ws.products[pid]["pathName"] or "") for pid in pilot_ids}
    names = {normalize(ws.products[pid]["name"]) for pid in pilot_ids}
    groups = defaultdict(list)
    for pid, product in ws.products.items():
        path = normalize(product["pathName"] or "")
        name = normalize(product["name"])
        if path and path not in pilot_paths and name and name not in names and pid not in pilot_ids:
            groups[path].append(pid)
    chosen = []
    for path in sorted(groups, key=lambda x: _order("path", x)):
        pool = groups[path]
        for pid in sorted(pool, key=lambda x: _order("product", x)):
            product = ws.products[pid]
            name = normalize(product["name"])
            if name in names:
                continue
            names.add(name)
            chosen.append({"anchor_id": f"A{len(chosen)+1:03d}", "product_id": pid,
                           "name": product["name"], "group": product["pathName"]})
            break
        if len(chosen) == TARGET + RESERVE:
            break
    return chosen, len(groups), len(pilot_paths - {""})


def sample_validation(ws, archive, excluded, output_dir):
    labels, states, archive_hash = load_export(ws, archive)
    eligible(ws, labels, states, excluded)
    chosen, available, paths_excluded = select_anchors(ws, labels, excluded)
    require(len(chosen) >= TARGET,
            f"Найдено только {len(chosen)} неповторяющихся кандидатов; нужен пересмотр плана до теста.")
    # No ranking, judgments, prices, quantities, personal data or catalog IDs in preview.
    # The internal ID mapping is local-only, for validating anchors in the later test.
    output_dir.mkdir(parents=True, exist_ok=False)
    preview = {"schema": 1, "stage": "validation_anchor_preview", "policy": POLICY,
               "target_needs": TARGET, "seed": SEED,
               "anchors": [{k: r[k] for k in ("anchor_id", "name", "group")} for r in chosen]}
    path = output_dir/"candidate_preview.json"
    write_json(path, preview)
    write_json(output_dir/"anchor_manifest.json", {
        "schema": 1, "stage": "validation_anchor_selection", "created_utc": utc_now(),
        "policy": POLICY, "software_version": __version__, "seed": SEED,
        "snapshot_sha256": ws.snapshot_hash, "pilot_dataset_sha256": ws.dataset_hash,
        "pilot_annotation_sha256": archive_hash, "pilot_excluded_needs": sorted(excluded),
        "target_needs": TARGET, "candidate_count": len(chosen),
        "available_group_paths": available, "excluded_pilot_group_paths": paths_excluded,
        "candidate_preview": digest(path.read_bytes()),
        "anchor_product_ids": {r["anchor_id"]: r["product_id"] for r in chosen}
    })
    return {"target_needs": TARGET, "candidates": len(chosen), "reserve": len(chosen)-TARGET,
            "excluded_pilot_group_paths": paths_excluded, "available_group_paths": available,
            "preview": str(path), "local_anchor_manifest": str(output_dir/"anchor_manifest.json"),
            "judgments_modified": False, "search_performed": False}
