from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import uuid

from . import __version__
from .client import ResearchError, project_catalog_row


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def sha256(path: Path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def collect(client, scope: str, page_size: int = 100):
    records, seen, counts = [], set(), {}
    for archived in (False, True):
        offset, expected = 0, None
        while True:
            total, page = client.page(scope, archived, page_size, offset)
            if expected is None:
                expected = total
            if total != expected:
                raise ResearchError("Размер каталога изменился во время выгрузки; повторите позже.")
            if len(page) != min(page_size, max(0, expected - offset)):
                raise ResearchError("Неполная или неожиданная страница API; снимок прерван.")
            for row in page:
                projected = project_catalog_row(row, archived, scope)
                if projected["id"] in seen:
                    raise ResearchError("Повторный ID; каталог мог измениться во время выгрузки.")
                seen.add(projected["id"])
                records.append(projected)
            offset += len(page)
            if offset == expected:
                break
        counts["archived" if archived else "active"] = offset
    return sorted(records, key=lambda row: row["id"]), counts


def write_snapshot(client, scope: str, output_dir: Path, page_size: int = 100):
    started = utc_now()
    records, counts = collect(client, scope, page_size)
    if not records:
        raise ResearchError("Справочник пуст: проверьте права и параметры.")
    finished = utc_now()
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    stem = f"catalog_{scope}_{stamp}_{uuid.uuid4().hex[:8]}"
    data = output_dir / f"{stem}.jsonl"
    manifest = output_dir / f"{stem}.manifest.json"
    tmp_data = data.with_suffix(".jsonl.tmp")
    tmp_manifest = manifest.with_suffix(".json.tmp")
    try:
        with tmp_data.open("w", encoding="utf-8", newline="\n") as stream:
            for record in records:
                stream.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        info = {"schema_version": 1, "software_version": __version__,
                "source": "МойСклад JSON API 1.2", "scope": scope,
                "started_utc": started, "finished_utc": finished,
                "filters": ["archived=false", "archived=true"], "page_size": page_size,
                "counts": counts, "total": len(records), "data_file": data.name,
                "sha256": sha256(tmp_data),
                "consistency": "size_and_unique_ids_checked_not_transactional",
                "privacy": "local_only_allowlisted_catalog_fields"}
        tmp_manifest.write_text(json.dumps(info, ensure_ascii=False, indent=2) + "\n",
                                encoding="utf-8")
        tmp_data.replace(data)
        tmp_manifest.replace(manifest)
    finally:
        tmp_data.unlink(missing_ok=True)
        tmp_manifest.unlink(missing_ok=True)
    return data, manifest, info


def load_snapshot(path: Path):
    manifest = path.with_suffix(".manifest.json")
    if not path.is_file() or not manifest.is_file():
        raise ResearchError("Для анализа нужны JSONL и соответствующий manifest.json.")
    try:
        info = json.loads(manifest.read_text(encoding="utf-8"))
        if info["data_file"] != path.name or info["sha256"] != sha256(path):
            raise ResearchError("Контрольная сумма или имя снимка не совпадает с манифестом.")
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        if len(records) != info["total"]:
            raise ResearchError("Количество строк не совпадает с манифестом.")
        if len({row["id"] for row in records}) != len(records):
            raise ResearchError("В снимке есть повторяющиеся ID.")
        return records, info
    except (ValueError, KeyError, TypeError, OSError):
        raise ResearchError("Не удалось прочитать снимок и манифест.") from None
