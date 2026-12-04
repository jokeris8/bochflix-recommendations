"""
Конфигурация рекомендательной системы.
Любой параметр можно переопределить переменной окружения REC_<ИМЯ_ПАРАМЕТРА_В_ВЕРХНЕМ_РЕГИСТРЕ>,
например: REC_W_GENRE=0.5, REC_PERSONAL_TTL=900, REC_REFRESH_INTERVAL=720.
"""

from __future__ import annotations

import dataclasses
import os
from dataclasses import dataclass, field
from typing import Dict

from .events import EVENT_WEIGHTS


@dataclass(frozen=True)
class RecommendationConfig:
    # --- Веса линейной модели ранжирования: Score = w1*Sim_genre + w2*ItemPop + w3*Recency + w4*Collab
    w_genre: float = 0.45
    w_pop: float = 0.25
    w_recency: float = 0.15
    w_collab: float = 0.15
    recency_tau_days: float = 60.0           # Recency = exp(-age_days / tau)

    # --- StrategySelector (по числу положительных действий)
    cold_start_max_actions: int = 5          # < 5  -> ColdStartStrategy
    personal_min_actions: int = 10           # >= 10 -> PersonalStrategy; 5..9 -> гибрид 50/50

    # --- Полки
    shelf_size: int = 20                     # 15–20 карточек
    because_shelves: int = 2                 # сколько полок «Потому что вы смотрели…»
    min_because_items: int = 3

    # --- Кэш и расписание (секунды)
    personal_ttl: int = 600                  # персональный кэш: 10 мин
    global_ttl: int = 3600                   # глобальный кэш: 1 час
    snapshot_ttl: int = 900                  # «моментальный снимок» каталога и профилей в памяти
    refresh_interval: int = 600              # фоновый пересчёт: каждые 10 мин
    initial_delay: int = 5                   # задержка первого пересчёта после старта
    cache_max_entries: int = 5000
    prewarm_max_users: int = 50              # сколько персональных кэшей прогревать за один тик

    # --- Популярность и новинки
    popularity_window_days: int = 30
    popular_tag_bonus: float = 1.0           # небольшой «приор» для category_tag popular/new_popular
    new_window_days: int = 45
    new_boost: float = 0.35                  # временный буст новинки (cold start / новинки)
    rating_scale: float = 10.0               # шкала movies.rating (0..10)

    # --- User-based collaborative filtering
    neighbors_k: int = 20
    neighbor_min_similarity: float = 0.10
    neighbor_min_item_score: float = 2.0     # «высокий позитивный сигнал» соседа по фильму

    # --- Item-to-item: sim = a*genre_cos + b*time_proximity + c*co_occurrence
    i2i_seed_count: int = 3
    i2i_w_genre: float = 0.6
    i2i_w_year: float = 0.2
    i2i_w_cooc: float = 0.2
    i2i_year_tau_days: float = 365.0

    candidate_pool: int = 100                # максимум кандидатов от одного генератора

    # --- События
    event_dedup_window_hours: int = 24       # одинаковое (user, content, type) в окне не накручивает баллы
    event_retention_days: int = 90           # обработанные события старше удаляются

    # --- Метаданные каталога (в movies нет даты добавления)
    backfill_days_per_id: float = 2.0        # первичная оценка «возраста» по порядку id
    backfill_max_age_days: float = 365.0
    backfill_new_age_days: float = 7.0       # для category_tag new/new_popular

    # --- Синтетические пользователи
    synthetic_id_start: int = 900001         # ID >= этого значения зарезервированы под тестовые профили
    synthetic_users: int = 50
    synthetic_in_popularity: bool = True     # учитывать события синтетиков в трендах

    event_weights: Dict[str, float] = field(default_factory=lambda: dict(EVENT_WEIGHTS))

    def is_synthetic(self, user_id: int) -> bool:
        return user_id >= self.synthetic_id_start


def _parse_bool(raw: str) -> bool:
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def load_config() -> RecommendationConfig:
    """Значения по умолчанию + переопределения из переменных окружения REC_*."""
    overrides = {}
    for f in dataclasses.fields(RecommendationConfig):
        if f.name == "event_weights":
            continue
        raw = os.getenv(f"REC_{f.name.upper()}")
        if raw is None or raw == "":
            continue
        default = f.default
        try:
            if isinstance(default, bool):
                overrides[f.name] = _parse_bool(raw)
            elif isinstance(default, int):
                overrides[f.name] = int(raw)
            else:
                overrides[f.name] = float(raw)
        except ValueError:
            continue  # некорректное значение окружения игнорируем — остаётся дефолт
    return RecommendationConfig(**overrides)
