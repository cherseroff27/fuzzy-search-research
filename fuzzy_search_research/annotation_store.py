"""SQLite persistence and auditable exports for local expert annotation."""
from __future__ import annotations

from contextlib import contextmanager
import csv
import io
import json
from pathlib import Path
import sqlite3
import uuid
import zipfile

from . import __version__
from .annotation_data import LABELS, POOL_VERSION, Workspace
from .client import ResearchError
from .snapshot import utc_now

SCHEMA_VERSION = "1"
PREFERENCES = ("not_assessed", "met", "not_met", "unknown")
EVIDENCE = ("catalog", "expert", "verified_external", "insufficient")
REVIEW_STATES = ("in_progress", "pool_reviewed", "catalog_exhaustive")


class ConflictError(ResearchError):
    pass


class AnnotationStore:
    def __init__(self, path: Path, ws: Workspace):
        self.path, self.ws = path, ws
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as con:
            con.executescript("""
                CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS judgments (
                    need_id TEXT NOT NULL, product_id TEXT NOT NULL,
                    label TEXT NOT NULL CHECK(label IN ('relevant','not_relevant','unknown','unjudged')),
                    preference TEXT NOT NULL, evidence_type TEXT NOT NULL, rationale TEXT NOT NULL,
                    revision INTEGER NOT NULL, updated_utc TEXT NOT NULL,
                    PRIMARY KEY(need_id,product_id));
                CREATE TABLE IF NOT EXISTS pins (
                    need_id TEXT NOT NULL, product_id TEXT NOT NULL, PRIMARY KEY(need_id,product_id));
                CREATE TABLE IF NOT EXISTS reviews (
                    need_id TEXT PRIMARY KEY, state TEXT NOT NULL, rationale TEXT NOT NULL,
                    updated_utc TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT, need_id TEXT NOT NULL,
                    product_id TEXT, action TEXT NOT NULL, old_json TEXT, new_json TEXT,
                    timestamp_utc TEXT NOT NULL);
            """)
            con.execute("BEGIN IMMEDIATE")
            expected = {"schema_version": SCHEMA_VERSION, "fingerprint": ws.fingerprint}
            current = dict(con.execute("SELECT key,value FROM metadata").fetchall())
            if current and current != expected:
                raise ResearchError("База принадлежит другой версии каталога/набора/пула. Укажите новую БД.")
            if not current:
                if any(con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                       for table in ("judgments", "pins", "reviews", "events")):
                    raise ResearchError("В БД без идентичности уже есть записи; не переиспользуйте её.")
                con.executemany("INSERT INTO metadata VALUES (?,?)", expected.items())

    @contextmanager
    def connect(self):
        con = sqlite3.connect(self.path, timeout=10)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout=10000")
        try:
            with con:
                yield con
        finally:
            con.close()

    def validate(self, need_id, product_id=None):
        if need_id not in self.ws.needs:
            raise KeyError("Потребность не найдена.")
        if product_id is not None and product_id not in self.ws.products:
            raise KeyError("Товар не найден среди неархивных позиций.")
        if self.ws.stage == "validation" and product_id is not None and product_id not in self.ws.pools[need_id]:
            raise ResearchError("Товар не входит в фиксированный независимый пул.")

    @staticmethod
    def _event(con, nid, pid, action, old, new):
        def dump(x):
            return json.dumps(x, ensure_ascii=False, sort_keys=True) if x is not None else None
        con.execute("INSERT INTO events(need_id,product_id,action,old_json,new_json,timestamp_utc) "
                    "VALUES (?,?,?,?,?,?)", (nid, pid, action, dump(old), dump(new), utc_now()))

    @staticmethod
    def _invalidate_review(con, nid):
        row = con.execute("SELECT * FROM reviews WHERE need_id=?", (nid,)).fetchone()
        if row and row["state"] != "in_progress":
            old = dict(row)
            new = {"need_id": nid, "state": "in_progress", "rationale": "Разметка или пул изменены после проверки.",
                   "updated_utc": utc_now()}
            con.execute("UPDATE reviews SET state=?,rationale=?,updated_utc=? WHERE need_id=?",
                        (new["state"], new["rationale"], new["updated_utc"], nid))
            AnnotationStore._event(con, nid, None, "review_invalidated", old, new)

    def pin(self, nid, pid):
        self.validate(nid, pid)
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            result = con.execute("INSERT OR IGNORE INTO pins VALUES (?,?)", (nid, pid))
            if result.rowcount:
                self._event(con, nid, pid, "pin", None, {"product_id": pid})
                self._invalidate_review(con, nid)
        return {"pinned": True}

    def _validate_judgment(self, nid, pid, label, preference, evidence_type, rationale, expected_revision):
        self.validate(nid, pid)
        if label not in LABELS or preference not in PREFERENCES:
            raise ResearchError("Неизвестная метка или оценка предпочтений.")
        if type(expected_revision) is not int or expected_revision < 0:
            raise ResearchError("Некорректная версия записи.")
        rationale = rationale.strip()
        if len(rationale) > 4000:
            raise ResearchError("Комментарий длиннее 4000 символов.")
        if label == "unjudged":
            preference, evidence_type = "not_assessed", ""
        elif evidence_type not in EVIDENCE or not rationale:
            raise ResearchError("Укажите основание и комментарий эксперта.")
        elif label in ("relevant", "not_relevant") and evidence_type == "insufficient":
            raise ResearchError("Недостаточные сведения не подтверждают релевантность или её отсутствие.")
        if label != "relevant" and preference != "not_assessed":
            raise ResearchError("Предпочтения размечаются только для релевантных позиций.")
        if preference != "not_assessed" and not self.ws.needs[nid]["optional_preferences"].strip():
            raise ResearchError("У потребности нет желательных характеристик.")
        return dict(label=label, preference=preference, evidence_type=evidence_type, rationale=rationale)

    @staticmethod
    def _current(con, nid, pid):
        row = con.execute("SELECT * FROM judgments WHERE need_id=? AND product_id=?", (nid, pid)).fetchone()
        return dict(row) if row else None

    def _write_judgment(self, con, nid, pid, values, expected_revision, *, action="judgment", batch_id=None,
                        only_unjudged=False):
        old = self._current(con, nid, pid)
        if (old["revision"] if old else 0) != expected_revision:
            raise ConflictError("Запись изменилась в другом окне. Обновите список.")
        if only_unjudged and old and old["label"] != "unjudged":
            raise ConflictError("Быстрая разметка не перезаписывает существующие оценки.")
        if old and all(old[key] == value for key, value in values.items()):
            return old
        new = {"need_id": nid, "product_id": pid, **values,
               "revision": expected_revision + 1, "updated_utc": utc_now()}
        con.execute("INSERT OR REPLACE INTO judgments VALUES (?,?,?,?,?,?,?,?)", tuple(new.values()))
        # Keep manually considered candidates in the pool, including after an undo.
        con.execute("INSERT OR IGNORE INTO pins VALUES (?,?)", (nid, pid))
        event_new = {**new, "batch_id": batch_id} if batch_id else new
        self._event(con, nid, pid, action, old, event_new)
        self._invalidate_review(con, nid)
        return new

    def judge(self, nid, pid, label, preference, evidence_type, rationale, expected_revision):
        values = self._validate_judgment(nid, pid, label, preference, evidence_type, rationale, expected_revision)
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            return self._write_judgment(con, nid, pid, values, expected_revision)

    def judge_many(self, nid, items, label, preference, evidence_type, rationale):
        """One explicit expert action; every selected, unjudged pair or none."""
        self.validate(nid)
        if not 1 <= len(items) <= 100:
            raise ResearchError("Выберите от 1 до 100 товаров на текущей странице.")
        if label not in ("relevant", "not_relevant", "unknown"):
            raise ResearchError("Быстрая разметка требует явной оценки.")
        if len({item["product_id"] for item in items}) != len(items):
            raise ResearchError("Повторяющийся товар в наборе.")
        prepared = [(item["product_id"], item["expected_revision"],
                     self._validate_judgment(nid, item["product_id"], label, preference,
                                              evidence_type, rationale, item["expected_revision"]))
                    for item in items]
        batch_id = uuid.uuid4().hex
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            for pid, rev, values in prepared:
                self._write_judgment(con, nid, pid, values, rev, action="quick_judgment",
                                     batch_id=batch_id, only_unjudged=True)
            return {"batch_id": batch_id, "count": len(prepared), "summary": self._summary(con, nid)}

    def undo_batch(self, nid, batch_id):
        """Restore prior unjudged states, retaining history and monotonic revisions."""
        self.validate(nid)
        if not isinstance(batch_id, str) or len(batch_id) != 32:
            raise ResearchError("Некорректный идентификатор действия.")
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            entries = []
            for row in con.execute("SELECT * FROM events WHERE need_id=? AND action='quick_judgment' ORDER BY event_id",
                                   (nid,)):
                new = json.loads(row["new_json"])
                if new.get("batch_id") == batch_id:
                    old = json.loads(row["old_json"]) if row["old_json"] else None
                    entries.append((row["product_id"], old, new))
            if not entries:
                raise ConflictError("Действие не найдено.")
            # Check every current revision before restoring any row.
            for pid, old, new in entries:
                current = self._current(con, nid, pid)
                if not current or current["revision"] != new["revision"] or (old and old["label"] != "unjudged"):
                    raise ConflictError("Оценки после этого действия уже изменены; отмена отклонена.")
            for pid, old, new in entries:
                values = {key: old[key] for key in ("label", "preference", "evidence_type", "rationale")} if old else {
                    "label": "unjudged", "preference": "not_assessed", "evidence_type": "", "rationale": ""}
                self._write_judgment(con, nid, pid, values, new["revision"], action="quick_undo", batch_id=batch_id)
            return {"count": len(entries), "summary": self._summary(con, nid)}

    def _state(self, con, nid):
        rows = {r["product_id"]: dict(r) for r in con.execute("SELECT * FROM judgments WHERE need_id=?", (nid,))}
        pinned = {r[0] for r in con.execute("SELECT product_id FROM pins WHERE need_id=?", (nid,))}
        review = con.execute("SELECT * FROM reviews WHERE need_id=?", (nid,)).fetchone()
        return rows, pinned, dict(review) if review else {"state": "in_progress", "rationale": "", "updated_utc": ""}

    def _summary(self, con, nid):
        rows, pinned, review = self._state(con, nid)
        pool = self.ws.pools[nid] | pinned
        counts = {label: sum(row["label"] == label for row in rows.values()) for label in LABELS[:-1]}
        judged = sum(counts.values())
        pool_judged = sum(pid in rows and rows[pid]["label"] != "unjudged" for pid in pool)
        # No-match is conclusive only under exhaustive judgement and absent unknowns.
        outcome = ("has_relevant" if counts["relevant"] else
                   "no_relevant_confirmed" if review["state"] == "catalog_exhaustive"
                   and judged == len(self.ws.products) and not counts["unknown"] else "not_established")
        return {"need_id": nid, "pool_size": len(pool), "pool_judged": pool_judged,
                "catalog_size": len(self.ws.products), "judged": judged,
                "unjudged": len(self.ws.products) - judged, **counts,
                "review_state": review["state"], "review_rationale": review["rationale"],
                "review_updated_utc": review["updated_utc"], "outcome": outcome}

    def summary(self, nid):
        self.validate(nid)
        with self.connect() as con:
            con.execute("BEGIN")
            return self._summary(con, nid)

    def overview(self):
        with self.connect() as con:
            con.execute("BEGIN")
            return [self._summary(con, nid) for nid in self.ws.needs]

    def list_candidates(self, nid, mode, query, group, label, offset, limit):
        self.validate(nid)
        if label not in (*LABELS, "all"):
            raise ResearchError("Неизвестный фильтр меток.")
        with self.connect() as con:
            con.execute("BEGIN")
            rows, pinned, _ = self._state(con, nid)
        ids = self.ws.candidates(nid, mode, pinned, query, group)
        if label != "all":
            ids = [pid for pid in ids if rows.get(pid, {}).get("label", "unjudged") == label]
        result = []
        for pid in ids[offset:offset+limit]:
            judgment = rows.get(pid, {"label": "unjudged", "preference": "not_assessed",
                                      "evidence_type": "", "rationale": "", "revision": 0, "updated_utc": ""})
            result.append({"product": self.ws.products[pid], "judgment": judgment,
                           "in_pool": pid in self.ws.pools[nid] or pid in pinned})
        return {"total": len(ids), "offset": offset, "limit": limit, "items": result}

    def _write_review(self, con, nid, state, rationale):
        self.validate(nid)
        rationale = rationale.strip()
        if state not in REVIEW_STATES or len(rationale) > 4000 or not rationale:
            raise ResearchError("Выберите состояние проверки и заполните обоснование.")
        summary = self._summary(con, nid)
        if state == "pool_reviewed" and (not summary["pool_size"] or
                                         summary["pool_judged"] != summary["pool_size"]):
            raise ResearchError("Для закрытия пула нужно разметить все его позиции.")
        if state == "catalog_exhaustive" and self.ws.stage == "validation":
            raise ResearchError("Для независимого теста завершайте только пул.")
        if state == "catalog_exhaustive" and summary["judged"] != summary["catalog_size"]:
            raise ResearchError("Весь каталог ещё не размечен.")
        old = con.execute("SELECT * FROM reviews WHERE need_id=?", (nid,)).fetchone()
        new = {"need_id": nid, "state": state, "rationale": rationale, "updated_utc": utc_now()}
        con.execute("INSERT OR REPLACE INTO reviews VALUES (?,?,?,?)", tuple(new.values()))
        self._event(con, nid, None, "review", dict(old) if old else None, new)
        return self._summary(con, nid)

    def review(self, nid, state, rationale):
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            return self._write_review(con, nid, state, rationale)

    def history(self, nid, limit=100):
        self.validate(nid)
        with self.connect() as con:
            return [dict(r) for r in con.execute(
                "SELECT * FROM events WHERE need_id=? ORDER BY event_id DESC LIMIT ?", (nid, limit))]

    def export(self) -> bytes:
        """Consistent read transaction; no unjudged-as-negative conversion."""
        with self.connect() as con:
            con.execute("BEGIN")
            qrels = [dict(r) for r in con.execute(
                "SELECT * FROM judgments WHERE label!='unjudged' ORDER BY need_id,product_id")]
            reviews = [self._summary(con, nid) for nid in self.ws.needs]
            events = [dict(r) for r in con.execute("SELECT * FROM events ORDER BY event_id")]
            # Explicit list of pool candidates, including unjudged, supports coverage audit.
            pool = [{"need_id": nid, "product_id": pid} for nid in self.ws.needs
                    for pid in sorted(self.ws.pools[nid] | self._state(con, nid)[1])]
        def csv_bytes(fields, rows):
            stream = io.StringIO(newline="")
            w = csv.DictWriter(stream, fieldnames=fields, delimiter=";", lineterminator="\n")
            w.writeheader()
            w.writerows(rows)
            return stream.getvalue().encode("utf-8")
        manifest = {"schema_version": 1, "software_version": __version__, "pool_version": self.ws.pool_version,
                    "stage": self.ws.stage, "created_utc": utc_now(), "snapshot_sha256": self.ws.snapshot_hash,
                    "dataset_sha256": self.ws.dataset_hash, "source_manifest_sha256": self.ws.manifest_hash,
                    "provenance_sha256": self.ws.provenance_hash, "fingerprint": self.ws.fingerprint,
                    "counts": {"needs": len(reviews), "queries": sum(map(len, self.ws.queries.values())),
                               "products": len(self.ws.products), "judgments": len(qrels), "events": len(events),
                               "pool_pairs": len(pool)},
                    "warning": "Pool judgments are not exhaustive by default; unknown and unjudged are not negative. Private data."}
        qfields = ("need_id", "product_id", "label", "preference", "evidence_type", "rationale", "revision", "updated_utc")
        data = {"qrels.csv": csv_bytes(qfields, qrels),
                "need_status.csv": csv_bytes(list(reviews[0]), reviews),
                "pool.csv": csv_bytes(("need_id", "product_id"), pool),
                "events.jsonl": "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events).encode()}
        import hashlib
        manifest["files"] = {name: {"sha256": hashlib.sha256(content).hexdigest(), "bytes": len(content)}
                             for name, content in data.items()}
        result = io.BytesIO()
        with zipfile.ZipFile(result, "w", zipfile.ZIP_DEFLATED) as z:
            for name, content in data.items():
                z.writestr(name, content)
            z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        return result.getvalue()
