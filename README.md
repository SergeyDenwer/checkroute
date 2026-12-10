# 🛤 CheckRoute — бэкенд

Считает, можно ли ехать по грунтовому маршруту: GPX или тур Komoot → состояние
грунта по точкам на сегодня и 6 дней вперёд (погода Open-Meteo, покрытие и лес
из OSM, глина SoilGrids, мерзлота, сверка с моделью почвы Open-Meteo).

Клиенты: приложение для iPhone (репозиторий `checkroute-ios`) и Telegram Mini App
(`webapp/`, раздаётся этим же сервером). Telegram-бот снят, его копия хранится отдельно.

## Модули

| файл | что |
|---|---|
| `api.py` | FastAPI: вход, анализ, задачи, «мои маршруты», раздача Mini App |
| `pipeline.py` | расчёт маршрута: `analyze_gpx(path, progress, name)` |
| `trail_moisture_v4.py` | модель влажности, погода, OSM, мерзлота |
| `jobs.py` | фоновые задачи (поток + свой event loop), пуш по готовности |
| `komoot.py` | тур Komoot по ссылке → GPX |
| `push.py` | пуши через Expo Push Service, `data/devices.json` |
| `sessions.py` | сессии после входа через Google, `data/sessions.json` |
| `route_result.py` | структуры результата, вердикт по доле грязи, грязные участки |
| `soilgrids.py` | доля глины из SoilGrids (GeoTIFF) |
| `route_library.py` | «мои маршруты», `data/library.json` + GPX |
| `analysis_store.py` | сохранённые анализы, `cache/analyses/` |

`data/` — постоянные данные (не удалять), `cache/` — можно чистить.

## API

Все `/api/*`, кроме входа и health, требуют `Authorization: Bearer <token>`
(приложение) или `X-Telegram-Init-Data` (Mini App).

| метод | путь | что |
|---|---|---|
| POST | `/api/auth/google` `{id_token}` | → `{token, email, name}` |
| POST | `/api/auth/logout` | отозвать токен |
| GET | `/api/me` | кто я |
| POST/DELETE | `/api/devices` `{token}` | Expo push-токен устройства |
| POST | `/api/analyze/komoot` `{url, save=true, name?}` | → задача |
| POST | `/api/analyze/gpx` multipart `file, name?, save?` | → задача |
| GET | `/api/jobs`, `/api/jobs/{id}` | активные задачи / статус: `status, stage, progress, aid, route_id, error` |
| GET | `/api/analyses/{aid}` | анализ целиком (дни, точки, участки, слои моделей) |
| GET | `/api/library` | мои маршруты с вердиктами по дням, `fresh` |
| POST | `/api/library` `{aid, name?}` | добавить посчитанный GPX |
| PATCH | `/api/library/{id}` `{name}` | переименовать |
| DELETE | `/api/library/{id}` | удалить |
| POST | `/api/library/refresh` `{route_id?, force?}` | пересчитать устаревшие → задача |

Задача: `queued → running → done | error`. Пока приложение открыто — опрашивает
`/api/jobs/{id}`; по завершении сервер шлёт пуш (`data.job_id`, `data.aid`).

## Запуск

```bash
python3 -m venv venv && venv/bin/pip install -r requirements.txt
cp .env.example .env      # GOOGLE_CLIENT_IDS, ALLOWED_EMAILS
./run_api.sh              # uvicorn api:app на 127.0.0.1:8787
```

Локально без входа: `API_DEV_NO_AUTH=1 venv/bin/uvicorn api:app --port 8799`.
