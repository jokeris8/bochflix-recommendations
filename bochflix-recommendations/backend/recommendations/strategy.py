"""Стратегии выдачи и StrategySelector (холодный старт / гибрид / персональная)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Set

from .config import RecommendationConfig
from .pipeline import (
    GenreProfileGenerator, ItemToItemGenerator, NewReleasesGenerator, PipelineEnv, RankedItem,
    RecommendationPipeline, SimilarUsersGenerator, TrendingGenerator, UserContext,
    apply_business_rules, is_new_release, item_similarities, new_release_score, trend_key,
)

TITLE_FOR_YOU = "Рекомендуем вам"
TITLE_TRENDING = "Тренды / Популярное сейчас"
TITLE_NEW = "Новинки"
TITLE_TOP_RATED = "Высокий рейтинг"


@dataclass
class Shelf:
    key: str
    title: str
    items: List[RankedItem] = field(default_factory=list)


# ----------------------------------------------------------------------------- глобальные подборки

def trending_ranked(ctx: UserContext, env: PipelineEnv) -> List[RankedItem]:
    """Популярное за 30 дней (нормализованная популярность; при равенстве — рейтинг, затем свежесть)."""
    items = sorted(ctx.eligible.values(), key=lambda it: trend_key(it, env.cfg, env.now), reverse=True)
    return [RankedItem(it, round(it.pop_norm, 6), "trending", ["trending"]) for it in items]


def new_ranked(ctx: UserContext, env: PipelineEnv) -> List[RankedItem]:
    """Новинки каталога с временным бустом."""
    fresh = [it for it in ctx.eligible.values() if is_new_release(it, env.cfg, env.now)]
    fresh.sort(key=lambda it: (-new_release_score(it, env.cfg, env.now), it.age_days(env.now)))
    return [RankedItem(it, round(new_release_score(it, env.cfg, env.now), 6), "new_release", ["new_releases"]) for it in fresh]


def top_rated_ranked(ctx: UserContext, env: PipelineEnv) -> List[RankedItem]:
    rated = [it for it in ctx.eligible.values() if it.rating is not None]
    rated.sort(key=lambda it: (it.rating, it.pop_norm), reverse=True)
    return [RankedItem(it, round(it.rating_norm(env.cfg.rating_scale), 6), "top_rated", ["top_rated"]) for it in rated]


def global_mixed_ranked(ctx: UserContext, env: PipelineEnv) -> List[RankedItem]:
    """Тренды + новинки в одном списке (для гибридной выдачи): 0.6·pop + 0.4·свежесть с бустом."""
    pool = {}
    for it in ctx.eligible.values():
        fresh = new_release_score(it, env.cfg, env.now) if is_new_release(it, env.cfg, env.now) else 0.0
        pool[it.id] = RankedItem(it, round(0.6 * it.pop_norm + 0.4 * fresh, 6), "trending" if it.pop_norm >= fresh else "new_release", ["trending", "new_releases"])
    return sorted(pool.values(), key=lambda r: (-r.score, -r.item.id))


def _dedupe_across(shelf_items: List[RankedItem], used: Set[int], limit: int) -> List[RankedItem]:
    out = []
    for r in shelf_items:
        if r.item.id in used:
            continue
        out.append(r)
        if len(out) >= limit:
            break
    return out


# ----------------------------------------------------------------------------- стратегии

class ColdStartStrategy:
    """Гость или < 5 положительных действий: тренды (30 дн.), новинки с бустом, высокий рейтинг."""
    name = "cold_start"

    def build(self, ctx: UserContext, env: PipelineEnv) -> List[Shelf]:
        limit, used = env.cfg.shelf_size, set()
        shelves: List[Shelf] = []
        for key, title, ranked in (
            ("trending", TITLE_TRENDING, trending_ranked(ctx, env)),
            ("new_releases", TITLE_NEW, new_ranked(ctx, env)),
            ("top_rated", TITLE_TOP_RATED, top_rated_ranked(ctx, env)),
        ):
            items = _dedupe_across(apply_business_rules(ranked, ctx, limit * 3), used, limit)
            if items:  # пустая полка скрывается
                used |= {r.item.id for r in items}
                shelves.append(Shelf(key, title, items))
        return shelves


def _personal_pipeline() -> RecommendationPipeline:
    return RecommendationPipeline(
        [GenreProfileGenerator(), SimilarUsersGenerator(), ItemToItemGenerator(), TrendingGenerator(), NewReleasesGenerator()]
    )


def _because_shelves(ctx: UserContext, env: PipelineEnv, used: Set[int]) -> List[Shelf]:
    """«Потому что вы смотрели «X»» — item-to-item от недавних положительных взаимодействий."""
    cfg, shelves = env.cfg, []
    for seed_id in ctx.recent_items[: cfg.because_shelves]:
        seed = env.snapshot.items[seed_id]
        sims = item_similarities(seed_id, env, ctx.eligible)
        ranked = [RankedItem(env.snapshot.items[c], round(s, 6), "similar_to_seed", ["item_to_item"]) for c, s in sims.items()]
        ranked.sort(key=lambda r: (-r.score, -r.item.id))
        items = _dedupe_across(apply_business_rules(ranked, ctx, cfg.shelf_size * 3, {seed_id}), used, cfg.shelf_size)
        if len(items) >= cfg.min_because_items:
            used |= {r.item.id for r in items}
            shelves.append(Shelf(f"because_you_watched_{seed_id}", f"Потому что вы смотрели «{seed.title}»", items))
    return shelves


class PersonalStrategy:
    """>= 10 действий: полноценная персонализация (Candidate Generation -> Ranking -> Filtering)."""
    name = "personal"

    def build(self, ctx: UserContext, env: PipelineEnv) -> List[Shelf]:
        main = _personal_pipeline().run(ctx, env, env.cfg.shelf_size)
        used = {r.item.id for r in main}
        shelves = [Shelf("for_you", TITLE_FOR_YOU, main)] if main else []
        return shelves + _because_shelves(ctx, env, used)


class HybridStrategy:
    """5–9 действий: 50 % глобальные тренды/новинки + 50 % персональные рекомендации (вперемешку)."""
    name = "hybrid"

    def build(self, ctx: UserContext, env: PipelineEnv) -> List[Shelf]:
        size = env.cfg.shelf_size
        half = size // 2
        personal = _personal_pipeline().run(ctx, env, size * 2)
        global_ = apply_business_rules(global_mixed_ranked(ctx, env), ctx, size * 2)

        mixed: List[RankedItem] = []
        seen: Set[int] = set()
        p, g = list(personal[:half]), list(global_[:half])
        p_rest, g_rest = list(personal[half:]), list(global_[half:])
        while (p or g) and len(mixed) < size:  # чередуем: персональная, глобальная, ...
            for queue in (p, g):
                if queue:
                    r = queue.pop(0)
                    if r.item.id not in seen:
                        seen.add(r.item.id)
                        mixed.append(r)
        for r in p_rest + g_rest:  # добор, если одной из частей не хватило
            if len(mixed) >= size:
                break
            if r.item.id not in seen:
                seen.add(r.item.id)
                mixed.append(r)

        mixed = mixed[:size]
        used = {r.item.id for r in mixed}
        shelves = [Shelf("for_you", TITLE_FOR_YOU, mixed)] if mixed else []
        return shelves + _because_shelves(ctx, env, used)[:1]


class StrategySelector:
    def __init__(self, cfg: RecommendationConfig):
        self.cfg = cfg

    def select(self, user_id: Optional[int], positive_actions: int):
        if user_id is None or positive_actions < self.cfg.cold_start_max_actions:
            return ColdStartStrategy()
        if positive_actions < self.cfg.personal_min_actions:
            return HybridStrategy()
        return PersonalStrategy()
