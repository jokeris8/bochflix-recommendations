"""
HTTP API рекомендаций. Подключается как /api/recommendations/... и /api/v1/recommendations/...
(так же, как существующий movies_router).
Идентификация пользователя: в проекте пока нет модуля авторизации, поэтому по умолчанию user_id берётся
из заголовка `X-User-Id`. Когда появится Bearer-токен — достаточно вызвать `set_user_resolver(fn)`.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from .service import RecommendationService, get_service

log = logging.getLogger("bochflix.recommendations.api")

router = APIRouter(prefix="/recommendations", tags=["recommendations"])

_user_resolver: Optional[Callable[[Request], Optional[int]]] = None


def set_user_resolver(resolver: Optional[Callable[[Request], Optional[int]]]) -> None:
    """Подключение реальной авторизации: resolver(request) -> user_id или None для гостя."""
    global _user_resolver
    _user_resolver = resolver


# ----------------------------------------------------------------------------- схемы

class EventIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    event: str = Field(validation_alias=AliasChoices("event", "event_type"),
                       description="FAVORITE_ADDED | COMPLETED | SHORT_SAVED | ACTIVE_VIEW | EARLY_EXIT")
    item_id: int = Field(validation_alias=AliasChoices("item_id", "content_id"), description="ID фильма (movies.id)")
    progress_seconds: Optional[float] = Field(default=None, ge=0)
    duration_seconds: Optional[float] = Field(default=None, ge=0)
    completed: Optional[bool] = None


class EventAck(BaseModel):
    status: str  # accepted | duplicate | dropped


class ItemOut(BaseModel):
    id: int
    pnr: str
    title: str
    poster_url: Optional[str] = None
    mobile_poster: Optional[str] = None
    banner: Optional[str] = None
    movie_page_url: Optional[str] = None
    duration: Optional[str] = None
    quality: Optional[str] = None
    rating: Optional[float] = None
    category_ids: List[int] = []
    score: Optional[float] = None
    reason: Optional[str] = None


class ShelfOut(BaseModel):
    key: str
    title: str
    items: List[ItemOut]


class RecommendationsOut(BaseModel):
    user_id: Optional[int] = None
    strategy: str
    positive_actions: int = 0
    degraded: bool = False
    cached: bool = False
    generated_at: str
    shelves: List[ShelfOut]


class NextOut(BaseModel):
    kind: Optional[str] = None   # next_episode | recommended | null
    reason: str
    item: Optional[ItemOut] = None


# ----------------------------------------------------------------------------- зависимости

def current_user_id(request: Request, x_user_id: Optional[str] = Header(default=None)) -> Optional[int]:
    if _user_resolver is not None:
        return _user_resolver(request)
    if x_user_id is None or x_user_id.strip() == "":
        return None  # гость
    try:
        uid = int(x_user_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="X-User-Id должен быть целым числом")
    if uid <= 0:
        raise HTTPException(status_code=400, detail="X-User-Id должен быть положительным")
    return uid


def require_admin(request: Request, x_admin_token: Optional[str] = Header(default=None)) -> None:
    """Служебные ручки. Есть REC_ADMIN_TOKEN — нужен заголовок X-Admin-Token; нет — только с localhost."""
    token = os.getenv("REC_ADMIN_TOKEN")
    if token:
        if x_admin_token != token:
            raise HTTPException(status_code=403, detail="Неверный X-Admin-Token")
        return
    host = request.client.host if request.client else ""
    if host not in ("127.0.0.1", "::1", "localhost", "testclient"):
        raise HTTPException(status_code=403, detail="Служебные эндпоинты доступны только с localhost (или задайте REC_ADMIN_TOKEN)")


def AgeLimit():  # noqa: N802 — новый Query() на каждый параметр, без разделяемого состояния
    return Query(default=None, ge=0, le=21, description="Возрастное ограничение пользователя (например, 12, 16, 18)")


# ----------------------------------------------------------------------------- публичные эндпоинты

@router.post("/events", response_model=EventAck, status_code=202, summary="Приём события взаимодействия")
def post_event(payload: EventIn, user_id: Optional[int] = Depends(current_user_id),
               svc: RecommendationService = Depends(get_service)):
    """Только для авторизованных. Баллы жанрам начисляет фоновый планировщик (не в момент запроса)."""
    if user_id is None:
        raise HTTPException(status_code=401, detail="События принимаются только от авторизованных пользователей")
    if svc.cfg.is_synthetic(user_id):
        raise HTTPException(status_code=403, detail="ID зарезервирован под синтетических пользователей")
    try:
        status = svc.ingest_event(user_id, payload.item_id, payload.event, payload.progress_seconds,
                                  payload.duration_seconds, payload.completed)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception:  # потеря единичного события допустима и не показывается пользователю
        log.exception("Событие потеряно")
        status = "dropped"
    return EventAck(status=status)


@router.get("/personal", response_model=RecommendationsOut, summary="Персональные полки")
def get_personal(user_id: Optional[int] = Depends(current_user_id), age_limit: Optional[int] = AgeLimit(),
                 svc: RecommendationService = Depends(get_service)):
    """«Рекомендуем вам», «Потому что вы смотрели…». Гость/новичок получает холодный старт (тренды, новинки, рейтинг)."""
    return svc.personal(user_id, age_limit)


@router.get("/trending", response_model=RecommendationsOut, summary="Тренды / Популярное сейчас")
def get_trending(limit: Optional[int] = Query(default=None, ge=1, le=50), age_limit: Optional[int] = AgeLimit(),
                 svc: RecommendationService = Depends(get_service)):
    """Доступно и гостям. Глобальный кэш — 1 час."""
    return svc.trending(age_limit, limit)


@router.get("/similar/{content_id}", response_model=RecommendationsOut, summary="Похожие фильмы и сериалы")
def get_similar(content_id: int, limit: Optional[int] = Query(default=None, ge=1, le=50), age_limit: Optional[int] = AgeLimit(),
                svc: RecommendationService = Depends(get_service)):
    try:
        return svc.similar(content_id, age_limit, limit)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/next", response_model=NextOut, summary="Следующий контент после просмотра")
def get_next(after: int = Query(..., description="ID только что просмотренного фильма/серии"),
             progress: Optional[float] = Query(default=None, ge=0, le=100, description="Прогресс: доля 0..1 или проценты"),
             user_id: Optional[int] = Depends(current_user_id), age_limit: Optional[int] = AgeLimit(),
             svc: RecommendationService = Depends(get_service)):
    try:
        return svc.next_content(after, user_id, progress, age_limit)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


# ----------------------------------------------------------------------------- служебные (демонстрация / защита)

@router.post("/admin/refresh", dependencies=[Depends(require_admin)], summary="Принудительный пересчёт матрицы и кэша")
def admin_refresh(svc: RecommendationService = Depends(get_service)) -> Dict[str, Any]:
    return svc.refresh(force=True)


@router.post("/admin/synthetic/seed", dependencies=[Depends(require_admin)], summary="Сгенерировать синтетических пользователей")
def admin_seed(users: int = Query(default=50, ge=3, le=500), seed: int = Query(default=42),
               svc: RecommendationService = Depends(get_service)) -> Dict[str, Any]:
    try:
        return svc.seed_synthetic(n_users=users, seed=seed)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.delete("/admin/synthetic", dependencies=[Depends(require_admin)], summary="Удалить синтетических пользователей")
def admin_clear(svc: RecommendationService = Depends(get_service)) -> Dict[str, Any]:
    return svc.clear_synthetic()


@router.get("/admin/matrix", dependencies=[Depends(require_admin)], summary="Матрица заинтересованности [user_id, жанры...]")
def admin_matrix(svc: RecommendationService = Depends(get_service)) -> Dict[str, Any]:
    return svc.export_matrix()


@router.get("/admin/profile/{user_id}", dependencies=[Depends(require_admin)], summary="Профиль пользователя и ближайшие соседи")
def admin_profile(user_id: int, svc: RecommendationService = Depends(get_service)) -> Dict[str, Any]:
    return svc.user_profile(user_id)
