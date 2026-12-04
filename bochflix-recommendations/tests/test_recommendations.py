"""
Тесты модуля рекомендаций (backend/recommendations).

Ядро (service/pipeline/repository) проверяется на отдельной временной SQLite-БД со структурой
таблиц movies/categories как в backend/models.py — основная БД проекта не затрагивается.
Тесты HTTP-слоя и сверки со схемой реальных моделей запускаются, если установлен FastAPI.

Запуск:  pytest tests/test_recommendations.py -v
"""

import math
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.recommendations import repository as repo
from backend.recommendations.config import RecommendationConfig, load_config
from backend.recommendations.events import EventType, normalize_event_type
from backend.recommendations.profile import process_pending_events
from backend.recommendations.service import RecommendationService
from backend.recommendations.strategy import ColdStartStrategy, HybridStrategy, PersonalStrategy, StrategySelector
from backend.recommendations.synthetic import assign_clusters
from backend.recommendations.util import utcnow
from backend.recommendations.vectors import SparseVector, cosine, minmax_normalize

GENRES = {1: "Фантастика", 2: "Боевики", 3: "Драмы", 4: "Триллеры", 5: "Комедии", 6: "Семейное"}
# id фильма -> жанры; 1..12 sci-fi/action, 13..24 drama/thriller, 25..36 comedy/family
MOVIES = {}
for _i in range(1, 37):
    _block = (_i - 1) // 12
    MOVIES[_i] = [(1, 2), (3, 4), (5, 6)][_block] if _i % 2 else [(1,), (3,), (5,)][_block]

MOVIES_DDL = """
CREATE TABLE movies (
    id INTEGER PRIMARY KEY AUTOINCREMENT, pnr VARCHAR(6) UNIQUE NOT NULL, title VARCHAR(255) NOT NULL,
    description TEXT NOT NULL, plot TEXT, duration VARCHAR(50) NOT NULL, quality VARCHAR(50) NOT NULL,
    poster_url VARCHAR(500) NOT NULL, banner VARCHAR(500) NOT NULL, mobile_poster VARCHAR(500) NOT NULL,
    movie_page_url VARCHAR(500) NOT NULL, logo_url VARCHAR(500), trailer VARCHAR(500),
    is_hero_banner BOOLEAN NOT NULL DEFAULT 0, category_tag VARCHAR(50) NOT NULL DEFAULT 'none',
    category_ids VARCHAR(255) DEFAULT '', banner_desktop_url VARCHAR(500), banner_mobile_url VARCHAR(500),
    trailer_url VARCHAR(500), rating FLOAT)
"""
CATEGORIES_DDL = """
CREATE TABLE categories (id INTEGER PRIMARY KEY AUTOINCREMENT, name VARCHAR(100) NOT NULL,
    slug VARCHAR(100) UNIQUE, icon_path VARCHAR(500))
"""


@pytest.fixture()
def factory(tmp_path):
    db_file = tmp_path / "rec_test.db"
    f = sessionmaker(bind=create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False}), autoflush=False)
    with f() as s:
        s.execute(text(MOVIES_DDL))
        s.execute(text(CATEGORIES_DDL))
        s.execute(text("INSERT INTO categories (id, name, slug) VALUES (0, 'Bochflix', 'error_category')"))
        for gid, name in GENRES.items():
            s.execute(text("INSERT INTO categories (id, name, slug) VALUES (:i, :n, :s)"), {"i": gid, "n": name, "s": f"cat-{gid}"})
        for mid, gids in MOVIES.items():
            s.execute(
                text("INSERT INTO movies (id, pnr, title, description, duration, quality, poster_url, banner, mobile_poster, "
                     "movie_page_url, category_tag, category_ids, rating) VALUES (:i, :p, :t, 'd', '1 ч', 'FHD', '/p', '/b', '/m', '/mv', "
                     ":tag, :c, :r)"),
                {"i": mid, "p": f"P{mid:05d}", "t": f"Фильм {mid}", "tag": "new" if mid in (12, 24, 36) else "none",
                 "c": ",".join(map(str, gids)), "r": 5.0 + (mid % 5)},
            )
        s.commit()
    return f


@pytest.fixture()
def svc(factory):
    s = RecommendationService(factory, RecommendationConfig())
    s.ensure_schema()
    return s


def push(svc, user_id, content_id, event, **kw):
    with svc._session() as s:
        repo.insert_event(s, user_id, content_id, event.value if isinstance(event, EventType) else event, utcnow(), **kw)
        s.commit()


def vector_of(svc, user_id):
    with svc._session() as s:
        return repo.load_user_vector(s, user_id)


# ----------------------------------------------------------------------------- веса и таблица заинтересованности

def test_event_weights_are_applied_to_all_genres_of_the_movie(svc):
    push(svc, 1, 1, EventType.FAVORITE_ADDED)   # фильм 1: жанры 1,2 -> +3.0 каждому
    push(svc, 1, 1, EventType.COMPLETED)        # +2.0
    push(svc, 1, 1, EventType.ACTIVE_VIEW)      # +1.0
    push(svc, 1, 3, EventType.SHORT_SAVED)      # фильм 3: жанры 1,2 -> +2.0
    svc.refresh()
    assert vector_of(svc, 1) == {1: 8.0, 2: 8.0}


def test_early_exit_never_drops_genre_below_zero(svc):
    push(svc, 2, 13, EventType.EARLY_EXIT)      # жанры 3,4: 0 - 1 -> остаётся 0.0
    push(svc, 2, 13, EventType.ACTIVE_VIEW)     # +1
    push(svc, 2, 15, EventType.EARLY_EXIT)      # -1 -> 0
    push(svc, 2, 15, EventType.EARLY_EXIT)      # ещё раз -1 -> всё равно 0.0
    svc.refresh()
    assert vector_of(svc, 2) == {3: 0.0, 4: 0.0}


def test_matrix_export_shape(svc):
    push(svc, 5, 1, EventType.FAVORITE_ADDED)
    svc.refresh()
    m = svc.export_matrix()
    assert m["columns"] == ["user_id", *GENRES.values()]
    assert m["rows"] == [[5, 3.0, 3.0, 0.0, 0.0, 0.0, 0.0]]


def test_events_are_scored_by_scheduler_not_on_ingest(svc):
    assert svc.ingest_event(7, 1, "FAVORITE_ADDED") == "accepted"
    assert vector_of(svc, 7) == {}              # на запись при HTTP-запросе профиль не трогаем
    svc.refresh()
    assert vector_of(svc, 7) == {1: 3.0, 2: 3.0}


# ----------------------------------------------------------------------------- приём событий

def test_ingest_validation_and_dedup(svc):
    with pytest.raises(ValueError):
        svc.ingest_event(1, 1, "LIKE")
    with pytest.raises(LookupError):
        svc.ingest_event(1, 99999, "ACTIVE_VIEW")
    assert svc.ingest_event(1, 1, "ACTIVE_VIEW") == "accepted"
    assert svc.ingest_event(1, 1, "ACTIVE_VIEW") == "duplicate"      # накрутка баллов повтором невозможна
    svc.refresh()
    assert vector_of(svc, 1) == {1: 1.0, 2: 1.0}


def test_active_view_with_90_percent_progress_becomes_completed():
    assert normalize_event_type("ACTIVE_VIEW", 91, 100, None) is EventType.COMPLETED
    assert normalize_event_type("active_view", None, None, True) is EventType.COMPLETED
    assert normalize_event_type("ACTIVE_VIEW", 50, 100, None) is EventType.ACTIVE_VIEW


# ----------------------------------------------------------------------------- StrategySelector

def test_strategy_selector_thresholds():
    sel = StrategySelector(RecommendationConfig())
    assert isinstance(sel.select(None, 100), ColdStartStrategy)      # гость
    assert isinstance(sel.select(1, 0), ColdStartStrategy)
    assert isinstance(sel.select(1, 4), ColdStartStrategy)
    assert isinstance(sel.select(1, 5), HybridStrategy)
    assert isinstance(sel.select(1, 9), HybridStrategy)
    assert isinstance(sel.select(1, 10), PersonalStrategy)


def test_personal_endpoint_switches_strategy_as_actions_accumulate(svc):
    svc.seed_synthetic(n_users=30)
    uid = 42
    assert svc.personal(uid, force=True)["strategy"] == "cold_start"
    for mid in range(1, 7):
        push(svc, uid, mid, EventType.COMPLETED)
    svc.refresh()
    assert svc.personal(uid, force=True)["strategy"] == "hybrid"
    for mid in range(7, 13):
        push(svc, uid, mid, EventType.ACTIVE_VIEW)
    svc.refresh()
    res = svc.personal(uid, force=True)
    assert res["strategy"] == "personal" and res["positive_actions"] == 12


# ----------------------------------------------------------------------------- синтетические пользователи

def test_synthetic_users_have_reserved_ids_and_clear_clusters(svc):
    out = svc.seed_synthetic(n_users=30)
    assert out["user_id_range"] == [900001, 900030]
    assert len(out["clusters"]) == 3
    m = svc.export_matrix()
    assert len(m["rows"]) == 30 and all(r[0] >= 900001 for r in m["rows"])
    # у пользователя кластера «фантастика/боевики» (idx % 3 == 0) эти два жанра доминируют
    row = next(r for r in m["rows"] if r[0] == 900001)
    scifi, rest = row[1] + row[2], sum(row[3:])
    assert scifi > rest


def test_assign_clusters_fallback_for_unknown_genre_names():
    clusters = assign_clusters({10: "Альфа", 11: "Бета", 12: "Гамма", 13: "Дельта"}, {})
    assert all(clusters.values())


def test_clear_synthetic_removes_everything(svc):
    svc.seed_synthetic(n_users=10)
    push(svc, 5, 1, EventType.ACTIVE_VIEW)  # реальный пользователь
    svc.clear_synthetic()
    rows = svc.export_matrix()["rows"]
    assert [r[0] for r in rows] == [5]


# ----------------------------------------------------------------------------- collaborative filtering

def test_similar_users_bring_neighbor_favourites_but_not_watched(svc):
    svc.seed_synthetic(n_users=45)
    uid = 77
    completed = {1, 3, 5, 7}                                   # досмотрены (>= 90 %) -> в выдаче быть не должны
    for mid in completed:
        push(svc, uid, mid, EventType.COMPLETED)
    for mid in (2, 4, 6, 8, 9, 10, 11):                        # просто смотрел -> рекомендовать можно
        push(svc, uid, mid, EventType.ACTIVE_VIEW)
    svc.refresh()
    res = svc.personal(uid, force=True)
    shown = [it["id"] for sh in res["shelves"] for it in sh["items"]]
    assert res["strategy"] == "personal" and shown
    assert not set(shown) & completed
    for_you = next(sh for sh in res["shelves"] if sh["key"] == "for_you")["items"]
    top = for_you[:5]
    assert sum(1 for it in top if set(it["category_ids"]) & {1, 2}) >= 4   # верх выдачи следует профилю фантастики/боевиков
    prof = svc.user_profile(uid)
    assert prof["nearest_neighbors"] and all(n["user_id"] >= 900001 for n in prof["nearest_neighbors"])
    assert prof["nearest_neighbors"][0]["cosine"] > 0.8


def test_no_duplicates_and_shelf_size_limit(svc):
    svc.seed_synthetic(n_users=30)
    for mid in range(1, 13):
        push(svc, 8, mid, EventType.ACTIVE_VIEW)
    svc.refresh()
    for sh in svc.personal(8, force=True)["shelves"]:
        ids = [it["id"] for it in sh["items"]]
        assert len(ids) == len(set(ids)) and len(ids) <= svc.cfg.shelf_size


def test_age_rating_is_respected(svc):
    svc.get_snapshot(force=True)
    with svc._session() as s:
        s.execute(text("UPDATE rec_content_meta SET age_rating = 18 WHERE content_id IN (13, 14, 15, 16)"))
        s.commit()
    svc.get_snapshot(force=True)
    res = svc.trending(age_limit=12, limit=50)
    ids = {it["id"] for sh in res["shelves"] for it in sh["items"]}
    assert not ids & {13, 14, 15, 16}
    res_all = svc.trending(age_limit=None, limit=50)
    assert {13, 14, 15, 16} <= {it["id"] for sh in res_all["shelves"] for it in sh["items"]}


# ----------------------------------------------------------------------------- ранжирование

def test_linear_ranker_matches_formula(svc):
    from backend.recommendations.pipeline import LinearRanker, PipelineEnv, UserContext
    snap = svc.get_snapshot(force=True)
    item = snap.items[1]
    item.pop_norm = 0.5
    ctx = UserContext(1, SparseVector({1: 2.0, 3: 1.0}), 10, set(), None, [], dict(snap.items), collab={1: 0.4})
    env = PipelineEnv(None, snap, svc.cfg, snap.built_at)
    score, f = LinearRanker().score(item, ctx, env)
    c = svc.cfg
    expected_genre = cosine(ctx.vector, item.vec)
    expected_rec = math.exp(-item.age_days(snap.built_at) / 60.0)
    assert f["genre"] == pytest.approx(expected_genre) and f["recency"] == pytest.approx(expected_rec)
    assert score == pytest.approx(0.45 * expected_genre + 0.25 * 0.5 + 0.15 * expected_rec + 0.15 * 0.4)
    assert (c.w_genre, c.w_pop, c.w_recency, c.w_collab, c.recency_tau_days) == (0.45, 0.25, 0.15, 0.15, 60.0)


def test_vector_helpers():
    a, b = SparseVector({1: 1.0, 2: 1.0}), SparseVector({2: 1.0, 3: 1.0})
    assert cosine(a, b) == pytest.approx(0.5)
    assert cosine(a, SparseVector()) == 0.0
    assert minmax_normalize({1: 2.0, 2: 4.0, 3: 6.0}) == {1: 0.0, 2: 0.5, 3: 1.0}
    assert minmax_normalize({1: 3.0, 2: 3.0}) == {1: 0.0, 2: 0.0}


# ----------------------------------------------------------------------------- кэш и отказоустойчивость

def test_personal_cache_and_invalidation_on_new_events(svc):
    first = svc.personal(9)
    assert first["cached"] is False and svc.personal(9)["cached"] is True
    push(svc, 9, 1, EventType.FAVORITE_ADDED)
    svc.refresh()                                    # планировщик сбрасывает кэш затронутых пользователей и прогревает его
    assert svc.cache.get(("personal", 9, None)) is not None
    assert svc.cache.get(("personal", 9, None))["positive_actions"] == 1


def test_graceful_degradation_returns_trending_instead_of_error(svc, monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("сбой расчёта")
    monkeypatch.setattr(svc, "_personal_compute", boom)
    res = svc.personal(1, force=True)
    assert res["degraded"] is True and res["strategy"] == "fallback_trending"
    assert res["shelves"] and res["shelves"][0]["items"]


def test_degradation_even_if_snapshot_is_broken(svc, monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("снимок недоступен")
    monkeypatch.setattr(svc, "get_snapshot", boom)
    res = svc.personal(1, force=True)
    assert res["degraded"] is True and res["shelves"][0]["items"]      # прямое чтение movies


# ----------------------------------------------------------------------------- similar / next

def test_similar_excludes_seed_and_prefers_same_genres(svc):
    res = svc.similar(1, limit=10)
    items = res["shelves"][0]["items"]
    assert items and 1 not in [i["id"] for i in items]
    assert set(items[0]["category_ids"]) & {1, 2}
    with pytest.raises(LookupError):
        svc.similar(99999)


def test_next_for_movie_requires_90_percent_progress(svc):
    assert svc.next_content(1, None, progress=0.4)["kind"] is None
    res = svc.next_content(1, None, progress=0.95)
    assert res["kind"] == "recommended" and res["item"]["id"] != 1
    assert svc.next_content(1, None, progress=95)["kind"] == "recommended"   # проценты тоже понимает


def test_next_for_series_goes_through_episodes_then_falls_back(svc):
    svc.get_snapshot(force=True)
    with svc._session() as s:
        for mid, (season, ep) in {1: (1, 1), 2: (1, 2), 3: (2, 1)}.items():
            s.execute(text("UPDATE rec_content_meta SET series_id = 100, season = :s, episode = :e WHERE content_id = :c"),
                      {"s": season, "e": ep, "c": mid})
        s.commit()
    svc.get_snapshot(force=True)
    assert svc.next_content(1)["item"]["id"] == 2          # следующая серия сезона
    assert svc.next_content(2)["item"]["id"] == 3          # первая серия следующего сезона
    last = svc.next_content(3)                             # серий больше нет -> релевантный контент
    assert last["kind"] == "recommended" and last["item"]["id"] not in (1, 2, 3)
    with pytest.raises(LookupError):
        svc.next_content(99999)


# ----------------------------------------------------------------------------- фоновый планировщик

def test_scheduler_ticks_periodically_and_survives_a_failing_tick(svc, monkeypatch):
    import asyncio
    from backend.recommendations.scheduler import RecommendationScheduler

    calls = []

    def flaky_refresh(force=False):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("сбой тика")          # планировщик обязан пережить ошибку
        return {"skipped": False}

    monkeypatch.setattr(svc, "refresh", flaky_refresh)

    async def scenario():
        sched = RecommendationScheduler(svc, interval=0.05, initial_delay=0)
        sched.start()
        await asyncio.sleep(0.4)
        await sched.stop()
        return sched._task

    assert asyncio.run(scenario()) is None
    assert len(calls) >= 3


# ----------------------------------------------------------------------------- конфигурация и изоляция

def test_config_env_override(monkeypatch):
    monkeypatch.setenv("REC_W_GENRE", "0.5")
    monkeypatch.setenv("REC_PERSONAL_TTL", "900")
    monkeypatch.setenv("REC_SYNTHETIC_IN_POPULARITY", "false")
    cfg = load_config()
    assert cfg.w_genre == 0.5 and cfg.personal_ttl == 900 and cfg.synthetic_in_popularity is False


def test_module_does_not_touch_existing_tables(svc, factory):
    with factory() as s:
        before = s.execute(text("SELECT COUNT(*) FROM movies")).scalar()
    svc.seed_synthetic(n_users=10)
    svc.refresh(force=True)
    with factory() as s:
        assert s.execute(text("SELECT COUNT(*) FROM movies")).scalar() == before
        names = {r["name"] for r in s.execute(text("SELECT name FROM sqlite_master WHERE type='table'")).mappings().all()}
    assert {"user_genre_interests", "rec_events", "rec_user_item_scores", "rec_user_state",
            "rec_content_meta", "rec_item_stats"} <= names


# ----------------------------------------------------------------------------- проверки с настоящим FastAPI / моделями проекта

def test_repository_works_with_real_project_models(tmp_path):
    pytest.importorskip("fastapi")
    from backend.models import Base, Category, Movie
    engine = create_engine(f"sqlite:///{tmp_path / 'models.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    f = sessionmaker(bind=engine, autoflush=False)
    with f() as s:
        s.add_all([Category(id=1, name="Фантастика", slug="fantasy"), Category(id=2, name="Драмы", slug="drama")])
        s.add(Movie(pnr="AAAAAA", title="A", description="d", duration="1 ч", quality="FHD", poster_url="/p",
                    banner="/b", mobile_poster="/m", movie_page_url="/a", category_ids="1", rating=8.0))
        s.add(Movie(pnr="BBBBBB", title="B", description="d", duration="1 ч", quality="FHD", poster_url="/p",
                    banner="/b", mobile_poster="/m", movie_page_url="/b", category_ids="1,2", category_tag="new"))
        s.commit()
    service = RecommendationService(f)
    assert service.ingest_event(1, 1, "FAVORITE_ADDED") == "accepted"
    service.refresh(force=True)
    assert service.export_matrix()["rows"] == [[1, 3.0, 0.0]]
    assert service.trending()["shelves"][0]["items"]


@pytest.fixture()
def client(svc):
    pytest.importorskip("fastapi")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.recommendations.router import router
    from backend.recommendations.service import get_service

    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[get_service] = lambda: svc
    return TestClient(app)


def test_http_endpoints(client, svc):
    h = {"X-User-Id": "5"}
    assert client.post("/api/v1/recommendations/events", json={"event": "FAVORITE_ADDED", "item_id": 1}).status_code == 401
    assert client.post("/api/v1/recommendations/events", json={"event": "FAVORITE_ADDED", "item_id": 1}, headers=h).status_code == 202
    assert client.post("/api/v1/recommendations/events", json={"event": "NOPE", "item_id": 1}, headers=h).status_code == 422
    assert client.post("/api/v1/recommendations/events", json={"event": "ACTIVE_VIEW", "item_id": 999}, headers=h).status_code == 404
    assert client.post("/api/v1/recommendations/events", json={"event": "ACTIVE_VIEW", "item_id": 1},
                       headers={"X-User-Id": "900005"}).status_code == 403          # синтетический диапазон

    r = client.get("/api/v1/recommendations/trending")                              # гостю доступно
    assert r.status_code == 200 and r.json()["shelves"]
    assert client.get("/api/recommendations/personal", headers=h).json()["strategy"] == "cold_start"
    assert client.get("/api/v1/recommendations/personal").status_code == 200       # гость -> холодный старт
    assert client.get("/api/v1/recommendations/similar/1").json()["shelves"][0]["items"]
    assert client.get("/api/v1/recommendations/similar/9999").status_code == 404
    assert client.get("/api/v1/recommendations/next", params={"after": 1, "progress": 0.95}).json()["kind"] == "recommended"
    assert client.get("/api/v1/recommendations/next", params={"after": 1, "progress": 0.2}).json()["kind"] is None
    assert client.get("/api/v1/recommendations/personal", headers={"X-User-Id": "abc"}).status_code == 400


def test_http_admin_endpoints(client):
    assert client.post("/api/v1/recommendations/admin/synthetic/seed", params={"users": 12}).status_code == 200
    assert client.post("/api/v1/recommendations/admin/refresh").status_code == 200
    m = client.get("/api/v1/recommendations/admin/matrix").json()
    assert len(m["rows"]) == 12
    assert client.get("/api/v1/recommendations/admin/profile/900001").json()["genre_scores"]
    assert client.delete("/api/v1/recommendations/admin/synthetic").status_code == 200
