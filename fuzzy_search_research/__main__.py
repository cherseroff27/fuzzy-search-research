import argparse
import json
from pathlib import Path
import sys

from .client import SCOPES, ReadOnlyClient, ResearchError, probe, token_from_environment
from .snapshot import load_snapshot, write_snapshot
from .profile import profile


def main():
    parser = argparse.ArgumentParser(description="Исследование: каталог и локальная разметка")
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
    for name, help_text in (("annotate", "Локальный Annotation Tool"),
                            ("annotation-export", "Экспорт разметки и истории в ZIP")):
        p = commands.add_parser(name, help=help_text)
        p.add_argument("snapshot", type=Path, nargs="?" if name == "annotate" else None, help="Путь к зафиксированному JSONL")
        p.add_argument("--dataset", type=Path, default=Path("data/benchmark/pilot_v1"))
        p.add_argument("--database", type=Path, default=None, help="По умолчанию annotations.sqlite3 в dataset")
        if name == "annotate":
            p.add_argument("--port", type=int, default=8765, choices=range(1024, 65536), metavar="1024..65535")
            p.add_argument("--comparison-run", type=Path, help="Сохранённый пилотный запуск")
            p.add_argument("--comparison-archive", type=Path, help="Экспорт экспертных меток этого пилота")
        else:
            p.add_argument("--output", type=Path, default=None, help="Новый ZIP; существующий файл не перезаписывается")
    p = commands.add_parser("annotation-inspect", help="Выборочная выгрузка оценок с названиями для аудита")
    p.add_argument("snapshot", type=Path, nargs="?", help="JSONL; по умолчанию поиск по SHA-256 пилота")
    p.add_argument("--dataset", type=Path, default=Path("data/benchmark/pilot_v1"))
    p.add_argument("--database", type=Path, default=None)
    p.add_argument("--needs", nargs="+", default=[], metavar="NEED_ID")
    p.add_argument("--pair", action="append", default=[], metavar="NEED_ID:PRODUCT_ID")
    p.add_argument("--output", type=Path, default=None, help="Новый JSON; не перезаписывается")
    p = commands.add_parser("annotation-correct", help="Проверка и применение локального плана исправлений")
    p.add_argument("plan", type=Path, help="Приватный JSON-план")
    p.add_argument("--snapshot", type=Path, default=None)
    p.add_argument("--dataset", type=Path, default=Path("data/benchmark/pilot_v1"))
    p.add_argument("--database", type=Path, default=None)
    p.add_argument("--apply", action="store_true", help="Создать резервную копию и применить; иначе только проверка")
    for name in ("pilot-run", "pilot-evaluate", "pilot-expand", "pilot-hybrid"):
        p = commands.add_parser(name)
        if name != "pilot-run":
            p.add_argument("run", type=Path)
        if name != "pilot-expand":
            p.add_argument("archive", type=Path)
        p.add_argument("--snapshot", type=Path)
        p.add_argument("--dataset", type=Path, default=Path("data/benchmark/pilot_v1"))
        if name == "pilot-run":
            p.add_argument("--exclude-need", action="append", default=[])
        if name in ("pilot-run", "pilot-hybrid"):
            p.add_argument("--output-dir", type=Path, default=Path("results"))
            p.add_argument("--repeats", type=int, default=3)
        if name == "pilot-expand":
            p.add_argument("--database", type=Path)
            p.add_argument("--apply", action="store_true")
    p = commands.add_parser("validation-sample", help="Отбор примеров для независимых запросов (без поиска)")
    p.add_argument("archive", type=Path, help="Итоговый ZIP экспертной разметки пилота")
    p.add_argument("--snapshot", type=Path)
    p.add_argument("--dataset", type=Path, default=Path("data/benchmark/pilot_v1"))
    p.add_argument("--exclude-need", action="append", default=[])
    p.add_argument("--output-dir", type=Path, default=Path("data/benchmark/validation_seed_v1"))
    p = commands.add_parser("validation-sales-sample", help="Отбор опорных товаров по отчётам продаж")
    p.add_argument("archive", type=Path)
    p.add_argument("--through", required=True, help="Последний завершённый день 90-дневного периода, YYYY-MM-DD")
    p.add_argument("--snapshot", type=Path)
    p.add_argument("--dataset", type=Path, default=Path("data/benchmark/pilot_v1"))
    p.add_argument("--exclude-need", action="append", default=[])
    p.add_argument("--exclude-root", action="append", default=[])
    p.add_argument("--output-dir", type=Path, default=Path("data/benchmark/validation_sales_seed_v1"))
    p = commands.add_parser("validation-prepare", help="Заморозить сценарии и построить независимый пул")
    p.add_argument("scenarios", type=Path)
    p.add_argument("pilot_archive", type=Path)
    p.add_argument("--seed-dir", type=Path, default=Path("data/benchmark/validation_sales_seed_v1"))
    p.add_argument("--output-dir", type=Path, default=Path("data/benchmark/validation_v1"))
    p.add_argument("--confirm-reviewed", action="store_true")
    for name in ("validation-annotate", "validation-evaluate"):
        p = commands.add_parser(name)
        p.add_argument("--run", type=Path, default=Path("data/benchmark/validation_v1"))
        if name == "validation-annotate":
            p.add_argument("--port", type=int, default=8765, choices=range(1024,65536), metavar="1024..65535")
        else:
            p.add_argument("archive", type=Path)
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
        elif args.command == "annotation-inspect":
            from .annotation_audit import find_snapshot, inspect_judgments, write_inspection
            from .annotation_data import load_workspace
            from .snapshot import utc_now
            snapshot = args.snapshot or find_snapshot(args.dataset)
            ws = load_workspace(snapshot, args.dataset)
            database = args.database or args.dataset / "annotations.sqlite3"
            report = inspect_judgments(ws, database, args.needs, args.pair)
            path = args.output or args.dataset / ("audit_inspection_" + utc_now().replace(":", "") + ".json")
            write_inspection(report, path)
            result = {"inspection": str(path), "needs": len(report["needs"]),
                      "rows": len(report["rows"]), "database_modified": False}
        elif args.command == "annotation-correct":
            from .annotation_audit import find_snapshot
            from .annotation_correction import read_plan, correct_annotations
            from .annotation_data import load_workspace
            from .annotation_store import AnnotationStore
            from .snapshot import utc_now
            import sqlite3
            ws = load_workspace(args.snapshot or find_snapshot(args.dataset), args.dataset)
            database = args.database or args.dataset / "annotations.sqlite3"
            plan, checksum = read_plan(args.plan)
            result = correct_annotations(ws, database, plan, apply=args.apply)
            result["plan_sha256"] = checksum
            if args.apply:
                # The correction is already committed; report export failures separately.
                path = args.dataset / ("annotation_audited_" + utc_now().replace(":", "") + ".zip")
                try:
                    data = AnnotationStore(database, ws).export()
                    with path.open("xb") as f:
                        f.write(data)
                    result["export"] = str(path)
                except (ResearchError, OSError, sqlite3.Error) as exc:
                    result["export_warning"] = "Исправления сохранены, но экспорт не создан: " + str(exc)
        elif args.command in ("validation-prepare", "validation-annotate", "validation-evaluate"):
            from .annotation_audit import find_snapshot
            from .annotation_data import load_workspace
            from .annotation_store import AnnotationStore
            from .validation_experiment import prepare, load_validation, evaluate_validation
            dataset=Path("data/benchmark/pilot_v1")
            pilot=load_workspace(find_snapshot(dataset),dataset)
            if args.command=="validation-prepare":
                result=prepare(pilot,args.pilot_archive,args.seed_dir,args.scenarios,args.output_dir,
                               confirmed=args.confirm_reviewed)
            elif args.command=="validation-annotate":
                import uvicorn
                from .annotation_web import create_app
                ws,_,_=load_validation(pilot,args.run)
                store=AnnotationStore(args.run/"annotations.sqlite3",ws)
                print(f"Независимая разметка: http://127.0.0.1:{args.port}",flush=True)
                uvicorn.run(create_app(ws,store),host="127.0.0.1",port=args.port,proxy_headers=False,access_log=False)
                return 0
            else:
                result=evaluate_validation(pilot,args.run,args.archive,args.output_dir)
        elif args.command == "validation-sales-sample":
            from datetime import date, datetime, timedelta, timezone
            from .annotation_audit import find_snapshot
            from .annotation_data import load_workspace
            try:
                from .validation_sales import sample_sales
            except ImportError:
                raise ResearchError('Установите зависимости: python -m pip install -e ".[test,experiment]"') from None
            try:
                through = date.fromisoformat(args.through)
            except ValueError:
                raise ResearchError("Дата --through должна иметь формат YYYY-MM-DD.") from None
            snapshot = args.snapshot or find_snapshot(args.dataset)
            ws = load_workspace(snapshot, args.dataset)
            # Do not let sales after the frozen catalogue influence the holdout.
            try:
                info = json.loads(snapshot.with_suffix(".manifest.json").read_text(encoding="utf-8"))
                started = datetime.fromisoformat(info["started_utc"])
                if started.tzinfo is None:
                    raise ValueError()
                snapshot_day = started.astimezone(timezone(timedelta(hours=3))).date()
            except (ValueError, KeyError, TypeError):
                raise ResearchError("Не удалось установить дату зафиксированного снимка.") from None
            if through >= snapshot_day:
                raise ResearchError("Период продаж должен завершиться до московской даты снимка.")
            result = sample_sales(ws, args.archive, args.exclude_need, args.output_dir,
                                  ReadOnlyClient(token_from_environment()), through, args.exclude_root)
        elif args.command == "validation-sample":
            from .annotation_audit import find_snapshot
            from .annotation_data import load_workspace
            try:
                from .validation_sample import sample_validation
            except ImportError:
                raise ResearchError('Установите зависимости: python -m pip install -e ".[test,experiment]"') from None
            ws = load_workspace(args.snapshot or find_snapshot(args.dataset), args.dataset)
            result = sample_validation(ws, args.archive, args.exclude_need, args.output_dir)
        elif args.command in ("pilot-run", "pilot-evaluate", "pilot-expand", "pilot-hybrid"):
            from .annotation_audit import find_snapshot
            from .annotation_data import load_workspace
            try:
                from .pilot_experiment import run_pilot, reevaluate, expand
            except ImportError:
                raise ResearchError('Установите зависимости: python -m pip install -e ".[test,experiment]"') from None
            ws = load_workspace(args.snapshot or find_snapshot(args.dataset), args.dataset)
            if args.command == "pilot-run":
                result = run_pilot(ws, args.archive, args.exclude_need, args.output_dir, args.repeats)
            elif args.command == "pilot-evaluate":
                result = reevaluate(ws, args.run, args.archive)
            elif args.command == "pilot-hybrid":
                from .hybrid_experiment import run_hybrid_pilot
                result = run_hybrid_pilot(ws, args.run, args.archive, args.output_dir, args.repeats)
            else:
                result = expand(ws, args.run, args.database or args.dataset / "annotations.sqlite3", args.apply)
        elif args.command in ("annotate", "annotation-export"):
            from .annotation_data import load_workspace
            from .annotation_store import AnnotationStore
            from .snapshot import utc_now
            from .annotation_audit import find_snapshot
            ws = load_workspace(args.snapshot or find_snapshot(args.dataset), args.dataset)
            database = args.database or (args.dataset / "annotations.sqlite3")
            if args.command == "annotation-export" and not database.is_file():
                raise ResearchError("База разметки не найдена. Сначала запустите annotate.")
            store = AnnotationStore(database, ws)
            if args.command == "annotate":
                try:
                    import uvicorn
                    from .annotation_web import create_app
                except ImportError:
                    raise ResearchError('Установите зависимости: python -m pip install -e ".[test]"') from None
                print(f"Локальная разметка: http://127.0.0.1:{args.port}", flush=True)
                uvicorn.run(create_app(ws, store, args.comparison_run, args.comparison_archive), host="127.0.0.1", port=args.port,
                            proxy_headers=False, access_log=False)
                return 0
            path = args.output or args.dataset / ("annotation_" + utc_now().replace(":", "") + ".zip")
            path.parent.mkdir(parents=True, exist_ok=True)
            data = store.export()
            with path.open("xb") as f:
                f.write(data)
            result = {"export": str(path), "needs": len(ws.needs), "products": len(ws.products)}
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
