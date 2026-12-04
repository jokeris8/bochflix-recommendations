"""
DDL новых таблиц модуля рекомендаций.

Таблицы создаются через `CREATE TABLE IF NOT EXISTS` и НЕ входят в `Base.metadata` проекта,
поэтому существующие `run_migrations()` / `init_db()` их не затрагивают (и наоборот).
Внешних ключей на movies/categories нет — модуль изолирован и безопасно удаляется (DROP).

user_genre_interests — нормализованная «матрица заинтересованности»:
    (user_id, genre_id, score FLOAT DEFAULT 0.0)
Широкий вид [user_id, genre_1, genre_2, ...] даёт `repository.export_matrix()` — категории в
проекте создаются динамически (POST /categories), поэтому физические колонки-жанры
потребовали бы ALTER TABLE на каждый новый жанр.
"""

from __future__ import annotations

from typing import List

DDL: List[str] = [
    # Сырые события взаимодействий (источник правды для фонового пересчёта)
    """
    CREATE TABLE IF NOT EXISTS rec_events (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id          INTEGER NOT NULL,
        content_id       INTEGER NOT NULL,
        event_type       VARCHAR(32) NOT NULL,
        progress_seconds REAL,
        duration_seconds REAL,
        created_at       VARCHAR(25) NOT NULL,
        processed        INTEGER NOT NULL DEFAULT 0,
        synthetic        INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_rec_events_pending ON rec_events (processed, id)",
    "CREATE INDEX IF NOT EXISTS ix_rec_events_user_content ON rec_events (user_id, content_id)",
    "CREATE INDEX IF NOT EXISTS ix_rec_events_created ON rec_events (created_at)",
    # Таблица заинтересованности пользователей в жанрах
    """
    CREATE TABLE IF NOT EXISTS user_genre_interests (
        user_id    INTEGER NOT NULL,
        genre_id   INTEGER NOT NULL,
        score      REAL NOT NULL DEFAULT 0.0,
        updated_at VARCHAR(25),
        PRIMARY KEY (user_id, genre_id)
    )
    """,
    # Агрегированные сигналы «пользователь — фильм» (для collaborative и item-to-item)
    """
    CREATE TABLE IF NOT EXISTS rec_user_item_scores (
        user_id       INTEGER NOT NULL,
        content_id    INTEGER NOT NULL,
        score         REAL NOT NULL DEFAULT 0.0,
        completed     INTEGER NOT NULL DEFAULT 0,
        last_event_at VARCHAR(25),
        PRIMARY KEY (user_id, content_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_rec_uis_content ON rec_user_item_scores (content_id)",
    # Счётчик целевых (положительных) действий — вход для StrategySelector
    """
    CREATE TABLE IF NOT EXISTS rec_user_state (
        user_id          INTEGER PRIMARY KEY,
        positive_actions INTEGER NOT NULL DEFAULT 0,
        updated_at       VARCHAR(25)
    )
    """,
    # Метаданные контента, которых нет в movies (дата добавления, возрастной рейтинг, сериал)
    """
    CREATE TABLE IF NOT EXISTS rec_content_meta (
        content_id  INTEGER PRIMARY KEY,
        added_at    VARCHAR(25) NOT NULL,
        age_rating  INTEGER,
        series_id   INTEGER,
        season      INTEGER,
        episode     INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_rec_meta_series ON rec_content_meta (series_id, season, episode)",
    # Популярность за скользящее окно (пересчитывается планировщиком)
    """
    CREATE TABLE IF NOT EXISTS rec_item_stats (
        content_id     INTEGER PRIMARY KEY,
        popularity_30d REAL NOT NULL DEFAULT 0.0,
        updated_at     VARCHAR(25)
    )
    """,
]

TABLES = [
    "rec_events",
    "user_genre_interests",
    "rec_user_item_scores",
    "rec_user_state",
    "rec_content_meta",
    "rec_item_stats",
]
