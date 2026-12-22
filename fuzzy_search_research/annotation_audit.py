"""Read-only, scoped local exports for manual relevance audits."""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3

from .annotation_data import Workspace, _verify_manifest
from .annotation_store import SCHEMA_VERSION
from .client import ResearchError
from .snapshot import sha256, utc_now


def find_snapshot(dataset: Path, raw_dir: Path = Path("data/raw")) -> Path:
    """Never select the newest snapshot merely by timestamp."""
    expected = _verify_manifest(dataset).get("catalog_snapshot_expected_sha256")
    if not isinstance(expected, str) or len(expected) != 64:
        raise ResearchError("В манифесте пилота нет корректной контрольной суммы снимка.")
    for candidate in sorted(raw_dir.glob("catalog_product_*.jsonl")):
        if candidate.with_suffix(".manifest.json").is_file() and sha256(candidate) == expected:
            return candidate
    raise ResearchError("Нужный снимок не найден в data/raw. Укажите его путь явно.")


def inspect_judgments(
    ws: Workspace, database: Path, need_ids: list[str], pairs: list[str]
) -> dict:
    """Return only requested existing judgments and product names; never write SQLite."""
    if not need_ids and not pairs:
        raise ResearchError("Укажите хотя бы одну потребность или пару.")
    requested = set(need_ids)
    selected_pairs = set()
    for pair in pairs:
        nid, separator, pid = pair.partition(":")
        if not separator or nid not in ws.needs or pid not in ws.products:
            raise ResearchError("Некорректная пара. Формат: NEED_ID:PRODUCT_ID.")
        selected_pairs.add((nid, pid))
    all_needs = requested | {nid for nid, _ in selected_pairs}
    if not all_needs <= ws.needs.keys():
        raise ResearchError("Указана неизвестная потребность.")
    if not database.is_file():
        raise ResearchError("База разметки не найдена. Укажите существующий файл.")
    rows = []
    try:
        # URI mode=ro prevents creation or mutation even for an incorrect database path.
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as con:
            con.row_factory = sqlite3.Row
            con.execute("BEGIN")
            if dict(con.execute("SELECT key,value FROM metadata")) != {
                "schema_version": SCHEMA_VERSION, "fingerprint": ws.fingerprint
            }:
                raise ResearchError("База относится к другой версии снимка или пилотного набора.")
            for nid in sorted(all_needs):
                for row in con.execute(
                    "SELECT need_id,product_id,label,preference,evidence_type,rationale,revision "
                    "FROM judgments WHERE need_id=? ORDER BY label,product_id", (nid,)
                ):
                    pid = row["product_id"]
                    if nid not in requested and (nid, pid) not in selected_pairs:
                        continue
                    if pid not in ws.products:
                        raise ResearchError("Оценка относится к товару вне активного снимка.")
                    rows.append({**dict(row), "product_name": ws.products[pid]["name"]})
            missing = selected_pairs - {(r["need_id"], r["product_id"]) for r in rows}
            if missing:
                raise ResearchError("Указанная пара не имеет сохранённой оценки.")
    except sqlite3.Error:
        raise ResearchError("Не удалось прочитать существующую SQLite-базу разметки.") from None
    return {
        "format_version": 1,
        "created_utc": utc_now(),
        "snapshot_sha256": ws.snapshot_hash,
        "dataset_sha256": ws.dataset_hash,
        "fingerprint": ws.fingerprint,
        "needs": [
            {key: ws.needs[nid][key] for key in
             ("need_id", "information_need", "mandatory_constraints", "optional_preferences", "intent_type")}
            for nid in sorted(all_needs)
        ],
        "rows": rows,
        "warning": "Локальные данные; не публиковать без разрешения. Выгрузка не изменяет оценки."
    }


def write_inspection(report: dict, output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
