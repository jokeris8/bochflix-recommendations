"""Фоновый планировщик: раз в refresh_interval секунд (по умолчанию 10 мин) пересчитывает профили и кэш."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Optional

from .service import RecommendationService

log = logging.getLogger("bochflix.recommendations.scheduler")


class RecommendationScheduler:
    def __init__(self, service: RecommendationService, interval: Optional[int] = None, initial_delay: Optional[int] = None):
        self.service = service
        self.interval = interval if interval is not None else service.cfg.refresh_interval
        self.initial_delay = initial_delay if initial_delay is not None else service.cfg.initial_delay
        self._task: Optional[asyncio.Task] = None

    async def _run(self) -> None:
        await asyncio.sleep(self.initial_delay)  # не тормозим старт приложения
        while True:
            try:
                # тяжёлая синхронная работа с SQLite — в потоке, event loop не блокируется
                summary = await asyncio.to_thread(self.service.refresh)
                log.info("Пересчёт рекомендаций: %s", summary)
            except asyncio.CancelledError:
                raise
            except Exception:  # сбой тика не должен убивать планировщик и тем более приложение
                log.exception("Ошибка фонового пересчёта рекомендаций")
            await asyncio.sleep(self.interval)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="bochflix-recommendations-scheduler")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
