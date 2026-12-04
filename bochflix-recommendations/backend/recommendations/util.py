"""Мелкие утилиты модуля рекомендаций: время (UTC, ISO-строки) и чанки для SQL IN (...)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict, Iterable, Iterator, List, Sequence, Tuple, TypeVar

T = TypeVar("T")


def utcnow() -> datetime:
    """Текущее время UTC без tzinfo и микросекунд (в БД хранится как ISO-строка)."""
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def to_iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def from_iso(value) -> datetime:
    if isinstance(value, datetime):
        return value
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00").replace(" ", "T"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    except (TypeError, ValueError):
        return utcnow()


def chunks(seq: Sequence[T], size: int = 500) -> Iterator[Sequence[T]]:
    """Лимит SQLite на число параметров (999) — режем IN-списки на куски."""
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


def in_clause(prefix: str, values: Iterable) -> Tuple[str, Dict[str, object]]:
    """Строит ':p0,:p1,...' и словарь параметров для `WHERE x IN (...)` без expanding-bindparam."""
    values = list(values)
    names = [f"{prefix}{i}" for i in range(len(values))]
    return ",".join(f":{n}" for n in names), dict(zip(names, values))
