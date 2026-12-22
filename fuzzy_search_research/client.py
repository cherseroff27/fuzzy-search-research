"""Минимальный read-only клиент: существующий токен, только GET."""
from __future__ import annotations

import gzip
import json
import os
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

BASE = "https://api.moysklad.ru/api/remap/1.2"
SCOPES = ("product", "assortment")
FIELDS = ("id", "name", "code", "article", "pathName", "archived")


class ResearchError(Exception):
    pass


def token_from_environment(env_path: Path = Path(".env")) -> str:
    token = os.getenv("MOYSKLAD_TOKEN", "").strip()
    if not token and env_path.is_file():
        for line in env_path.read_text(encoding="utf-8-sig").splitlines():
            key, sep, val = line.partition("=")
            if sep and key.strip() == "MOYSKLAD_TOKEN":
                token = val.strip().strip('"').strip("'")
                break
    if not token or token == "YOUR_TOKEN":
        raise ResearchError("Укажите существующий MOYSKLAD_TOKEN в .env или переменной среды.")
    if any(c.isspace() for c in token):
        raise ResearchError("В токене обнаружены пробельные символы; проверьте .env.")
    return token


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ReadOnlyClient:
    def __init__(self, token: str, *, timeout: float = 30, retries: int = 3):
        self._token = token
        self.timeout = timeout
        self.retries = retries
        self._opener = build_opener(NoRedirect())

    def page(self, scope: str, archived: bool, limit: int = 100, offset: int = 0):
        if scope not in SCOPES or not 1 <= limit <= 1000 or offset < 0:
            raise ResearchError("Недопустимые параметры запроса.")
        params = {"limit": limit, "offset": offset,
                  "filter": f"archived={str(archived).lower()}"}
        extra = {"X-Lognex-Remap-Beta-Feature": "assortmentWithoutStock"} if scope == "assortment" else {}
        return self._get_page(f"/entity/{scope}", params, extra)

    def profit_page(self, start, end, limit=100, offset=0):
        """Fixed read-only report endpoint; no raw response is saved."""
        from datetime import date, datetime, timedelta, timezone
        from email.utils import format_datetime
        if not (type(start) is date and type(end) is date and start <= end
                and 1 <= limit <= 1000 and offset >= 0):
            raise ResearchError("Недопустимый период или страница отчёта продаж.")
        return self._get_page("/report/profit/byproduct", {
            "momentFrom": f"{start.isoformat()} 00:00:00",
            "momentTo": f"{end.isoformat()} 23:59:59",
            "limit": limit, "offset": offset,
        }, {"X-Lognex-Accept-Timezone": format_datetime(datetime.now(timezone(timedelta(hours=3))))})

    def _get_page(self, path, params, extra):
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json;charset=utf-8",
            "Accept-Encoding": "gzip",
            "User-Agent": "fuzzy-search-research",
            **extra,
        }
        req = Request(f"{BASE}{path}?{urlencode(params)}", headers=headers, method="GET")
        for attempt in range(self.retries + 1):
            try:
                with self._opener.open(req, timeout=self.timeout) as response:
                    payload = response.read()
                    if response.headers.get("Content-Encoding", "").lower() == "gzip":
                        payload = gzip.decompress(payload)
                    data = json.loads(payload)
                return validate_page(data)
            except HTTPError as exc:
                status = exc.code
                retry_after = exc.headers.get("Retry-After", "") if exc.headers else ""
                exc.close()
                if status in (429, 500, 502, 503, 504) and attempt < self.retries:
                    try:
                        wait = max(1, min(60, float(retry_after)))
                    except ValueError:
                        wait = 2 ** attempt
                    time.sleep(wait)
                    continue
                hint = {401: "проверьте токен", 403: "проверьте права чтения",
                        400: "проверьте параметры выбранной сущности"}.get(status, "см. документацию API")
                raise ResearchError(f"API вернул HTTP {status}: {hint}.") from None
            except (URLError, TimeoutError, OSError) as exc:
                if attempt < self.retries:
                    time.sleep(2 ** attempt)
                    continue
                raise ResearchError(f"Сетевая ошибка ({type(exc).__name__}).") from None
            except (ValueError, EOFError):
                raise ResearchError("API вернул некорректный JSON или сжатый ответ.") from None
        raise ResearchError("Исчерпаны попытки запроса.")


def validate_page(data):
    if not isinstance(data, dict):
        raise ResearchError("Неожиданная структура ответа API.")
    meta, rows = data.get("meta"), data.get("rows")
    if not isinstance(meta, dict) or not isinstance(rows, list):
        raise ResearchError("В ответе отсутствуют meta или rows.")
    size = meta.get("size")
    if type(size) is not int or size < 0 or any(not isinstance(r, dict) for r in rows):
        raise ResearchError("Некорректные meta.size или rows.")
    return size, rows


def project_catalog_row(row: dict, archived: bool, scope: str):
    """Никаких цен, остатков, ссылок авторизации или иных полей в снимке."""
    if not isinstance(row.get("id"), str) or not row["id"]:
        raise ResearchError("Позиция без идентификатора; снимок не завершён.")
    if not isinstance(row.get("name"), str):
        raise ResearchError("Наименование отсутствует либо не является строкой.")
    actual = row.get("archived")
    if actual is not None and (type(actual) is not bool or actual != archived):
        raise ResearchError("Признак архивности не соответствует фильтру; проверьте API.")
    meta = row.get("meta") or {}
    if not isinstance(meta, dict):
        raise ResearchError("Некорректные метаданные позиции.")
    return {
        "id": row["id"], "name": row["name"],  # исходное имя, без преобразований
        "code": row.get("code"), "article": row.get("article"),
        "pathName": row.get("pathName"),
        "archived": archived if actual is None else actual,
        "archived_source": "filter" if actual is None else "field",
        "type": meta.get("type") or (scope if scope == "product" else None),
    }


def probe(client, scope: str, limit: int = 5):
    groups = []
    for archived in (False, True):
        total, rows = client.page(scope, archived, limit, 0)
        if len(rows) > limit or len(rows) != min(limit, total):
            raise ResearchError("Размер диагностической страницы неожиданно отличается от meta.size/limit.")
        projected = [project_catalog_row(row, archived, scope) for row in rows]
        groups.append({
            "archived": archived,
            "meta_size": total,
            "sample_size": len(rows),
            "present_fields": {
                field: sum(field in row for row in rows) for field in FIELDS
            },
            "observed_types": sorted({str(row["type"]) for row in projected}),
            "archived_inferred_count": sum(r["archived_source"] == "filter" for r in projected),
        })
    return {"scope": scope, "groups": groups}
