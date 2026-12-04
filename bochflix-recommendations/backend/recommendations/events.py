"""Типы целевых событий и их веса (баллы, начисляемые жанрам контента)."""

from __future__ import annotations

from enum import Enum
from typing import Optional

COMPLETION_THRESHOLD = 0.9  # прогресс >= 90 % — материал считается просмотренным


class EventType(str, Enum):
    FAVORITE_ADDED = "FAVORITE_ADDED"  # добавление в «Избранное»
    COMPLETED = "COMPLETED"            # завершение просмотра >= 90 %
    SHORT_SAVED = "SHORT_SAVED"        # сохранение короткого видео
    ACTIVE_VIEW = "ACTIVE_VIEW"        # активный просмотр
    EARLY_EXIT = "EARLY_EXIT"          # ранний отказ / выход в самом начале


EVENT_WEIGHTS = {
    EventType.FAVORITE_ADDED.value: 3.0,
    EventType.COMPLETED.value: 2.0,
    EventType.SHORT_SAVED.value: 2.0,
    EventType.ACTIVE_VIEW.value: 1.0,
    EventType.EARLY_EXIT.value: -1.0,
}


def normalize_event_type(
    event: str,
    progress_seconds: Optional[float] = None,
    duration_seconds: Optional[float] = None,
    completed: Optional[bool] = None,
) -> EventType:
    """
    Приводит входное событие к EventType.
    ACTIVE_VIEW с признаком completed=True или прогрессом >= 90 % повышается до COMPLETED
    (так клиенту достаточно слать один тип события при окончании просмотра).
    """
    try:
        etype = EventType(str(event).strip().upper())
    except ValueError as exc:
        allowed = ", ".join(e.value for e in EventType)
        raise ValueError(f"Неизвестный тип события {event!r}. Допустимы: {allowed}") from exc

    if etype is EventType.ACTIVE_VIEW:
        finished = bool(completed)
        if not finished and progress_seconds and duration_seconds and duration_seconds > 0:
            finished = progress_seconds / duration_seconds >= COMPLETION_THRESHOLD
        if finished:
            return EventType.COMPLETED
    return etype
