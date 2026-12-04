# Модуль рекомендаций Bochflix

Изолированный пакет `backend/recommendations/`. Существующий код проекта не изменён.

## Подключение (одна строка в `backend/main.py`, после `include_router`)

```python
from backend.recommendations import setup_recommendations
setup_recommendations(app)
```

Регистрирует роуты на `/api/recommendations/*` и `/api/v1/recommendations/*`, **оборачивает** (не заменяет)
существующий `lifespan`: после штатного `init_db()` создаёт новые таблицы и запускает фоновый планировщик.
Отключить планировщик: `REC_SCHEDULER_ENABLED=0`.

## Эндпоинты

| Метод | Путь | Назначение |
|---|---|---|
| POST | `/recommendations/events` | событие `{event, item_id, progress_seconds, duration_seconds, completed}` (нужен `X-User-Id`) |
| GET | `/recommendations/personal` | персональные полки; гость/новичок — холодный старт |
| GET | `/recommendations/trending` | «Тренды / Популярное сейчас» (и гостям) |
| GET | `/recommendations/similar/{content_id}` | «Похожие фильмы и сериалы» |
| GET | `/recommendations/next?after=ID&progress=0.95` | следующая серия или релевантный фильм |
| POST | `/recommendations/admin/refresh` | принудительный пересчёт матрицы и кэша |
| POST/DELETE | `/recommendations/admin/synthetic[/seed]` | создать / удалить синтетических пользователей |
| GET | `/recommendations/admin/matrix`, `/admin/profile/{user_id}` | матрица `[user_id, жанры…]`, профиль и соседи |

Общий параметр `age_limit` (возрастное ограничение пользователя). Служебные `/admin/*` — только с localhost
либо с заголовком `X-Admin-Token` при заданном `REC_ADMIN_TOKEN`.

## CLI (из корня проекта)

```
python -m backend.recommendations demo      # сквозная демонстрация: холодный старт → гибрид → персональная
python -m backend.recommendations seed      # 50 синтетических пользователей (ID 900001..900050) + пересчёт
python -m backend.recommendations refresh
python -m backend.recommendations matrix --csv matrix.csv
python -m backend.recommendations clear
```

## Новые таблицы (создаются `CREATE TABLE IF NOT EXISTS`, вне `Base.metadata` проекта)

`rec_events`, `user_genre_interests (user_id, genre_id, score FLOAT 0.0)`, `rec_user_item_scores`,
`rec_user_state`, `rec_content_meta`, `rec_item_stats`. Полное удаление модуля: `DROP` этих таблиц.

## Допущения (в текущей БД этих данных нет)

* **Пользователи и авторизация** отсутствуют → `user_id` берётся из заголовка `X-User-Id`;
  подключить реальный токен: `router.set_user_resolver(fn)`.
* **Жанры** = `categories`, привязка через `movies.category_ids`.
* **Дата добавления** отсутствует → `rec_content_meta.added_at`: при первом запуске оценивается по порядку `id`
  (теги `new` → ≤ 7 дней), новые фильмы получают `now`. Используется вместо «года выпуска».
* **Возрастной рейтинг и сериалы** → `rec_content_meta.age_rating`, `series_id/season/episode` (NULL = нет ограничения / не сериал).
* Параметры (веса, TTL, пороги) — `config.py`, переопределяются `REC_*` переменными окружения.
