"""
Слой доступа к данным модуля рекомендаций. Весь SQL здесь, через `session.execute(text(...))`.
Читает существующие таблицы `movies` и `categories` ТОЛЬКО на чтение.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple, TYPE_CHECKING

from sqlalchemy import text

from .config import RecommendationConfig
from .schema import DDL
from .util import chunks, from_iso, in_clause, to_iso

if TYPE_CHECKING:  # pragma: no cover
    from sqlalchemy.orm import Session

Row = Dict[str, Any]

CATALOG_COLUMNS = (
    "id, pnr, title, poster_url, mobile_poster, banner, movie_page_url, "
    "duration, quality, rating, category_tag, category_ids"
)


# ----------------------------------------------------------------------------- схема

def create_schema(session: "Session") -> None:
    for stmt in DDL:
        session.execute(text(stmt))
    session.commit()


# ----------------------------------------------------------------------------- каталог (read-only)

def parse_ids(raw: Any) -> Tuple[int, ...]:
    """
    Тихая версия правила проекта (backend/utils/category_parser.py): любой некорректный токен
    делает строку невалидной -> (). Без логирования, чтобы не спамить каждый пересчёт.
    """
    if raw is None:
        return ()
    if isinstance(raw, int):
        return (raw,) if raw > 0 else ()
    tokens = [t.strip() for t in str(raw).replace(";", ",").split(",") if t.strip()]
    ids: List[int] = []
    for t in tokens:
        if not t.isdigit() or int(t) <= 0:
            return ()
        ids.append(int(t))
    return tuple(sorted(set(ids)))


def load_genres(session: "Session") -> Dict[int, str]:
    """Жанры = категории каталога (кроме служебной категории id=0)."""
    rows = session.execute(text("SELECT id, name, slug FROM categories WHERE id > 0 ORDER BY id")).mappings().all()
    return {int(r["id"]): str(r["name"]) for r in rows}


def load_genre_slugs(session: "Session") -> Dict[int, str]:
    rows = session.execute(text("SELECT id, slug FROM categories WHERE id > 0 ORDER BY id")).mappings().all()
    return {int(r["id"]): str(r["slug"] or "") for r in rows}


def load_catalog_rows(session: "Session") -> List[Row]:
    rows = session.execute(text(f"SELECT {CATALOG_COLUMNS} FROM movies ORDER BY id")).mappings().all()
    return [dict(r) for r in rows]


def movie_exists(session: "Session", content_id: int) -> bool:
    return session.execute(text("SELECT 1 FROM movies WHERE id = :id"), {"id": content_id}).scalar() is not None


def load_top_movies_plain(session: "Session", limit: int) -> List[Row]:
    """Последний рубеж деградации: самые высокие рейтинги прямо из movies, без снимка и кэша."""
    rows = session.execute(
        text(f"SELECT {CATALOG_COLUMNS} FROM movies ORDER BY COALESCE(rating, 0) DESC, id DESC LIMIT :n"),
        {"n": limit},
    ).mappings().all()
    return [dict(r) for r in rows]


# ----------------------------------------------------------------------------- метаданные контента

def sync_content_meta(session: "Session", catalog: Sequence[Row], cfg: RecommendationConfig, now: datetime) -> int:
    """
    Дозаполняет rec_content_meta для фильмов, которых там ещё нет.
    В movies нет даты добавления, поэтому:
      * при ПЕРВОЙ синхронизации возраст оценивается по порядку id (чем больше id — тем новее),
        для category_tag new/new_popular возраст ограничивается backfill_new_age_days;
      * фильмы, появившиеся позже, получают added_at = now.
    Возраст (age_rating) и данные сериала задаются админом прямо в rec_content_meta.
    """
    if not catalog:
        return 0
    existing = {int(r["content_id"]) for r in session.execute(text("SELECT content_id FROM rec_content_meta")).mappings().all()}
    first_run = not existing
    max_id = max(int(r["id"]) for r in catalog)
    params = []
    for r in catalog:
        cid = int(r["id"])
        if cid in existing:
            continue
        age_days = 0.0
        if first_run:
            age_days = min((max_id - cid) * cfg.backfill_days_per_id, cfg.backfill_max_age_days)
            if r.get("category_tag") in ("new", "new_popular"):
                age_days = min(age_days, cfg.backfill_new_age_days)
        params.append({"cid": cid, "added": to_iso(now - timedelta(days=age_days))})
    if params:
        session.execute(text("INSERT OR IGNORE INTO rec_content_meta (content_id, added_at) VALUES (:cid, :added)"), params)
        session.commit()
    return len(params)


def load_content_meta(session: "Session") -> Dict[int, Row]:
    rows = session.execute(
        text("SELECT content_id, added_at, age_rating, series_id, season, episode FROM rec_content_meta")
    ).mappings().all()
    return {int(r["content_id"]): dict(r) for r in rows}


# ----------------------------------------------------------------------------- события

def find_recent_duplicate(session: "Session", user_id: int, content_id: int, event_type: str, since: datetime) -> bool:
    row = session.execute(
        text(
            "SELECT 1 FROM rec_events WHERE user_id = :u AND content_id = :c AND event_type = :t "
            "AND created_at >= :since LIMIT 1"
        ),
        {"u": user_id, "c": content_id, "t": event_type, "since": to_iso(since)},
    ).scalar()
    return row is not None


def insert_event(
    session: "Session",
    user_id: int,
    content_id: int,
    event_type: str,
    created_at: datetime,
    progress_seconds: Optional[float] = None,
    duration_seconds: Optional[float] = None,
    synthetic: bool = False,
) -> None:
    session.execute(
        text(
            "INSERT INTO rec_events (user_id, content_id, event_type, progress_seconds, duration_seconds, "
            "created_at, processed, synthetic) VALUES (:u, :c, :t, :p, :d, :ts, 0, :s)"
        ),
        {
            "u": user_id, "c": content_id, "t": event_type, "p": progress_seconds,
            "d": duration_seconds, "ts": to_iso(created_at), "s": 1 if synthetic else 0,
        },
    )


def insert_events_bulk(session: "Session", events: Sequence[Row]) -> None:
    if not events:
        return
    session.execute(
        text(
            "INSERT INTO rec_events (user_id, content_id, event_type, created_at, processed, synthetic) "
            "VALUES (:u, :c, :t, :ts, 0, :s)"
        ),
        [{"u": e["user_id"], "c": e["content_id"], "t": e["event_type"], "ts": to_iso(e["created_at"]), "s": 1 if e.get("synthetic") else 0} for e in events],
    )


def fetch_pending_events(session: "Session", limit: int) -> List[Row]:
    rows = session.execute(
        text(
            "SELECT id, user_id, content_id, event_type, created_at FROM rec_events "
            "WHERE processed = 0 ORDER BY id LIMIT :n"
        ),
        {"n": limit},
    ).mappings().all()
    return [dict(r) for r in rows]


def mark_events_processed(session: "Session", ids: Sequence[int]) -> None:
    if ids:
        session.execute(text("UPDATE rec_events SET processed = 1 WHERE id = :id"), [{"id": i} for i in ids])


def purge_old_events(session: "Session", older_than: datetime) -> int:
    res = session.execute(
        text("DELETE FROM rec_events WHERE processed = 1 AND created_at < :cutoff"), {"cutoff": to_iso(older_than)}
    )
    return int(res.rowcount or 0)


def compute_popularity(session: "Session", since: datetime, cfg: RecommendationConfig) -> Dict[int, float]:
    """Σ весов событий по фильму за окно (последние N дней). Отрицательные суммы обрезаются до 0."""
    cases = " ".join(
        f"WHEN '{k}' THEN {float(v)}" for k, v in cfg.event_weights.items() if re.fullmatch(r"[A-Z_]+", k)
    )
    synth = "" if cfg.synthetic_in_popularity else " AND synthetic = 0"
    rows = session.execute(
        text(
            f"SELECT content_id, SUM(CASE event_type {cases} ELSE 0 END) AS pop FROM rec_events "
            f"WHERE created_at >= :since{synth} GROUP BY content_id"
        ),
        {"since": to_iso(since)},
    ).mappings().all()
    return {int(r["content_id"]): max(0.0, float(r["pop"] or 0.0)) for r in rows}


def replace_item_stats(session: "Session", stats: Dict[int, float], now: datetime) -> None:
    session.execute(text("DELETE FROM rec_item_stats"))
    if stats:
        session.execute(
            text("INSERT INTO rec_item_stats (content_id, popularity_30d, updated_at) VALUES (:c, :p, :ts)"),
            [{"c": c, "p": p, "ts": to_iso(now)} for c, p in stats.items()],
        )
    session.commit()


def load_item_stats(session: "Session") -> Dict[int, float]:
    rows = session.execute(text("SELECT content_id, popularity_30d FROM rec_item_stats")).mappings().all()
    return {int(r["content_id"]): float(r["popularity_30d"]) for r in rows}


# ----------------------------------------------------------------------------- профили (матрица заинтересованности)

def load_user_vectors(session: "Session", user_ids: Sequence[int]) -> Dict[int, Dict[int, float]]:
    result: Dict[int, Dict[int, float]] = {}
    for part in chunks(list(user_ids), 500):
        ph, params = in_clause("u", part)
        rows = session.execute(
            text(f"SELECT user_id, genre_id, score FROM user_genre_interests WHERE user_id IN ({ph})"), params
        ).mappings().all()
        for r in rows:
            result.setdefault(int(r["user_id"]), {})[int(r["genre_id"])] = float(r["score"])
    return result


def load_all_user_vectors(session: "Session") -> Dict[int, Dict[int, float]]:
    rows = session.execute(text("SELECT user_id, genre_id, score FROM user_genre_interests WHERE score > 0")).mappings().all()
    result: Dict[int, Dict[int, float]] = {}
    for r in rows:
        result.setdefault(int(r["user_id"]), {})[int(r["genre_id"])] = float(r["score"])
    return result


def upsert_vector_rows(session: "Session", rows: Sequence[Row], now: datetime) -> None:
    if rows:
        session.execute(
            text(
                "INSERT INTO user_genre_interests (user_id, genre_id, score, updated_at) VALUES (:u, :g, :s, :ts) "
                "ON CONFLICT(user_id, genre_id) DO UPDATE SET score = excluded.score, updated_at = excluded.updated_at"
            ),
            [{"u": r["user_id"], "g": r["genre_id"], "s": r["score"], "ts": to_iso(now)} for r in rows],
        )


def load_user_item_scores_for(session: "Session", user_ids: Sequence[int]) -> Dict[Tuple[int, int], Row]:
    result: Dict[Tuple[int, int], Row] = {}
    for part in chunks(list(user_ids), 500):
        ph, params = in_clause("u", part)
        rows = session.execute(
            text(f"SELECT user_id, content_id, score, completed, last_event_at FROM rec_user_item_scores WHERE user_id IN ({ph})"),
            params,
        ).mappings().all()
        for r in rows:
            result[(int(r["user_id"]), int(r["content_id"]))] = dict(r)
    return result


def upsert_item_scores(session: "Session", rows: Sequence[Row]) -> None:
    if rows:
        session.execute(
            text(
                "INSERT INTO rec_user_item_scores (user_id, content_id, score, completed, last_event_at) "
                "VALUES (:u, :c, :s, :done, :ts) ON CONFLICT(user_id, content_id) DO UPDATE SET "
                "score = excluded.score, completed = excluded.completed, last_event_at = excluded.last_event_at"
            ),
            [{"u": r["user_id"], "c": r["content_id"], "s": r["score"], "done": r["completed"], "ts": r["last_event_at"]} for r in rows],
        )


def load_user_states(session: "Session", user_ids: Sequence[int]) -> Dict[int, int]:
    result: Dict[int, int] = {}
    for part in chunks(list(user_ids), 500):
        ph, params = in_clause("u", part)
        rows = session.execute(
            text(f"SELECT user_id, positive_actions FROM rec_user_state WHERE user_id IN ({ph})"), params
        ).mappings().all()
        for r in rows:
            result[int(r["user_id"])] = int(r["positive_actions"])
    return result


def upsert_user_states(session: "Session", states: Dict[int, int], now: datetime) -> None:
    if states:
        session.execute(
            text(
                "INSERT INTO rec_user_state (user_id, positive_actions, updated_at) VALUES (:u, :n, :ts) "
                "ON CONFLICT(user_id) DO UPDATE SET positive_actions = excluded.positive_actions, updated_at = excluded.updated_at"
            ),
            [{"u": u, "n": n, "ts": to_iso(now)} for u, n in states.items()],
        )


# ----------------------------------------------------------------------------- чтение для конвейера

def load_user_vector(session: "Session", user_id: int) -> Dict[int, float]:
    return load_user_vectors(session, [user_id]).get(user_id, {})


def load_positive_actions(session: "Session", user_id: int) -> int:
    return load_user_states(session, [user_id]).get(user_id, 0)


def load_watched_ids(session: "Session", user_id: int) -> Set[int]:
    rows = session.execute(
        text("SELECT content_id FROM rec_user_item_scores WHERE user_id = :u AND completed = 1"), {"u": user_id}
    ).mappings().all()
    return {int(r["content_id"]) for r in rows}


def load_recent_items(session: "Session", user_id: int, limit: int, min_score: float = 1.0) -> List[int]:
    """Недавние фильмы с положительным сигналом (для «Потому что вы смотрели…» и item-to-item)."""
    rows = session.execute(
        text(
            "SELECT content_id FROM rec_user_item_scores WHERE user_id = :u AND score >= :m "
            "ORDER BY last_event_at DESC, content_id DESC LIMIT :n"
        ),
        {"u": user_id, "m": min_score, "n": limit},
    ).mappings().all()
    return [int(r["content_id"]) for r in rows]


def load_neighbor_item_scores(session: "Session", user_ids: Sequence[int], min_score: float) -> List[Tuple[int, int, float]]:
    out: List[Tuple[int, int, float]] = []
    for part in chunks(list(user_ids), 500):
        ph, params = in_clause("u", part)
        params["m"] = min_score
        rows = session.execute(
            text(f"SELECT user_id, content_id, score FROM rec_user_item_scores WHERE user_id IN ({ph}) AND score >= :m"),
            params,
        ).mappings().all()
        out.extend((int(r["user_id"]), int(r["content_id"]), float(r["score"])) for r in rows)
    return out


def load_co_occurrence(session: "Session", seed_id: int, limit: int = 100) -> Dict[int, int]:
    """Сколько пользователей с положительным сигналом по seed тоже положительно взаимодействовали с фильмом X."""
    rows = session.execute(
        text(
            "SELECT b.content_id AS cid, COUNT(*) AS n FROM rec_user_item_scores a "
            "JOIN rec_user_item_scores b ON a.user_id = b.user_id AND b.content_id <> a.content_id "
            "WHERE a.content_id = :s AND a.score > 0 AND b.score > 0 "
            "GROUP BY b.content_id ORDER BY n DESC LIMIT :n"
        ),
        {"s": seed_id, "n": limit},
    ).mappings().all()
    return {int(r["cid"]): int(r["n"]) for r in rows}


# ----------------------------------------------------------------------------- матрица и синтетика

def export_matrix(session: "Session", user_ids: Optional[Sequence[int]] = None) -> Dict[str, Any]:
    """
    Матрица заинтересованности в широком виде: [user_id, genre_1, genre_2, ...].
    Отсутствующая пара (user, genre) — 0.0.
    """
    genres = load_genres(session)
    genre_ids = list(genres)
    vectors = load_user_vectors(session, user_ids) if user_ids is not None else _all_vectors_incl_zero(session)
    rows = []
    for uid in sorted(vectors):
        vec = vectors[uid]
        rows.append([uid] + [round(vec.get(g, 0.0), 4) for g in genre_ids])
    return {"columns": ["user_id"] + [genres[g] for g in genre_ids], "genre_ids": genre_ids, "rows": rows}


def _all_vectors_incl_zero(session: "Session") -> Dict[int, Dict[int, float]]:
    rows = session.execute(text("SELECT user_id, genre_id, score FROM user_genre_interests")).mappings().all()
    result: Dict[int, Dict[int, float]] = {}
    for r in rows:
        result.setdefault(int(r["user_id"]), {})[int(r["genre_id"])] = float(r["score"])
    return result


def delete_synthetic(session: "Session", synthetic_id_start: int) -> None:
    p = {"s": synthetic_id_start}
    session.execute(text("DELETE FROM rec_events WHERE synthetic = 1 OR user_id >= :s"), p)
    session.execute(text("DELETE FROM user_genre_interests WHERE user_id >= :s"), p)
    session.execute(text("DELETE FROM rec_user_item_scores WHERE user_id >= :s"), p)
    session.execute(text("DELETE FROM rec_user_state WHERE user_id >= :s"), p)
    session.commit()
