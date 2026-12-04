"""
Единственная точка подключения к приложению:

    from backend.recommendations import setup_recommendations
    setup_recommendations(app)

Что делает:
  * регистрирует роутер на /api/recommendations/... и /api/v1/recommendations/...;
  * ОБОРАЧИВАЕТ существующий lifespan (не заменяя его): после штатного init_db() создаёт новые
    таблицы (CREATE TABLE IF NOT EXISTS) и запускает фоновый планировщик, при остановке — гасит его.
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from typing import Callable, Optional, Sequence

from .scheduler import RecommendationScheduler
from .service import RecommendationService, configure_service, get_service

log = logging.getLogger("bochflix.recommendations")


def setup_recommendations(
    app,
    prefixes: Sequence[str] = ("/api", "/api/v1"),
    start_scheduler: Optional[bool] = None,
    session_factory: Optional[Callable] = None,
) -> RecommendationService:
    from .router import router  # fastapi импортируется лениво — ядро модуля от него не зависит

    if session_factory is not None:
        configure_service(RecommendationService(session_factory))
    service = get_service()

    for prefix in prefixes:
        app.include_router(router, prefix=prefix)

    if start_scheduler is None:
        start_scheduler = os.getenv("REC_SCHEDULER_ENABLED", "1").strip().lower() in {"1", "true", "yes", "on"}

    original = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan_with_recommendations(application):
        async with original(application) as state:
            scheduler = None
            try:
                service.ensure_schema()
                if start_scheduler:
                    scheduler = RecommendationScheduler(service)
                    scheduler.start()
            except Exception:  # рекомендации не должны мешать запуску основного приложения
                log.exception("Не удалось запустить модуль рекомендаций — приложение продолжит работу без него")
            try:
                yield state
            finally:
                if scheduler is not None:
                    await scheduler.stop()

    app.router.lifespan_context = lifespan_with_recommendations
    return service
