import argparse
import json
from pathlib import Path
import sys

from .client import SCOPES, ReadOnlyClient, ResearchError, probe, token_from_environment
from .snapshot import load_snapshot, write_snapshot
from .profile import profile


def main():
    parser = argparse.ArgumentParser(description="Этап 0: диагностика, снимок, анализ справочника")
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("probe", help="Две небольшие диагностические GET-страницы")
    p.add_argument("--scope", choices=SCOPES, default="product")
    p.add_argument("--limit", type=int, default=5, choices=range(1, 11), metavar="1..10")
    p = commands.add_parser("snapshot", help="Фиксированный снимок каталога")
    p.add_argument("--scope", choices=SCOPES, default="product")
    p.add_argument("--page-size", type=int, default=100)
    p.add_argument("--output-dir", type=Path, default=Path("data/raw"))
    p = commands.add_parser("analyze", help="Локальная агрегированная статистика")
    p.add_argument("snapshot", type=Path, help="Путь к JSONL")
    p.add_argument("--output-dir", type=Path, default=Path("results"))
    args = parser.parse_args()
    try:
        if args.command == "probe":
            result = probe(ReadOnlyClient(token_from_environment()), args.scope, args.limit)
        elif args.command == "snapshot":
            if not 1 <= args.page_size <= 1000:
                raise ResearchError("--page-size должен быть от 1 до 1000.")
            data, manifest, info = write_snapshot(ReadOnlyClient(token_from_environment()),
                args.scope, args.output_dir, args.page_size)
            result = {"snapshot": str(data), "manifest": str(manifest),
                      "counts": info["counts"], "sha256": info["sha256"]}
        else:
            records, info = load_snapshot(args.snapshot)
            result = profile(records, info)
            args.output_dir.mkdir(parents=True, exist_ok=True)
            path = args.output_dir / f"{args.snapshot.stem}.profile.json"
            path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8")
            result["report"] = str(path)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ResearchError, OSError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
