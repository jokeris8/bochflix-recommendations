"""
CLI для демонстрации и администрирования (запуск из корня проекта):

    python -m backend.recommendations init                # создать таблицы
    python -m backend.recommendations seed [--users 50]   # сгенерировать синтетических пользователей + пересчёт
    python -m backend.recommendations refresh             # принудительный пересчёт матрицы и кэша
    python -m backend.recommendations matrix [--csv f]    # матрица заинтересованности [user_id, жанры...]
    python -m backend.recommendations demo                # сквозная демонстрация: холодный старт -> гибрид -> персональная
    python -m backend.recommendations clear               # удалить синтетические данные
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from typing import List, Optional

from .service import RecommendationService, get_service

DEMO_USER_ID_OFFSET = 999  # synthetic_id_start + 999 = 901000 — внутри зарезервированного диапазона


def _print_matrix(matrix: dict, limit: int = 8) -> None:
    cols = matrix["columns"]
    print("  " + " | ".join(f"{c[:11]:>11}" for c in cols))
    for row in matrix["rows"][:limit]:
        print("  " + " | ".join(f"{v:>11}" for v in row))
    if len(matrix["rows"]) > limit:
        print(f"  ... всего строк: {len(matrix['rows'])}")


def _print_shelves(result: dict, per_shelf: int = 5) -> None:
    print(f"  стратегия: {result['strategy']}, положительных действий: {result['positive_actions']}")
    for sh in result["shelves"]:
        print(f"  [{sh['title']}]")
        for it in sh["items"][:per_shelf]:
            print(f"     - #{it['id']:<4} {it['title'][:38]:<38} score={it['score']} reason={it['reason']}")


def cmd_demo(svc: RecommendationService) -> None:
    from .events import EventType
    from . import repository as repo
    from .util import utcnow

    print("=== 1. Синтетические пользователи (холодный старт) ===")
    out = svc.seed_synthetic()
    print(f"  создано пользователей: {out['users']}, событий: {out['events']}, ID {out['user_id_range'][0]}..{out['user_id_range'][1]}")
    for c in out["clusters"].values():
        print(f"  - {c['title']}: {c['users']} польз.; жанры: {', '.join(c['genres'])}")
    print("\n=== 2. Матрица заинтересованности (первые строки) ===")
    _print_matrix(svc.export_matrix())

    # Демо-пользователь: любит жанры первого кластера, ID в зарезервированном диапазоне -> безопасно удаляется `clear`
    uid = svc.cfg.synthetic_id_start + DEMO_USER_ID_OFFSET
    snap = svc.get_snapshot(force=True)
    liked_genres = set(next(iter(out["clusters"].values()))["genres"])
    liked = [i for i in snap.items.values() if {snap.genres[g] for g in i.genres} & liked_genres]
    if len(liked) < 12:
        liked = list(snap.items.values())
    plan = [EventType.ACTIVE_VIEW, EventType.COMPLETED, EventType.FAVORITE_ADDED]

    def push(n_from: int, n_to: int) -> None:
        with svc._session() as s:
            for k in range(n_from, n_to):
                it = liked[k % len(liked)]
                repo.insert_event(s, uid, it.id, plan[k % 3].value, utcnow(), synthetic=True)
            s.commit()
        svc.refresh()

    print(f"\n=== 3. Новый пользователь {uid}: 0 действий -> ColdStartStrategy ===")
    _print_shelves(svc.personal(uid, force=True))
    print("\n=== 4. После 6 действий -> гибрид 50/50 ===")
    push(0, 6)
    _print_shelves(svc.personal(uid, force=True))
    print("\n=== 5. После 12 действий -> PersonalStrategy ===")
    push(6, 12)
    _print_shelves(svc.personal(uid, force=True))
    print("\n=== 6. Профиль демо-пользователя и ближайшие соседи (cosine) ===")
    print(json.dumps(svc.user_profile(uid), ensure_ascii=False, indent=2))
    print("\nГотово. Удалить тестовые данные: python -m backend.recommendations clear")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m backend.recommendations", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    p = sub.add_parser("seed")
    p.add_argument("--users", type=int, default=None)
    p.add_argument("--seed", type=int, default=42)
    sub.add_parser("refresh")
    p = sub.add_parser("matrix")
    p.add_argument("--csv", default=None)
    sub.add_parser("demo")
    sub.add_parser("clear")
    args = parser.parse_args(argv)

    svc = get_service()
    svc.ensure_schema()
    if args.cmd == "init":
        print("Таблицы рекомендаций созданы.")
    elif args.cmd == "seed":
        print(json.dumps(svc.seed_synthetic(args.users, args.seed), ensure_ascii=False, indent=2, default=str))
    elif args.cmd == "refresh":
        print(json.dumps(svc.refresh(force=True), ensure_ascii=False, indent=2))
    elif args.cmd == "matrix":
        m = svc.export_matrix()
        if args.csv:
            with open(args.csv, "w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(m["columns"])
                w.writerows(m["rows"])
            print(f"Записано {len(m['rows'])} строк в {args.csv}")
        else:
            _print_matrix(m, limit=20)
    elif args.cmd == "demo":
        cmd_demo(svc)
    elif args.cmd == "clear":
        print(json.dumps(svc.clear_synthetic(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
