# 🛤 CheckRoute — backend

Predicts whether an unpaved route is rideable: a GPX file or a Komoot tour →
ground condition at every checkpoint for today and the next 6 days (Open-Meteo
weather, OSM surface / tracktype and forest cover, SoilGrids clay, terrain from
SRTM 30 m via OpenTopoData — aspect, slope, hollows and ridges — frost,
cross-check against Open-Meteo's own soil-moisture model).

Client: the iPhone app (repo `checkroute-ios`). The Telegram bot and its Mini App are
retired; the bot's snapshot is kept separately.

## Modules

| file | purpose |
|---|---|
| `api.py` | FastAPI: login, analysis, jobs, saved routes |
| `pipeline.py` | route analysis: `analyze_gpx(path, progress, name)` |
| `moisture.py` | soil moisture model: daily simulation per unpaved point, frost, surface / forest / slope / clay / relief modifiers, statuses, day forecast |
| `weather.py` | Open-Meteo per ~1 km cell: recent days + hourly forecast (fetched by analyses only, memoised), history for the spin-up, rain now |
| `route_ride.py` | ride settings of a saved route (start, speed, stops) and its stored road day squares |
| `osm.py` | Overpass: surface, road type and forest at each checkpoint |
| `terrain.py` | SRTM 30 m via OpenTopoData: aspect, slope, hollows / ridges |
| `geo.py` | GPX parsing, distances, checkpoints, slopes |
| `second_opinion.py` | Open-Meteo's soil-moisture model vs ours, on a common percentile scale |
| `net.py` | HTTP retries, Open-Meteo limit error, on-disk JSON caches |
| `jobs.py` | background jobs (thread + own event loop), push on completion |
| `strava.py` | Strava OAuth (per-user tokens, refreshed) and ride import (list, recorded track → GPX) |
| `komoot.py` | Komoot tour link → GPX |
| `push.py` | push via Expo Push Service, `data/devices.json` |
| `sessions.py` | sessions after Google sign-in, `data/sessions.json` |
| `route_result.py` | result structures, day level from mud share, muddy stretches |
| `soilgrids.py` | clay fraction from SoilGrids (GeoTIFF) |
| `route_library.py` | saved routes ("Мои маршруты"), `data/library.json` + GPX |
| `ride_weather.py` | weather along the ride at arrival time |
| `road_wetness.py` | water on the asphalt at arrival time: hourly bucket (rain, dew, evaporation, snow, roadside melt, traffic by OSM road type) — prototype |
| `analysis_store.py` | stored analyses, `cache/analyses/` |

`data/` holds persistent data (never delete); `cache/` is disposable.

Saved routes are gravel or paved (under 5% unpaved — only the weather along the ride
matters), from the latest analysis. Each kind has its own active list (at most
`MAX_ACTIVE_ROUTES`, default 10, recomputed by the batch refresh of that tab); the
archive is shared and keeps no analysis: archiving deletes it, and it is recomputed when
the route is opened or returned. A route added while the active list of its kind is full
goes to the archive. Only one heavy analysis runs at a time (`HEAVY_ANALYSES`, default 1),
the rest of the jobs wait for it.

Nothing is computed on a schedule or in the background: external APIs are called only by
an analysis — adding a route, refreshing one, or "refresh all" (pull down on the list,
skips routes analysed in the last `BATCH_REUSE_MIN`, default 30 min). The analysis also
fetches the weather of the whole route; the ride weather and the road day squares are
computed from those saved files, whatever their age. The squares are stored in the
library, recomputed when the route is analysed or its ride settings change. A route's
`age` says how old its data is: fresh / aging / stale after 3 / 12 h for paved routes,
6 / 24 h for gravel; past days are dropped from the analysis and the list after midnight at the route
(its UTC offset comes from Open-Meteo and is saved with the analysis; dates are the
route's local dates, not the server's).

## API

Every `/api/*` endpoint except login and health requires `Authorization: Bearer <token>`.

| method | path | what |
|---|---|---|
| POST | `/api/auth/google` `{id_token}` | → `{token, email, name}` |
| POST | `/api/auth/logout` | revoke the token |
| GET | `/api/me` | current user |
| POST/DELETE | `/api/devices` `{token}` | device Expo push token |
| POST | `/api/analyze/komoot` `{url, save=true, name?}` | → job |
| GET | `/api/jobs/{id}` | job status: `status, stage, progress, aid, route_id, error` |
| GET | `/api/analyses/{aid}` | full analysis (days, points, stretches, model layers) |
| GET | `/api/analyses/{aid}/ride?date&start?&speed?&stops?&rid?` | weather at each point at arrival time (start + km / speed): temperature, precipitation weighted by its probability (+ probability: `pop_max` and `pop_typ` over half the distance, cloud cover), wind vs direction of travel, road state on paved points (dry / damp / wet / water / rain / melt / ice / snow); defaults from the saved route, then Komoot's planned speed |
| GET | `/api/library` | saved routes with per-day levels, `age`, `archived`, `kind` (gravel / paved), `ground_share`, `road_days` for active paved routes (per day: share of the ride on wet asphalt or in the rain, and the wind over the ride — mean speed, mean headwind, max gust — at the route's start / speed / stops); `active`, `active_by_kind`, `max_active` |
| POST | `/api/library` `{aid, name?}` | save an analysed GPX |
| PATCH | `/api/library/{id}` `{name?, archived?, ride_start?, ride_speed?, ride_stops?}` | rename / archive (409 when the active list is full) / ride settings (recomputes the road squares) |
| DELETE | `/api/library/{id}` | delete |
| POST | `/api/library/refresh` `{route_id?, force?, kind?}` | recompute stale active routes of a kind (or one route) → job |
| GET | `/api/strava` | Strava connection of the user: `configured`, `connected`, `athlete` |
| POST | `/api/strava/connect` | authorize URL (one-time state) for the app's auth session |
| GET | `/api/strava/callback` | OAuth redirect from Strava → tokens saved (`data/strava.json`) → `checkroute://strava?ok=1` or `?error=` |
| DELETE | `/api/strava` | disconnect (deauthorize, forget tokens) |
| GET | `/api/strava/activities?page=` | a page of the user's rides in Strava (name, date, km, climb, moving speed), `more` |
| POST | `/api/analyze/strava` `{activity_id, save?}` | import a ride's recorded track → analysis job (like Komoot; its moving speed becomes the default) |

Job lifecycle: `queued → running → done | error`. While the app is open it
polls `/api/jobs/{id}`; on completion the server sends a push (`data.job_id`,
`data.aid`).

User-facing texts (error `detail`s, job stages, push texts) are in Russian.

## Running

```bash
python3 -m venv venv && venv/bin/pip install -r requirements.txt
cp .env.example .env      # GOOGLE_CLIENT_IDS, ALLOWED_EMAILS
./run_api.sh              # uvicorn api:app on 127.0.0.1:8787
```

Locally without login: `API_DEV_NO_AUTH=1 venv/bin/uvicorn api:app --port 8799`.
