"""
Начисление баллов заинтересованности: сырые события -> user_genre_interests.

Вызывается фоновым планировщиком (не в момент HTTP-запроса), поэтому POST /events делает
один дешёвый INSERT, а запись в профили идёт пачками — это снимает нагрузку на SQLite
с единственным писателем.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, Set, Tuple, TYPE_CHECKING

from . import repository as repo
from .config import RecommendationConfig
from .events import EventType
from .util import from_iso, to_iso, utcnow

if TYPE_CHECKING:  # pragma: no cover
    from sqlalchemy.orm import Session


@dataclass
class ProcessResult:
    events: int = 0
    users: Set[int] = field(default_factory=set)


def process_pending_events(
    session: "Session",
    cfg: RecommendationConfig,
    batch_size: int = 2000,
    max_batches: int = 100,
    now: datetime | None = None,
) -> ProcessResult:
    """
    Для каждого необработанного события (в порядке поступления):
      * каждому жанру фильма начисляется вес события (EARLY_EXIT = -1.0), итог жанра не ниже 0.0;
      * обновляется агрегат «пользователь — фильм» (для collaborative / «просмотрено»);
      * для положительных событий растёт счётчик действий (вход StrategySelector).
    """
    now = now or utcnow()
    result = ProcessResult()
    genres = repo.load_genres(session)
    movie_genres: Dict[int, Tuple[int, ...]] = {
        int(r["id"]): tuple(g for g in repo.parse_ids(r.get("category_ids")) if g in genres)
        for r in repo.load_catalog_rows(session)
    }

    for _ in range(max_batches):
        events = repo.fetch_pending_events(session, batch_size)
        if not events:
            break
        users = sorted({int(e["user_id"]) for e in events})
        vectors = repo.load_user_vectors(session, users)
        item_rows = repo.load_user_item_scores_for(session, users)
        states = repo.load_user_states(session, users)

        dirty_vec: Set[Tuple[int, int]] = set()
        dirty_items: Set[Tuple[int, int]] = set()
        dirty_users: Set[int] = set()

        for e in events:
            uid, cid = int(e["user_id"]), int(e["content_id"])
            etype = str(e["event_type"])
            weight = cfg.event_weights.get(etype, 0.0)

            vec = vectors.setdefault(uid, {})
            for g in movie_genres.get(cid, ()):
                vec[g] = max(0.0, vec.get(g, 0.0) + weight)  # не опускаем жанр ниже 0.0
                dirty_vec.add((uid, g))

            rec = item_rows.setdefault(
                (uid, cid), {"user_id": uid, "content_id": cid, "score": 0.0, "completed": 0, "last_event_at": None}
            )
            rec["score"] = max(0.0, float(rec["score"]) + weight)
            if etype == EventType.COMPLETED.value:
                rec["completed"] = 1
            rec["last_event_at"] = to_iso(max(from_iso(rec["last_event_at"]), from_iso(e["created_at"]))) if rec["last_event_at"] else str(e["created_at"])
            dirty_items.add((uid, cid))

            if weight > 0:
                states[uid] = states.get(uid, 0) + 1
            dirty_users.add(uid)

        repo.upsert_vector_rows(session, [{"user_id": u, "genre_id": g, "score": vectors[u][g]} for u, g in dirty_vec], now)
        repo.upsert_item_scores(session, [item_rows[k] for k in dirty_items])
        repo.upsert_user_states(session, {u: states.get(u, 0) for u in dirty_users}, now)
        repo.mark_events_processed(session, [int(e["id"]) for e in events])
        session.commit()  # одна короткая транзакция на пачку

        result.events += len(events)
        result.users |= set(users)
    return result
