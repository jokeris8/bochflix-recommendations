"""
Снимок «готовых таблиц» в памяти: каталог (+метаданные, популярность) и векторы пользователей.
Строится планировщиком каждые 10–15 мин (или лениво по TTL), поэтому при HTTP-запросе не нужны
тяжёлые агрегации по сырым событиям.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Dict, Optional, Tuple, TYPE_CHECKING

from . import repository as repo
from .config import RecommendationConfig
from .util import from_iso
from .vectors import SparseVector, minmax_normalize

if TYPE_CHECKING:  # pragma: no cover
    from sqlalchemy.orm import Session

POPULAR_TAGS = ("popular", "new_popular")
NEW_TAGS = ("new", "new_popular")


@dataclass
class Item:
    id: int
    pnr: str
    title: str
    poster_url: Optional[str]
    mobile_poster: Optional[str]
    banner: Optional[str]
    movie_page_url: Optional[str]
    duration: Optional[str]
    quality: Optional[str]
    rating: Optional[float]
    category_tag: str
    genres: Tuple[int, ...]
    vec: SparseVector
    added_at: datetime
    age_rating: Optional[int] = None
    series_id: Optional[int] = None
    season: Optional[int] = None
    episode: Optional[int] = None
    pop_raw: float = 0.0
    pop_norm: float = 0.0

    def age_days(self, now: datetime) -> float:
        return max(0.0, (now - self.added_at).total_seconds() / 86400.0)

    @property
    def is_new_tag(self) -> bool:
        return self.category_tag in NEW_TAGS

    def rating_norm(self, scale: float) -> float:
        if self.rating is None or scale <= 0:
            return 0.0
        return max(0.0, min(1.0, float(self.rating) / scale))


@dataclass
class Snapshot:
    built_at: datetime
    items: Dict[int, Item]
    genres: Dict[int, str]
    user_vectors: Dict[int, SparseVector] = field(default_factory=dict)


def build_snapshot(session: "Session", cfg: RecommendationConfig, now: datetime) -> Snapshot:
    genres = repo.load_genres(session)
    catalog = repo.load_catalog_rows(session)
    repo.sync_content_meta(session, catalog, cfg, now)  # новые фильмы получают added_at
    meta = repo.load_content_meta(session)
    stats = repo.load_item_stats(session)

    items: Dict[int, Item] = {}
    pop_raw: Dict[int, float] = {}
    for r in catalog:
        cid = int(r["id"])
        gids = tuple(g for g in repo.parse_ids(r.get("category_ids")) if g in genres)
        m = meta.get(cid, {})
        tag = r.get("category_tag") or "none"
        raw = stats.get(cid, 0.0) + (cfg.popular_tag_bonus if tag in POPULAR_TAGS else 0.0)
        pop_raw[cid] = raw
        items[cid] = Item(
            id=cid,
            pnr=str(r.get("pnr") or ""),
            title=str(r.get("title") or ""),
            poster_url=r.get("poster_url"),
            mobile_poster=r.get("mobile_poster"),
            banner=r.get("banner"),
            movie_page_url=r.get("movie_page_url"),
            duration=r.get("duration"),
            quality=r.get("quality"),
            rating=float(r["rating"]) if r.get("rating") is not None else None,
            category_tag=tag,
            genres=gids,
            vec=SparseVector({g: 1.0 for g in gids}),
            added_at=from_iso(m["added_at"]) if m.get("added_at") else now,
            age_rating=m.get("age_rating"),
            series_id=m.get("series_id"),
            season=m.get("season"),
            episode=m.get("episode"),
            pop_raw=raw,
        )
    for cid, norm in minmax_normalize(pop_raw).items():
        items[cid].pop_norm = norm

    user_vectors = {uid: SparseVector(v) for uid, v in repo.load_all_user_vectors(session).items()}
    return Snapshot(built_at=now, items=items, genres=genres, user_vectors=user_vectors)
