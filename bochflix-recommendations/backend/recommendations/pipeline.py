"""
Трёхэтапный конвейер: Candidate Generation -> Ranking -> Business Logic & Filtering.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple, TYPE_CHECKING

from . import repository as repo
from .config import RecommendationConfig
from .snapshot import Item, Snapshot
from .vectors import SparseVector, cosine

if TYPE_CHECKING:  # pragma: no cover
    from sqlalchemy.orm import Session


# ============================================================================ контекст

@dataclass
class UserContext:
    user_id: Optional[int]
    vector: SparseVector
    positive_actions: int
    watched: Set[int]
    age_limit: Optional[int]
    recent_items: List[int]
    eligible: Dict[int, Item]                      # не просмотрено + проходит возрастной рейтинг
    collab: Dict[int, float] = field(default_factory=dict)   # заполняет SimilarUsersGenerator
    neighbors: List[Tuple[int, float]] = field(default_factory=list)


@dataclass
class PipelineEnv:
    session: "Session"
    snapshot: Snapshot
    cfg: RecommendationConfig
    now: datetime


@dataclass
class RankedItem:
    item: Item
    score: float
    reason: Optional[str] = None
    sources: List[str] = field(default_factory=list)


def age_allowed(item: Item, age_limit: Optional[int]) -> bool:
    """Нет ограничения у пользователя или нет возрастного рейтинга у фильма -> показываем."""
    return age_limit is None or item.age_rating is None or item.age_rating <= age_limit


def build_context(
    session: "Session", snapshot: Snapshot, cfg: RecommendationConfig, user_id: Optional[int], age_limit: Optional[int]
) -> UserContext:
    if user_id is None:  # гость
        vector, actions, watched, recent = SparseVector(), 0, set(), []
    else:
        vector = SparseVector(repo.load_user_vector(session, user_id))
        actions = repo.load_positive_actions(session, user_id)
        watched = repo.load_watched_ids(session, user_id)
        recent = [c for c in repo.load_recent_items(session, user_id, cfg.i2i_seed_count) if c in snapshot.items]
    eligible = {i: it for i, it in snapshot.items.items() if i not in watched and age_allowed(it, age_limit)}
    return UserContext(user_id, vector, actions, watched, age_limit, recent, eligible)


# ============================================================================ 1. Candidate Generation

def item_similarities(seed_id: int, env: PipelineEnv, pool: Dict[int, Item]) -> Dict[int, float]:
    """
    Сходство «фильм — фильм» для ItemToItem и блока «Похожее»:
        sim = a·cos(жанры) + b·близость_по_времени_добавления + c·совместная_встречаемость
    (в movies нет года выпуска — вместо него используется дата добавления из rec_content_meta).
    """
    cfg, seed = env.cfg, env.snapshot.items.get(seed_id)
    if seed is None:
        return {}
    cooc = repo.load_co_occurrence(env.session, seed_id, cfg.candidate_pool)
    max_cooc = max(cooc.values(), default=0)
    out: Dict[int, float] = {}
    for cid, it in pool.items():
        if cid == seed_id:
            continue
        g = cosine(seed.vec, it.vec)
        co = (cooc.get(cid, 0) / max_cooc) if max_cooc else 0.0
        if g <= 0.0 and co <= 0.0:
            continue  # только по близости дат — слишком шумный сигнал
        dt_days = abs((seed.added_at - it.added_at).total_seconds()) / 86400.0
        year = math.exp(-dt_days / cfg.i2i_year_tau_days)
        out[cid] = cfg.i2i_w_genre * g + cfg.i2i_w_year * year + cfg.i2i_w_cooc * co
    return out


def trend_key(item: Item, cfg: RecommendationConfig, now: datetime):
    return (item.pop_norm, item.rating_norm(cfg.rating_scale), -item.age_days(now))


def new_release_score(item: Item, cfg: RecommendationConfig, now: datetime) -> float:
    """Свежесть с временным бустом для новинок: exp(-age/τ) + new_boost·[тег new]."""
    base = math.exp(-item.age_days(now) / cfg.recency_tau_days)
    return min(1.0, base + (cfg.new_boost if item.is_new_tag else 0.0))


def is_new_release(item: Item, cfg: RecommendationConfig, now: datetime) -> bool:
    return item.is_new_tag or item.age_days(now) <= cfg.new_window_days


class GenreProfileGenerator:
    """Контент, жанры которого имеют максимальное косинусное сходство с вектором баллов пользователя."""
    name = "genre_profile"

    def generate(self, ctx: UserContext, env: PipelineEnv) -> List[int]:
        if not ctx.vector:
            return []
        scored = [(cosine(ctx.vector, it.vec), cid) for cid, it in ctx.eligible.items()]
        scored = [s for s in scored if s[0] > 0]
        scored.sort(key=lambda x: (-x[0], -x[1]))
        return [cid for _, cid in scored[: env.cfg.candidate_pool]]


class SimilarUsersGenerator:
    """
    User-based CF: Top-K соседей по косинусному сходству жанровых векторов (включая синтетических);
    кандидаты — фильмы с высоким положительным сигналом у соседей, которых нет у пользователя.
    Побочно заполняет ctx.collab (нормализованный CollabScore) для этапа ранжирования.
    """
    name = "similar_users"

    def generate(self, ctx: UserContext, env: PipelineEnv) -> List[int]:
        cfg = env.cfg
        if ctx.user_id is None or not ctx.vector:
            return []
        sims = []
        for uid, vec in env.snapshot.user_vectors.items():
            if uid == ctx.user_id:
                continue
            s = cosine(ctx.vector, vec)
            if s >= cfg.neighbor_min_similarity:
                sims.append((uid, s))
        sims.sort(key=lambda x: -x[1])
        ctx.neighbors = sims[: cfg.neighbors_k]
        if not ctx.neighbors:
            return []
        weight = dict(ctx.neighbors)
        raw: Dict[int, float] = defaultdict(float)
        for uid, cid, score in repo.load_neighbor_item_scores(env.session, list(weight), cfg.neighbor_min_item_score):
            if cid in ctx.eligible:
                raw[cid] += weight[uid] * score
        top = max(raw.values(), default=0.0)
        ctx.collab = {cid: v / top for cid, v in raw.items()} if top > 0 else {}
        return [cid for cid, _ in sorted(raw.items(), key=lambda x: -x[1])[: cfg.candidate_pool]]


class ItemToItemGenerator:
    """Контент, похожий на недавние фильмы пользователя (жанры + время добавления + совместная встречаемость)."""
    name = "item_to_item"

    def generate(self, ctx: UserContext, env: PipelineEnv) -> List[int]:
        best: Dict[int, float] = {}
        for seed in ctx.recent_items[: env.cfg.i2i_seed_count]:
            for cid, sim in item_similarities(seed, env, ctx.eligible).items():
                best[cid] = max(best.get(cid, 0.0), sim)
        return [cid for cid, _ in sorted(best.items(), key=lambda x: -x[1])[: env.cfg.candidate_pool]]


class TrendingGenerator:
    name = "trending"

    def generate(self, ctx: UserContext, env: PipelineEnv) -> List[int]:
        items = sorted(ctx.eligible.values(), key=lambda it: trend_key(it, env.cfg, env.now), reverse=True)
        return [it.id for it in items[: env.cfg.candidate_pool // 2]]


class NewReleasesGenerator:
    name = "new_releases"

    def generate(self, ctx: UserContext, env: PipelineEnv) -> List[int]:
        fresh = [it for it in ctx.eligible.values() if is_new_release(it, env.cfg, env.now)]
        fresh.sort(key=lambda it: (-new_release_score(it, env.cfg, env.now), it.age_days(env.now)))
        return [it.id for it in fresh[: env.cfg.candidate_pool // 2]]


# ============================================================================ 2. Ranking

class LinearRanker:
    """Score(u, i) = w1·Sim_genre(u, i) + w2·ItemPop(i) + w3·Recency(i) + w4·CollabScore(u, i)."""

    def score(self, item: Item, ctx: UserContext, env: PipelineEnv) -> Tuple[float, Dict[str, float]]:
        cfg = env.cfg
        feats = {
            "genre": cosine(ctx.vector, item.vec),
            "pop": item.pop_norm,                                                  # min-max
            "recency": math.exp(-item.age_days(env.now) / cfg.recency_tau_days),   # exp(-age/τ), τ = 60 дн.
            "collab": ctx.collab.get(item.id, 0.0),
        }
        total = (
            cfg.w_genre * feats["genre"] + cfg.w_pop * feats["pop"]
            + cfg.w_recency * feats["recency"] + cfg.w_collab * feats["collab"]
        )
        return total, feats

    def rank(self, candidate_ids: Iterable[int], sources: Dict[int, List[str]], ctx: UserContext, env: PipelineEnv) -> List[RankedItem]:
        ranked: List[RankedItem] = []
        for cid in candidate_ids:
            it = env.snapshot.items.get(cid)
            if it is None:
                continue
            total, feats = self.score(it, ctx, env)
            weighted = {
                "genre": env.cfg.w_genre * feats["genre"], "pop": env.cfg.w_pop * feats["pop"],
                "recency": env.cfg.w_recency * feats["recency"], "collab": env.cfg.w_collab * feats["collab"],
            }
            reason = max(weighted, key=weighted.get) if total > 0 else None
            ranked.append(RankedItem(it, round(total, 6), reason, sources.get(cid, [])))
        ranked.sort(key=lambda r: (-r.score, -r.item.id))
        return ranked


# ============================================================================ 3. Business logic & filtering

def apply_business_rules(
    ranked: Sequence[RankedItem], ctx: UserContext, limit: int, exclude: Optional[Set[int]] = None
) -> List[RankedItem]:
    """Исключает просмотренное (>= 90 %), учитывает возрастной рейтинг, убирает дубликаты, режет полку."""
    exclude = exclude or set()
    seen: Set[int] = set()
    out: List[RankedItem] = []
    for r in ranked:
        cid = r.item.id
        if cid in seen or cid in exclude or cid in ctx.watched or not age_allowed(r.item, ctx.age_limit):
            continue
        seen.add(cid)
        out.append(r)
        if len(out) >= limit:
            break
    return out


class RecommendationPipeline:
    def __init__(self, generators: Sequence, ranker: Optional[LinearRanker] = None):
        self.generators = list(generators)
        self.ranker = ranker or LinearRanker()

    def run(self, ctx: UserContext, env: PipelineEnv, limit: int, exclude: Optional[Set[int]] = None) -> List[RankedItem]:
        sources: Dict[int, List[str]] = defaultdict(list)
        order: List[int] = []
        for gen in self.generators:  # генераторы идут по порядку: SimilarUsers заполняет ctx.collab до ранжирования
            for cid in gen.generate(ctx, env):
                if cid not in sources:
                    order.append(cid)
                if gen.name not in sources[cid]:
                    sources[cid].append(gen.name)
        ranked = self.ranker.rank(order, sources, ctx, env)
        return apply_business_rules(ranked, ctx, limit, exclude)
