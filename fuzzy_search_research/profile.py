"""Агрегированная статистика без вывода названий, кодов и идентификаторов."""
from collections import Counter
import re
import statistics

WORD = re.compile(r"[^\W_]+", re.UNICODE)
CYR = re.compile(r"[А-Яа-яЁё]")
LAT = re.compile(r"[A-Za-z]")
DIGIT = re.compile(r"\d")


def describe(records):
    names = [row["name"] for row in records]
    lengths = [len(name) for name in names]
    tokens = [token.casefold() for name in names for token in WORD.findall(name)]
    duplicate_counts = Counter(names)
    name_folds = Counter(" ".join(name.casefold().split()) for name in names)
    groups = {row["pathName"] for row in records if isinstance(row.get("pathName"), str)
              and row["pathName"].strip()}
    return {
        "positions": len(records),
        "types": dict(Counter(str(row.get("type")) for row in records)),
        "empty_names": sum(not name.strip() for name in names),
        "name_length_chars": {
            "min": min(lengths, default=0), "max": max(lengths, default=0),
            "mean": round(statistics.mean(lengths), 2) if lengths else None,
            "median": statistics.median(lengths) if lengths else None,
        },
        "word_tokens": len(tokens),
        "unique_word_tokens_casefold": len(set(tokens)),
        "distinct_exact_names": len(duplicate_counts),
        "exact_duplicate_name_groups": sum(n > 1 for n in duplicate_counts.values()),
        "positions_in_exact_duplicate_name_groups": sum(n for n in duplicate_counts.values() if n > 1),
        "casefold_whitespace_duplicate_groups": sum(n > 1 for n in name_folds.values()),
        "names_with_digits": sum(bool(DIGIT.search(n)) for n in names),
        "names_with_mixed_cyrillic_latin": sum(bool(CYR.search(n) and LAT.search(n)) for n in names),
        "names_with_non_alnum_non_space": sum(any(not c.isalnum() and not c.isspace() for c in n) for n in names),
        "names_with_repeated_whitespace": sum(bool(re.search(r"\s{2,}", n)) for n in names),
        "distinct_nonempty_group_paths": len(groups),
        "missing_code": sum(not row.get("code") for row in records),
        "missing_article": sum(not row.get("article") for row in records),
        "missing_group_path": sum(not row.get("pathName") for row in records),
        "archived_inferred_count": sum(r.get("archived_source") == "filter" for r in records),
    }


def profile(records, info):
    return {
        "profile_schema": 1,
        "snapshot_sha256": info["sha256"],
        "source_scope": info["scope"],
        "all": describe(records),
        "active": describe([row for row in records if not row["archived"]]),
        "archived": describe([row for row in records if row["archived"]]),
        "notes": [
            "Дубли наименований не означают дубли товаров.",
            "Смешение алфавитов может быть корректным (например, марка производителя).",
            "Сокращения и единицы измерения пока требуют ручной проверки.",
            "Активность означает отсутствие флага архива, не наличие на складе и не факт продаж.",
        ]
    }
