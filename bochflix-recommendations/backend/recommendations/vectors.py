"""Разреженные векторы жанров, косинусное сходство и min-max нормализация (без numpy)."""

from __future__ import annotations

import math
from typing import Dict, Hashable, Mapping, Optional, TypeVar

K = TypeVar("K", bound=Hashable)


class SparseVector:
    """Вектор {genre_id: score} с предпосчитанной L2-нормой."""

    __slots__ = ("data", "norm")

    def __init__(self, data: Optional[Mapping[int, float]] = None):
        self.data: Dict[int, float] = {int(k): float(v) for k, v in (data or {}).items() if v}
        self.norm: float = math.sqrt(sum(v * v for v in self.data.values()))

    def __bool__(self) -> bool:
        return self.norm > 0.0

    def __len__(self) -> int:
        return len(self.data)


def cosine(a: SparseVector, b: SparseVector) -> float:
    """cos(a, b) = (a·b) / (|a|·|b|); 0.0, если один из векторов нулевой."""
    if not a.norm or not b.norm:
        return 0.0
    small, large = (a, b) if len(a.data) <= len(b.data) else (b, a)
    get = large.data.get
    dot = sum(v * get(k, 0.0) for k, v in small.data.items())
    return max(0.0, min(1.0, dot / (a.norm * b.norm)))


def minmax_normalize(values: Mapping[K, float]) -> Dict[K, float]:
    """Min-max нормализация в [0, 1]. Если все значения равны — 0.0."""
    if not values:
        return {}
    lo, hi = min(values.values()), max(values.values())
    span = hi - lo
    if span < 1e-12:
        return {k: 0.0 for k in values}
    return {k: (v - lo) / span for k, v in values.items()}
