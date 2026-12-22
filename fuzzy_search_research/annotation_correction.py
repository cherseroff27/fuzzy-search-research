"""Reviewed local corrections; no inference from search scores or automatic labeling."""
from __future__ import annotations

from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3

from .annotation_data import LABELS, Workspace, stable_json
from .annotation_store import AnnotationStore, SCHEMA_VERSION
from .client import ResearchError
from .snapshot import utc_now

FIELDS = ("need_id", "product_id", "label", "preference", "evidence_type",
          "rationale", "revision", "updated_utc")


def judgment_digest(rows) -> str:
    """Canonical digest over existing judged rows, including revisions and evidence."""
    items = [{k: int(r[k]) if k == "revision" else r[k] for k in FIELDS} for r in rows]
    return hashlib.sha256(stable_json(sorted(items, key=lambda x: (x["need_id"], x["product_id"])))).hexdigest()


def _require(condition, message):
    if not condition:
        raise ResearchError(message)


def _note(value):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 4000


def _read_only(database):
    _require(database.is_file(), "База разметки не найдена.")
    con = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    return con


def _verify_database(con, ws):
    _require(dict(con.execute("SELECT key,value FROM metadata")) ==
             {"schema_version": SCHEMA_VERSION, "fingerprint": ws.fingerprint},
             "База относится к другой версии снимка или набора.")


def _prepare(con, ws, plan):
    _verify_database(con, ws)
    _require(isinstance(plan, dict) and type(plan.get("format_version")) is int
             and plan["format_version"] == 1 and plan.get("fingerprint") == ws.fingerprint,
             "Версия плана или fingerprint не соответствует пилоту.")
    changes, withdrawals, reviews = (plan.get(k) for k in ("changes", "withdrawals", "reviews"))
    _require(isinstance(changes, list) and isinstance(withdrawals, list) and isinstance(reviews, dict)
             and bool(changes or withdrawals), "Некорректный или пустой план исправлений.")
    entries, seen, withdrawal_needs = [], set(), set()
    for c in changes:
        _require(isinstance(c, dict), "Некорректная запись исправления.")
        nid, pid = c.get("need_id"), c.get("product_id")
        _require(isinstance(nid, str) and isinstance(pid, str) and nid in ws.needs and pid in ws.products,
                 "Неизвестная потребность или товар.")
        _require((nid, pid) not in seen and c.get("product_name") == ws.products[pid]["name"],
                 "Повтор пары или название не соответствует снимку.")
        seen.add((nid, pid))
        old = con.execute("SELECT * FROM judgments WHERE need_id=? AND product_id=?", (nid, pid)).fetchone()
        _require(old is not None and type(c.get("expected_revision")) is int
                 and old["revision"] == c["expected_revision"] and old["label"] == c.get("expected_label"),
                 "Исходная оценка изменилась: повторите аудит.")
        label, evidence, rationale = c.get("label"), c.get("evidence_type"), c.get("rationale")
        _require(label in LABELS[:3] and label != old["label"] and _note(rationale)
                 and (evidence == "insufficient" if label == "unknown"
                      else evidence in ("catalog", "expert", "verified_external")),
                 "Некорректное исправление: явно укажите новую метку и основание.")
        entries.append((dict(old), label, evidence, rationale.strip()))
    for w in withdrawals:
        _require(isinstance(w, dict), "Некорректное снятие тестовой разметки.")
        nid = w.get("need_id")
        _require(isinstance(nid, str) and nid in ws.needs and nid not in withdrawal_needs
                 and not any(k[0] == nid for k in seen) and _note(w.get("reason")),
                 "Снятие тестовой разметки должно относиться к отдельной известной потребности.")
        withdrawal_needs.add(nid)
        rows = [dict(r) for r in con.execute(
            "SELECT * FROM judgments WHERE need_id=? AND label!='unjudged'", (nid,))]
        _require(type(w.get("expected_count")) is int and len(rows) == w["expected_count"] > 0
                 and judgment_digest(rows) == w.get("expected_digest"),
                 "Тестовые оценки изменились: снятие отклонено.")
        _require(all(r["product_id"] in ws.products for r in rows), "Неизвестный товар в оценках.")
        entries.extend((r, "unjudged", "", w["reason"].strip()) for r in rows)
    touched = {r["need_id"] for r, *_ in entries}
    _require(touched == reviews.keys(), "Для каждой изменяемой потребности нужен отдельный статус проверки.")
    for nid, review in reviews.items():
        _require(isinstance(review, dict) and _note(review.get("rationale"))
                 and review.get("state") in ("in_progress", "pool_reviewed"),
                 "Некорректное состояние проверки в плане.")
        old = con.execute("SELECT * FROM reviews WHERE need_id=?", (nid,)).fetchone()
        expected_state = old["state"] if old else "in_progress"
        expected_utc = old["updated_utc"] if old else ""
        _require(review.get("expected_state") == expected_state
                 and review.get("expected_updated_utc") == expected_utc,
                 "Состояние проверки изменилось: повторите аудит.")
        _require(review["state"] == "in_progress" or
                 (expected_state == "pool_reviewed" and nid not in withdrawal_needs),
                 "Запрещено автоматически закрывать новый или снятый тестовый пул.")
    counts = Counter((r["need_id"], r["label"], label) for r, label, *_ in entries)
    result = {
        "changed_pairs": len(entries),
        "withdrawn_test_pairs": sum(label == "unjudged" for _, label, *_ in entries),
        "excluded_until_reverified": sorted(withdrawal_needs),
        "transitions": [{"need_id": nid, "from": old, "to": new, "count": n}
                        for (nid, old, new), n in sorted(counts.items())],
        "review_states": {nid: r["state"] for nid, r in sorted(reviews.items())},
    }
    return entries, reviews, result


def _backup(database: Path) -> Path:
    path = database.with_name(f"{database.stem}.before_audit_{utc_now().replace(':', '')}.sqlite3")
    # Exclusive creation; SQLite backup is consistent even if WAL exists.
    with path.open("xb"):
        pass
    try:
        with closing(_read_only(database)) as source, closing(sqlite3.connect(path)) as target:
            source.backup(target)
            _require(target.execute("PRAGMA integrity_check").fetchone()[0] == "ok",
                     "Резервная копия не прошла проверку.")
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return path


def correct_annotations(ws: Workspace, database: Path, plan: dict, *, apply=False):
    """Dry run by default. Apply with backup and one revision-checked transaction."""
    try:
        with closing(_read_only(database)) as con:
            con.execute("BEGIN")
            _, _, preview = _prepare(con, ws, plan)
        if not apply:
            return {**preview, "database_modified": False, "mode": "preview"}
        store = AnnotationStore(database, ws)
        backup = None
        try:
            with store.connect() as con:
                con.execute("BEGIN IMMEDIATE")
                entries, reviews, result = _prepare(con, ws, plan)
                prepared = [(old, store._validate_judgment(
                    old["need_id"], old["product_id"], label, "not_assessed",
                    evidence, rationale, old["revision"]))
                    for old, label, evidence, rationale in entries]
                # Other writers cannot alter the DB between this verified backup and commit.
                backup = _backup(database)
                for old, values in prepared:
                    store._write_judgment(con, old["need_id"], old["product_id"], values, old["revision"])
                summaries = {nid: store._write_review(con, nid, r["state"], r["rationale"])
                             for nid, r in reviews.items()}
            return {**result, "database_modified": True, "mode": "applied",
                    "backup": str(backup), "summaries": summaries}
        except (ResearchError, OSError, sqlite3.Error) as exc:
            if backup is not None:
                raise ResearchError(f"Исправления не завершены; резервная копия {backup}. {exc}") from None
            raise
    except sqlite3.Error:
        raise ResearchError("Ошибка чтения или транзакции SQLite. Проверьте путь и остановите редактор.") from None


def read_plan(path: Path) -> tuple[dict, str]:
    try:
        data = path.read_bytes()
        return json.loads(data.decode("utf-8-sig")), hashlib.sha256(data).hexdigest()
    except (ValueError, UnicodeError, OSError):
        raise ResearchError("Не удалось прочитать JSON-план исправлений.") from None
