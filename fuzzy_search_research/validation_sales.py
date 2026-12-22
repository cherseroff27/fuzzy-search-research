"""Private, read-only sales-based selection of independent catalogue anchors."""
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal
from itertools import groupby
from urllib.parse import urlparse

from . import __version__
from .annotation_data import ID_PATTERN, normalize
from .pilot_experiment import digest, eligible, load_export, require, write_json
from .snapshot import utc_now
from .validation_sample import TARGET, RESERVE, SEED, _order

POLICY = "recent-net-sales-diverse-anchor-v1"
REPORT = "/report/profit/byproduct"
# Root labels/prefixes from the approved business scope, not relevance judgments.
BLOCKED = ("не рабочие товары", "нерабочие товары", "услуги",
           "комплексные бытовые услуги", "ресторан")
ZERO = Decimal(0)
MAX_PER_GROUP = 2


def windows(through):
    require(type(through) is date, "Укажите последний день периода.")
    first = through - timedelta(days=89)
    return [(first+timedelta(days=i*30), first+timedelta(days=i*30+29)) for i in range(3)]


def _number(row, key):
    value = row.get(key)
    require(type(value) in (int, float), "Отчёт не содержит корректных числовых полей продаж.")
    number = Decimal(str(value))
    require(number.is_finite() and number >= ZERO, "Некорректное значение отчёта продаж.")
    return number


def project(row):
    """Match by stable product reference, never by name. Discard costs and all context."""
    a = row.get("assortment")
    require(isinstance(a, dict) and isinstance(a.get("meta"), dict),
            "Отсутствует ссылка на номенклатуру в отчёте.")
    meta = a["meta"]
    kind = meta.get("type")
    require(isinstance(kind, str) and bool(kind), "Отсутствует тип номенклатуры.")
    if kind != "product":
        return None
    href = meta.get("href")
    require(isinstance(href, str), "Отсутствует ID товара в отчёте.")
    url = urlparse(href)
    prefix = "/api/remap/1.2/entity/product/"
    pid = url.path.removeprefix(prefix)
    require(url.scheme == "https" and url.netloc in ("api.moysklad.ru", "online.moysklad.ru")
            and url.path.startswith(prefix) and bool(ID_PATTERN.fullmatch(pid))
            and not url.query and not url.fragment, "Некорректная ссылка на товар в отчёте.")
    uom = a.get("uom") or {}
    require(isinstance(uom, dict) and isinstance(uom.get("name", ""), str),
            "Некорректная единица измерения.")
    return pid, {"unit": normalize(uom.get("name", "")),
                 "quantity": str(_number(row, "sellQuantity")-_number(row, "returnQuantity")),
                 "amount": str(_number(row, "sellSum")-_number(row, "returnSum"))}


def collect_sales(client, ws, through, page_size=100):
    require(type(page_size) is int and 1 <= page_size <= 1000, "Некорректный page-size.")
    periods = []
    for start, end in windows(through):
        seen, rows, counts = set(), {}, Counter()
        offset, expected = 0, None
        while True:
            total, page = client.profit_page(start, end, page_size, offset)
            if expected is None:
                expected = total
            require(total == expected and len(page) == min(page_size, expected-offset),
                    "Отчёт изменился или получена неполная страница; повторите позже.")
            for row in page:
                projected = project(row)
                if projected is None:
                    counts["non_product"] += 1
                    continue
                pid, stats = projected
                require(pid not in seen, "Повторный ID товара в одном отчёте.")
                seen.add(pid)
                if pid not in ws.products:
                    counts["outside_active_snapshot"] += 1
                    continue
                rows[pid] = stats
                counts["matched_active_snapshot"] += 1
            offset += len(page)
            if offset == expected:
                break
        periods.append({"from": start.isoformat(), "through": end.isoformat(),
                        "report_rows": expected, "counts": dict(counts), "products": rows})
    return periods


def _blocked(group, extra_roots):
    root = normalize((group or "").split("/")[0])
    # Numbered root labels are common; classification is generic, not account-specific.
    words = root.split()
    while words and words[0].isdigit():
        words.pop(0)
    category = " ".join(words)
    return not category or root in extra_roots or any(category == b or category.startswith(b+" ") for b in BLOCKED)


def _percentiles(values):
    """Midrank in [0,1], with a neutral value for singleton groups."""
    result = {}
    i, n = 0, len(values)
    for _, pairs in groupby(sorted(values.items(), key=lambda p: p[1]), key=lambda p: p[1]):
        pids = [p[0] for p in pairs]
        score = 0.5 if n == 1 else (i+(len(pids)-1)/2)/(n-1)
        result.update(dict.fromkeys(pids, score))
        i += len(pids)
    return result


def select_sales_anchors(ws, labels, excluded, periods, extra_roots=()):
    require(len(periods) == 3, "Нужны три последовательных окна продаж.")
    roots = {normalize(r) for r in extra_roots}
    pilot_ids = {pid for nid, rows in labels.items() if nid not in excluded
                 for pid, label in rows.items() if label == "relevant"}
    pilot_names = {normalize(ws.products[pid]["name"]) for pid in pilot_ids}
    pilot_paths = {normalize(ws.products[pid]["pathName"] or "") for pid in pilot_ids}
    stats, counts = {}, Counter()
    for pid, product in ws.products.items():
        name, path = normalize(product["name"]), normalize(product["pathName"] or "")
        if _blocked(product["pathName"], roots):
            counts["excluded_scope"] += 1
            continue
        if pid in pilot_ids or name in pilot_names:
            counts["excluded_pilot_product_or_name"] += 1
            continue
        rows = [p["products"].get(pid) for p in periods]
        q = [Decimal(r["quantity"]) if r else ZERO for r in rows]
        amount = sum((Decimal(r["amount"]) for r in rows if r), ZERO)
        if q[-1] <= ZERO or sum(v > ZERO for v in q) < 2 or sum(q) <= ZERO:
            counts["excluded_activity"] += 1
            continue
        units = {r["unit"] for r in rows if r and r["unit"]}
        # Do not compare unlike/missing units, or sum changing units for quantity ranking.
        unit = next(iter(units)) if len(units) == 1 and all(r is None or r["unit"] for r in rows) else ""
        if len(units) > 1:
            counts["excluded_changing_unit"] += 1
            continue
        if not name or not path:
            counts["excluded_missing_name_or_group"] += 1
            continue
        stats[pid] = {"name": name, "path": path, "quantity": sum(q), "amount": amount,
                      "unit": unit, "new_group": path not in pilot_paths}
    revenue = _percentiles({pid: s["amount"] for pid, s in stats.items()})
    by_unit = defaultdict(dict)
    for pid, s in stats.items():
        if s["unit"]:
            by_unit[s["unit"]][pid] = s["quantity"]
    quantity = {pid: pct for values in by_unit.values() for pid, pct in _percentiles(values).items()}
    # Equal weight on monetary turnover and quantity within the same unit.
    score = {pid: (revenue[pid]+quantity[pid])/2 if pid in quantity else revenue[pid] for pid in stats}
    order = sorted(stats, key=lambda pid: (-score[pid], not stats[pid]["new_group"], _order("sales", pid)))
    chosen, names, group_counts = [], set(pilot_names), Counter()
    # Diversity first: at most one per path, then at most a second. No exclusion
    # of broad pilot paths: new types in mixed groups are screened semantically.
    for cap in range(1, MAX_PER_GROUP+1):
        for pid in order:
            s = stats[pid]
            if s["name"] in names or group_counts[s["path"]] >= cap:
                continue
            p = ws.products[pid]
            chosen.append({"anchor_id": f"S{len(chosen)+1:03d}", "product_id": pid,
                           "name": p["name"], "group": p["pathName"]})
            names.add(s["name"])
            group_counts[s["path"]] += 1
            if len(chosen) == TARGET+RESERVE:
                break
        if len(chosen) == TARGET+RESERVE:
            break
    return chosen, {**counts, "eligible_products": len(stats), "eligible_groups": len({s["path"] for s in stats.values()}),
                    "selected": len(chosen), "selected_previously_used_paths": sum(
                        not stats[r["product_id"]]["new_group"] for r in chosen)}


def sample_sales(ws, archive, excluded, output_dir, client, through, extra_roots=(), page_size=100):
    require(not output_dir.exists(), "Каталог результата уже существует; укажите новый --output-dir.")
    labels, states, archive_hash = load_export(ws, archive)
    eligible(ws, labels, states, excluded)
    started = utc_now()
    periods = collect_sales(client, ws, through, page_size)
    chosen, counts = select_sales_anchors(ws, labels, excluded, periods, extra_roots)
    output_dir.mkdir(parents=True, exist_ok=False)
    preview_path = output_dir/"candidate_preview.json"
    write_json(preview_path, {"schema": 1, "stage": "validation_anchor_preview", "policy": POLICY,
                             "target_needs": TARGET, "seed": SEED,
                             "anchors": [{k:r[k] for k in ("anchor_id", "name", "group")} for r in chosen]})
    sales_path = output_dir/"sales_aggregates.json"
    write_json(sales_path, {"schema": 1, "report": REPORT, "snapshot_sha256": ws.snapshot_hash,
                           "started_utc": started, "finished_utc": utc_now(), "periods": periods})
    write_json(output_dir/"anchor_manifest.json", {
        "schema": 1, "stage": "validation_anchor_selection", "policy": POLICY,
        "created_utc": utc_now(), "software_version": __version__, "seed": SEED,
        "snapshot_sha256": ws.snapshot_hash, "pilot_dataset_sha256": ws.dataset_hash,
        "pilot_annotation_sha256": archive_hash, "pilot_excluded_needs": sorted(excluded),
        "target_needs": TARGET, "candidate_count": len(chosen),
        "candidate_preview": digest(preview_path.read_bytes()), "sales_aggregates": digest(sales_path.read_bytes()),
        "blocked_root_prefixes": list(BLOCKED), "extra_excluded_roots": sorted(set(extra_roots)),
        "selection_counts": counts, "max_per_group": MAX_PER_GROUP,
        "anchor_product_ids": {r["anchor_id"]: r["product_id"] for r in chosen}})
    return {"target_needs": TARGET, "candidates": len(chosen), "enough_for_target": len(chosen)>=TARGET,
            "periods": [{k:v for k,v in p.items() if k != "products"} for p in periods],
            "selection_counts": counts, "preview": str(preview_path),
            "judgments_modified": False, "search_performed": False}
