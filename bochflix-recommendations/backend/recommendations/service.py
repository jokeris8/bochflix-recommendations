"""
RecommendationService — фасад модуля: приём событий, готовые подборки из TTL-кэша,
расчёт «на лету» по готовым таблицам, фоновый пересчёт и graceful degradation.
"""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

from . import repository as repo
from .cache import TTLCache
from .config import RecommendationConfig, load_config
from .events import COMPLETION_THRESHOLD, normalize_event_type
from .pipeline import (
    LinearRanker, PipelineEnv, RankedItem, UserContext, apply_business_rules, build_context, item_similarities,
)
from .profile import process_pending_events
from .snapshot import Item, Snapshot, build_snapshot
from .strategy import Shelf, StrategySelector, TITLE_TRENDING, trending_ranked
from .util import to_iso, utcnow
from .vectors import SparseVector, cosine

log = logging.getLogger("bochflix.recommendations")

TITLE_SIMILAR = "Похожие фильмы и сериалы"


def item_to_dict(item: Item, score: Optional[float] = None, reason: Optional[str] = None) -> Dict[str, Any]:
    return {
        "id": item.id, "pnr": item.pnr, "title": item.title, "poster_url": item.poster_url,
        "mobile_poster": item.mobile_poster, "banner": item.banner, "movie_page_url": item.movie_page_url,
        "duration": item.duration, "quality": item.quality, "rating": item.rating,
        "category_ids": list(item.genres), "score": score, "reason": reason,
    }


def shelf_to_dict(shelf: Shelf) -> Dict[str, Any]:
    return {"key": shelf.key, "title": shelf.title, "items": [item_to_dict(r.item, r.score, r.reason) for r in shelf.items]}


class RecommendationService:
    def __init__(self, session_factory: Callable[[], Any], cfg: Optional[RecommendationConfig] = None,
                 clock: Callable[[], datetime] = utcnow):
        self.cfg = cfg or load_config()
        self._factory = session_factory
        self._clock = clock
        self.cache = TTLCache(maxsize=self.cfg.cache_max_entries)
        self.selector = StrategySelector(self.cfg)
        self._snapshot: Optional[Snapshot] = None
        self._snapshot_lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self._schema_ready = False

    # ------------------------------------------------------------------ инфраструктура
    @contextmanager
    def _session(self):
        s = self._factory()
        try:
            yield s
        finally:
            s.close()

    def ensure_schema(self) -> None:
        if self._schema_ready:
            return
        with self._session() as s:
            repo.create_schema(s)
        self._schema_ready = True

    def get_snapshot(self, force: bool = False) -> Snapshot:
        with self._snapshot_lock:
            snap, now = self._snapshot, self._clock()
            stale = snap is None or (now - snap.built_at).total_seconds() > self.cfg.snapshot_ttl
            if force or stale:
                self.ensure_schema()
                with self._session() as s:
                    snap = build_snapshot(s, self.cfg, now)
                self._snapshot = snap
            return snap

    # ------------------------------------------------------------------ приём событий (POST /events)
    def ingest_event(self, user_id: int, content_id: int, event: str, progress_seconds: Optional[float] = None,
                     duration_seconds: Optional[float] = None, completed: Optional[bool] = None) -> str:
        """Один дешёвый INSERT. Возвращает 'accepted' | 'duplicate'. ValueError — неверный тип, LookupError — нет фильма."""
        etype = normalize_event_type(event, progress_seconds, duration_seconds, completed)
        self.ensure_schema()
        now = self._clock()
        with self._session() as s:
            if not repo.movie_exists(s, content_id):
                raise LookupError(f"Контент {content_id} не найден")
            since = now - timedelta(hours=self.cfg.event_dedup_window_hours)
            if repo.find_recent_duplicate(s, user_id, content_id, etype.value, since):
                return "duplicate"  # не даём накрутить баллы повторами (heartbeat, переключение избранного)
            repo.insert_event(s, user_id, content_id, etype.value, now, progress_seconds, duration_seconds)
            s.commit()
        return "accepted"

    # ------------------------------------------------------------------ envelope / fallback
    def _envelope(self, strategy: str, shelves: List[Shelf], user_id: Optional[int] = None,
                  actions: int = 0, degraded: bool = False) -> Dict[str, Any]:
        return {
            "user_id": user_id, "strategy": strategy, "positive_actions": actions, "degraded": degraded,
            "generated_at": to_iso(self._clock()), "cached": False,
            "shelves": [shelf_to_dict(sh) for sh in shelves if sh.items],
        }

    def _fallback_trending(self, age_limit: Optional[int], user_id: Optional[int] = None) -> Dict[str, Any]:
        """Graceful degradation: при ЛЮБОЙ ошибке расчёта — глобальные тренды; если сломан и снимок — прямой SQL."""
        try:
            return {**self._trending_compute(age_limit, self.cfg.shelf_size), "user_id": user_id,
                    "strategy": "fallback_trending", "degraded": True}
        except Exception:
            log.exception("Fallback через снимок не удался, читаем movies напрямую")
        try:
            with self._session() as s:
                rows = repo.load_top_movies_plain(s, self.cfg.shelf_size)
            items = [{"id": r["id"], "pnr": r["pnr"], "title": r["title"], "poster_url": r.get("poster_url"),
                      "mobile_poster": r.get("mobile_poster"), "banner": r.get("banner"),
                      "movie_page_url": r.get("movie_page_url"), "duration": r.get("duration"),
                      "quality": r.get("quality"), "rating": r.get("rating"),
                      "category_ids": list(repo.parse_ids(r.get("category_ids"))), "score": None, "reason": "top_rated"}
                     for r in rows]
            shelves = [{"key": "trending", "title": TITLE_TRENDING, "items": items}] if items else []
        except Exception:
            log.exception("Прямое чтение movies тоже не удалось — возвращаем пустую подборку")
            shelves = []
        return {"user_id": user_id, "strategy": "fallback_trending", "positive_actions": 0, "degraded": True,
                "generated_at": to_iso(self._clock()), "cached": False, "shelves": shelves}

    # ------------------------------------------------------------------ GET /personal
    def personal(self, user_id: Optional[int], age_limit: Optional[int] = None, force: bool = False) -> Dict[str, Any]:
        key = ("personal", user_id, age_limit)
        if not force:
            cached = self.cache.get(key)
            if cached is not None:
                return {**cached, "cached": True}
        try:
            result = self._personal_compute(user_id, age_limit)
        except Exception:
            log.exception("Ошибка расчёта персональных рекомендаций user=%s — отдаём тренды", user_id)
            return self._fallback_trending(age_limit, user_id)  # деградированный ответ в кэш не кладём
        self.cache.set(key, result, self.cfg.personal_ttl if user_id is not None else self.cfg.global_ttl)
        return result

    def _personal_compute(self, user_id: Optional[int], age_limit: Optional[int]) -> Dict[str, Any]:
        snap = self.get_snapshot()
        with self._session() as s:
            ctx = build_context(s, snap, self.cfg, user_id, age_limit)
            strategy = self.selector.select(user_id, ctx.positive_actions)
            env = PipelineEnv(s, snap, self.cfg, self._clock())
            shelves = strategy.build(ctx, env)
        return self._envelope(strategy.name, shelves, user_id, ctx.positive_actions)

    # ------------------------------------------------------------------ GET /trending
    def trending(self, age_limit: Optional[int] = None, limit: Optional[int] = None) -> Dict[str, Any]:
        limit = limit or self.cfg.shelf_size
        key = ("trending", age_limit, limit)
        cached = self.cache.get(key)
        if cached is not None:
            return {**cached, "cached": True}
        try:
            result = self._trending_compute(age_limit, limit)
        except Exception:
            log.exception("Ошибка расчёта трендов — прямое чтение каталога")
            return self._fallback_trending(age_limit)
        self.cache.set(key, result, self.cfg.global_ttl)
        return result

    def _trending_compute(self, age_limit: Optional[int], limit: int) -> Dict[str, Any]:
        snap = self.get_snapshot()
        ctx = UserContext(None, SparseVector(), 0, set(), age_limit, [],
                          {i: it for i, it in snap.items.items() if _age_ok(it, age_limit)})
        env = PipelineEnv(None, snap, self.cfg, self._clock())  # session для трендов не нужна
        ranked = apply_business_rules(trending_ranked(ctx, env), ctx, limit)
        return self._envelope("trending", [Shelf("trending", TITLE_TRENDING, ranked)])

    # ------------------------------------------------------------------ GET /similar/{id}
    def similar(self, content_id: int, age_limit: Optional[int] = None, limit: Optional[int] = None) -> Dict[str, Any]:
        limit = limit or self.cfg.shelf_size
        key = ("similar", content_id, age_limit, limit)
        cached = self.cache.get(key)
        if cached is not None:
            return {**cached, "cached": True}
        snap = self.get_snapshot()
        if content_id not in snap.items:
            snap = self.get_snapshot(force=True)  # фильм мог быть добавлен после последнего снимка
            if content_id not in snap.items:
                raise LookupError(f"Контент {content_id} не найден")
        try:
            pool = {i: it for i, it in snap.items.items() if _age_ok(it, age_limit)}
            with self._session() as s:
                sims = item_similarities(content_id, PipelineEnv(s, snap, self.cfg, self._clock()), pool)
            ranked = [RankedItem(snap.items[c], round(v, 6), "similar", ["item_to_item"]) for c, v in sims.items()]
            ranked.sort(key=lambda r: (-r.score, -r.item.id))
            result = self._envelope("similar", [Shelf("similar", TITLE_SIMILAR, ranked[:limit])])
        except Exception:
            log.exception("Ошибка блока «Похожее» для %s — блок скрывается", content_id)
            return self._envelope("similar", [], degraded=True)
        self.cache.set(key, result, self.cfg.global_ttl)
        return result

    # ------------------------------------------------------------------ GET /next?after=
    def next_content(self, after: int, user_id: Optional[int] = None, progress: Optional[float] = None,
                     age_limit: Optional[int] = None) -> Dict[str, Any]:
        """
        Сериал: следующая серия сезона -> первая серия следующего сезона -> релевантный контент.
        Фильм: при прогрессе >= 90 % — следующий релевантный фильм. Автозапуска нет — только предложение.
        progress — доля 0..1 (значения > 1 трактуются как проценты).
        """
        snap = self.get_snapshot()
        cur = snap.items.get(after) or self.get_snapshot(force=True).items.get(after)
        if cur is None:
            raise LookupError(f"Контент {after} не найден")
        snap = self.get_snapshot()
        if progress is not None and progress > 1.0:
            progress /= 100.0

        if cur.series_id is not None:
            nxt = _next_episode(cur, snap, age_limit)
            if nxt is not None:
                return {"kind": "next_episode", "reason": "next_episode_in_series", "item": item_to_dict(nxt)}
        elif progress is not None and progress < COMPLETION_THRESHOLD:
            return {"kind": None, "reason": "progress_below_threshold", "item": None}

        try:
            with self._session() as s:
                ctx = build_context(s, snap, self.cfg, user_id, age_limit)
                ctx.watched.add(after)
                ctx.eligible.pop(after, None)
                env = PipelineEnv(s, snap, self.cfg, self._clock())
                sims = item_similarities(after, env, ctx.eligible)
                ranked_all = LinearRanker().rank(sims.keys(), {}, ctx, env)
                # релевантность = сходство с только что просмотренным (главное) + ранжирование как тай-брейк
                ranked_all.sort(key=lambda r: (-(sims[r.item.id] + 0.25 * r.score), -r.item.id))
                picked = apply_business_rules(ranked_all, ctx, 1)
            if picked:
                return {"kind": "recommended", "reason": "relevant_to_watched",
                        "item": item_to_dict(picked[0].item, picked[0].score, "similar_to_seed")}
        except Exception:
            log.exception("Ошибка выбора следующего контента после %s", after)
        return {"kind": None, "reason": "nothing_to_suggest", "item": None}

    # ------------------------------------------------------------------ фоновый пересчёт
    def refresh(self, force: bool = False) -> Dict[str, Any]:
        """
        Тик планировщика (каждые 10–15 мин) либо ручной запуск:
        новые фильмы -> события в баллы -> популярность 30 дн. -> снимок -> сброс/прогрев кэшей.
        """
        if not self._refresh_lock.acquire(blocking=False):
            return {"skipped": True, "reason": "refresh already running"}
        try:
            self.ensure_schema()
            now = self._clock()
            with self._session() as s:
                processed = process_pending_events(s, self.cfg, now=now)
                stats = repo.compute_popularity(s, now - timedelta(days=self.cfg.popularity_window_days), self.cfg)
                repo.replace_item_stats(s, stats, now)
                purged = repo.purge_old_events(s, now - timedelta(days=self.cfg.event_retention_days))
                if purged:
                    s.commit()
            snap = self.get_snapshot(force=True)

            if force:
                self.cache.clear()
            else:
                self.cache.invalidate_users(processed.users)
            prewarmed = 0
            for key in (("trending", None, self.cfg.shelf_size),):
                if force or self.cache.get(key) is None:  # глобальный кэш живёт 1 час
                    self.trending(None, self.cfg.shelf_size)
            for uid in sorted(processed.users)[: self.cfg.prewarm_max_users]:
                if not self.cfg.is_synthetic(uid):
                    self.personal(uid, None, force=True)
                    prewarmed += 1
            return {"skipped": False, "events_processed": processed.events, "users_updated": len(processed.users),
                    "items_in_catalog": len(snap.items), "users_in_matrix": len(snap.user_vectors),
                    "personal_caches_prewarmed": prewarmed, "old_events_purged": purged}
        finally:
            self._refresh_lock.release()

    # ------------------------------------------------------------------ синтетика / матрица (служебное)
    def seed_synthetic(self, n_users: Optional[int] = None, seed: int = 42, reset: bool = True) -> Dict[str, Any]:
        from .synthetic import seed_synthetic_users
        self.ensure_schema()
        with self._session() as s:
            if reset:
                repo.delete_synthetic(s, self.cfg.synthetic_id_start)
            summary = seed_synthetic_users(s, self.cfg, n_users=n_users, seed=seed, now=self._clock())
        refreshed = self.refresh(force=True)
        return {"users": summary.users, "events": summary.events,
                "user_id_range": [summary.first_user_id, summary.last_user_id],
                "clusters": summary.clusters, "refresh": refreshed}

    def clear_synthetic(self) -> Dict[str, Any]:
        self.ensure_schema()
        with self._session() as s:
            repo.delete_synthetic(s, self.cfg.synthetic_id_start)
        refreshed = self.refresh(force=True)
        return {"cleared": True, "refresh": refreshed}

    def export_matrix(self, user_ids: Optional[List[int]] = None) -> Dict[str, Any]:
        self.ensure_schema()
        with self._session() as s:
            return repo.export_matrix(s, user_ids)

    def user_profile(self, user_id: int, top_neighbors: int = 5) -> Dict[str, Any]:
        """Для защиты работы: баллы по жанрам, число действий и ближайшие соседи по косинусу."""
        snap = self.get_snapshot(force=True)
        with self._session() as s:
            vec = repo.load_user_vector(s, user_id)
            actions = repo.load_positive_actions(s, user_id)
        mine = SparseVector(vec)
        sims = sorted(((cosine(mine, v), uid) for uid, v in snap.user_vectors.items() if uid != user_id), reverse=True)
        return {
            "user_id": user_id, "positive_actions": actions,
            "strategy": self.selector.select(user_id, actions).name,
            "genre_scores": {snap.genres.get(g, str(g)): round(v, 3) for g, v in sorted(vec.items(), key=lambda x: -x[1])},
            "nearest_neighbors": [{"user_id": u, "cosine": round(c, 4)} for c, u in sims[:top_neighbors] if c > 0],
        }


# ---------------------------------------------------------------------- хелперы

def _age_ok(item: Item, age_limit: Optional[int]) -> bool:
    return age_limit is None or item.age_rating is None or item.age_rating <= age_limit


def _next_episode(cur: Item, snap: Snapshot, age_limit: Optional[int]) -> Optional[Item]:
    """Серия -> следующая в сезоне -> первая серия следующего сезона -> None (серий больше нет)."""
    siblings = [i for i in snap.items.values()
                if i.series_id == cur.series_id and i.season is not None and i.episode is not None and _age_ok(i, age_limit)]
    ordered = sorted(siblings, key=lambda i: (i.season, i.episode))
    cur_key = (cur.season or 0, cur.episode or 0)
    for it in ordered:
        if (it.season, it.episode) > cur_key:
            return it
    return None


# ---------------------------------------------------------------------- синглтон для роутера

_service: Optional[RecommendationService] = None
_service_lock = threading.Lock()


def configure_service(service: Optional[RecommendationService]) -> None:
    global _service
    _service = service


def get_service() -> RecommendationService:
    """Ленивый синглтон на SessionLocal проекта (импортируется только здесь, чтобы модуль оставался изолированным)."""
    global _service
    with _service_lock:
        if _service is None:
            from backend.database import SessionLocal  # noqa: WPS433
            _service = RecommendationService(SessionLocal)
        return _service
