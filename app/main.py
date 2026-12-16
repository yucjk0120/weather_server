import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sse_starlette.sse import EventSourceResponse

from app import wunderground
from app.database import DB_PATH, get_db, init_db
from app.models import WeatherInput, WeatherRecord
from app.rainfall import (
    MAX_APPARENT_RATE,
    backfill_rainfall_rate,
    calc_rainfall,
    is_rainfall_anomaly,
    recompute_after_deletion,
)

# SSE: 新規データを通知するためのイベント
_sse_clients: list[asyncio.Queue] = []


def _notify_sse(record: dict) -> None:
    for q in _sse_clients:
        q.put_nowait(record)


_log = logging.getLogger("uvicorn.error")

# Weather Underground による欠測補完（.env で設定。API キーと観測所 ID が無ければ動かさない）
WU_API_KEY = os.environ.get("WU_API_KEY", "")
WU_STATION_ID = os.environ.get("WU_STATION_ID", "")
WU_CHECK_INTERVAL = float(os.environ.get("WU_CHECK_INTERVAL_S", "300"))


async def _wu_fill_loop() -> None:
    """直近 24 時間の欠測を、Weather Underground の観測で埋める（5 分ごと）。"""
    filler = wunderground.LiveFiller(WU_API_KEY, WU_STATION_ID)
    _log.info("WU 補完: 有効 (観測所 %s, %d 秒ごと)", WU_STATION_ID, WU_CHECK_INTERVAL)
    # 起動直後は待つ: サーバが止まっていた間に受信ブリッジが溜めたデータの再送を先に受ける
    await asyncio.sleep(WU_CHECK_INTERVAL)
    while True:
        try:
            res = await asyncio.to_thread(filler.run, DB_PATH)
            if res["inserted"]:
                _log.info("WU 補完: %d 件を追加 (API 呼び出し累計 %d 回)",
                          res["inserted"], filler.api_calls)
            # いまも欠測中の分は、最新の観測として画面に流す
            for rec in res["tail"]:
                _notify_sse(rec)
        except wunderground.WUError as e:
            _log.warning("WU 補完: 取得できなかった (%s)", e)
        except Exception:
            _log.exception("WU 補完: 失敗")
        await asyncio.sleep(WU_CHECK_INTERVAL)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await init_db()
    wu_task = None
    if WU_API_KEY and WU_STATION_ID:
        wu_task = asyncio.create_task(_wu_fill_loop())
    yield
    if wu_task:
        wu_task.cancel()


app = FastAPI(title="Weather Station API", lifespan=lifespan)


# --- 外部公開（Cloudflare Tunnel）: 閲覧のみ ---
# トンネル経由のリクエストには Cloudflare エッジが Cf-Connecting-Ip を付与する（クライアント側で除去不可）。
# これがあれば外部アクセスとみなし、参照系以外のメソッドを拒否する。
# Tailscale / LAN からの直接アクセスには付かないので、従来通り POST / DELETE できる。
_TUNNEL_HEADER = "cf-connecting-ip"
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _via_tunnel(request: Request) -> bool:
    return _TUNNEL_HEADER in request.headers


class TunnelReadOnlyMiddleware:
    """純粋 ASGI ミドルウェア（SSE のストリーミングに介在しないよう BaseHTTPMiddleware は使わない）。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["method"] not in _SAFE_METHODS:
            if any(k == _TUNNEL_HEADER.encode() for k, _ in scope["headers"]):
                response = JSONResponse(
                    status_code=403,
                    content={"detail": "read-only: external access cannot modify data"},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


app.add_middleware(TunnelReadOnlyMiddleware)

_static_dir = Path(__file__).parent / "static"
if _static_dir.is_dir():
    app.mount("/static", StaticFiles(directory=str(_static_dir)), name="static")

templates = Jinja2Templates(
    directory=str(Path(__file__).parent / "templates")
)


@app.exception_handler(RequestValidationError)
async def _validation_handler(request: Request, exc: RequestValidationError):
    """POST /api/weather のセンサー値範囲外などは 200 OK + 'rejected' で応答（DB登録なし）。
    他エンドポイントは従来通り 422。
    """
    if request.method == "POST" and request.url.path == "/api/weather":
        return JSONResponse(
            status_code=200,
            content={"status": "rejected", "reason": "validation failed",
                     "errors": exc.errors()},
        )
    return JSONResponse(status_code=422, content={"detail": exc.errors()})


# --- HTML ---


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(
        request, "index.html", {"read_only": _via_tunnel(request)}
    )


@app.get("/service-worker.js")
async def service_worker():
    """Serve SW from root scope so it can control '/'."""
    sw_path = Path(__file__).parent / "static" / "service-worker.js"
    return FileResponse(
        sw_path,
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/"},
    )


# --- API ---


@app.post("/api/weather", status_code=201)
async def post_weather(data: WeatherInput):
    db = await get_db()
    try:
        # Weather Underground で補完したレコードのうち、この観測以降のものは消す（装置の観測を正とする）。
        # サーバが止まっていた間の観測を受信ブリッジが後から再送してきた場合など。
        # 下の雨量計算は「最新のレコード」を前回とみなすので、この観測より新しいレコードを残さない。
        await db.execute(
            "DELETE FROM weather_records WHERE source = ? AND recorded_at >= ?",
            (wunderground.SOURCE, data.recorded_at),
        )

        # 異常検知: rainfall_total の見かけ降水強度が閾値超 → 装置リセット等として登録スキップ
        # 応答は 200 OK + 'rejected'。デバイス側のリトライを誘発しない。
        if await is_rainfall_anomaly(data.rainfall_total, data.recorded_at, db):
            return JSONResponse(
                status_code=200,
                content={
                    "status": "rejected",
                    "reason": (
                        f"rainfall_total apparent rate exceeds "
                        f"{MAX_APPARENT_RATE} mm/h (suspected counter restoration)"
                    ),
                },
            )

        delta, rate = await calc_rainfall(data.rainfall_total, data.recorded_at, db)

        await db.execute(
            """
            INSERT INTO weather_records
                (station_id, recorded_at, temperature, humidity,
                 rainfall_total, rainfall_delta, rainfall_rate,
                 wind_dir, wind_avg, wind_gust, illuminance, uv_index,
                 pressure)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                data.station_id,
                data.recorded_at,
                data.temperature,
                data.humidity,
                data.rainfall_total,
                delta,
                rate,
                data.wind_dir,
                data.wind_avg,
                data.wind_gust,
                data.illuminance,
                data.uv_index,
                data.pressure,
            ),
        )
        await db.commit()

        # 過去の NULL レコードをバックフィル
        await backfill_rainfall_rate(db)
        await db.commit()

        # 挿入したレコードを取得
        cursor = await db.execute(
            "SELECT * FROM weather_records ORDER BY id DESC LIMIT 1"
        )
        row = await cursor.fetchone()
        record = dict(row)

        # SSE用: 新レコードの rate は NULL なので
        # 直前のバックフィル済みレコードの rate を暫定セット
        if record["rainfall_rate"] is None:
            cursor = await db.execute(
                "SELECT rainfall_rate FROM weather_records "
                "WHERE rainfall_rate IS NOT NULL "
                "ORDER BY recorded_at DESC LIMIT 1"
            )
            prev = await cursor.fetchone()
            if prev and prev["rainfall_rate"] is not None:
                record["rainfall_rate"] = prev["rainfall_rate"]
    finally:
        await db.close()

    _notify_sse(record)
    return record


@app.delete("/api/weather/{record_id}")
async def delete_weather(record_id: int):
    """指定 ID のレコードを削除する。

    同時に送られた測定値（同一 station_id・recorded_at のレコード）はまとめて削除する。
    1 レコードに全センサー値が入っているため、これで「その時刻の測定値すべて」が消える。
    削除後は後続レコードの rainfall_delta と全レコードの瞬間雨量を再計算する。
    """
    db = await get_db()
    try:
        cursor = await db.execute(
            "SELECT recorded_at, station_id FROM weather_records WHERE id = ?",
            (record_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return JSONResponse(status_code=404, content={"status": "not_found"})

        rec_time = row["recorded_at"]
        station = row["station_id"]

        # 同一 station_id・recorded_at（同時送信）のレコードをまとめて削除
        cursor = await db.execute(
            "DELETE FROM weather_records WHERE recorded_at = ? AND station_id = ?",
            (rec_time, station),
        )
        deleted = cursor.rowcount
        await db.commit()

        # 後続レコードの delta 補正 + 全 rate 再計算
        await recompute_after_deletion(db, rec_time, station)
        await db.commit()
    finally:
        await db.close()

    return {"status": "deleted", "deleted": deleted, "recorded_at": rec_time}


_BUCKET_AVG_SQL = """
    SELECT
        MIN(id)                     AS id,
        station_id,
        AVG(recorded_at)            AS recorded_at,
        AVG(temperature)            AS temperature,
        AVG(humidity)               AS humidity,
        MAX(rainfall_total)         AS rainfall_total,
        SUM(rainfall_delta)         AS rainfall_delta,
        AVG(rainfall_rate)          AS rainfall_rate,
        CASE WHEN COUNT(wind_dir) = 0 THEN NULL
             ELSE (DEGREES(ATAN2(
                 AVG(SIN(wind_dir * 0.017453292519943295)),
                 AVG(COS(wind_dir * 0.017453292519943295))
             )) + 360) % 360
        END                         AS wind_dir,
        AVG(wind_avg)               AS wind_avg,
        MAX(wind_gust)              AS wind_gust,
        AVG(illuminance)            AS illuminance,
        AVG(uv_index)               AS uv_index,
        AVG(pressure)               AS pressure,
        MAX(source)                 AS source
    FROM weather_records
    WHERE recorded_at >= ? AND recorded_at <= ?
    GROUP BY CAST((recorded_at - ?) / ? AS INTEGER), station_id
    ORDER BY recorded_at
"""


@app.get("/api/weather/latest")
async def get_latest(
    since: float | None = Query(default=None, description="開始Unix timestamp"),
    until: float | None = Query(default=None, description="終了Unix timestamp"),
    limit: int = Query(default=120, ge=1, le=100000),
    max_points: int = Query(default=600, ge=1, le=5000, description="最大返却件数（間引き）"),
):
    db = await get_db()
    try:
        if since is not None:
            end = until if until is not None else 9999999999.0

            cursor = await db.execute(
                "SELECT COUNT(*), MIN(recorded_at), MAX(recorded_at) "
                "FROM weather_records "
                "WHERE recorded_at >= ? AND recorded_at <= ?",
                (since, end),
            )
            total, t_min, t_max = await cursor.fetchone()

            if total == 0:
                return []

            if total <= max_points or t_max == t_min:
                # 間引き不要 — 全件返却
                cursor = await db.execute(
                    "SELECT * FROM weather_records "
                    "WHERE recorded_at >= ? AND recorded_at <= ? "
                    "ORDER BY recorded_at",
                    (since, end),
                )
            else:
                # バケット平均で間引き
                bucket_sec = (t_max - t_min) / max_points
                cursor = await db.execute(
                    _BUCKET_AVG_SQL, (since, end, since, bucket_sec)
                )
        else:
            # 従来互換: limit 件取得
            cursor = await db.execute(
                "SELECT * FROM weather_records "
                "ORDER BY recorded_at DESC LIMIT ?",
                (limit,),
            )

        rows = await cursor.fetchall()
    finally:
        await db.close()

    records = [dict(r) for r in rows]
    if since is None:
        records.reverse()
    return records


@app.get("/api/weather/extremes")
async def get_extremes(
    days: int = Query(default=3, ge=1, le=30),
    tz_offset: int = Query(default=540, description="UTC からのオフセット（分）。JST=540"),
):
    """直近 N 日間の日別極値を返す。"""
    import time

    tz_sec = tz_offset * 60
    now_local = time.time() + tz_sec
    today_start_local = int(now_local / 86400) * 86400
    since_utc = today_start_local - (days - 1) * 86400 - tz_sec

    db = await get_db()
    try:
        cursor = await db.execute(
            """
            SELECT
                CAST((recorded_at + ?) / 86400 AS INTEGER) AS day_num,
                MIN(temperature)    AS temp_min,
                MAX(temperature)    AS temp_max,
                MIN(humidity)       AS hum_min,
                MAX(humidity)       AS hum_max,
                MAX(wind_gust)      AS wind_max,
                MAX(illuminance)    AS lux_max,
                MAX(uv_index)       AS uv_max,
                MAX(rainfall_rate)  AS rain_rate_max,
                SUM(rainfall_delta) AS rain_24h,
                MIN(pressure)       AS pressure_min,
                MAX(pressure)       AS pressure_max
            FROM weather_records
            WHERE recorded_at >= ?
            GROUP BY day_num
            ORDER BY day_num DESC
            """,
            (tz_sec, since_utc),
        )
        rows = await cursor.fetchall()
    finally:
        await db.close()

    result = []
    for r in rows:
        d = dict(r)
        # day_num → 日付文字列 (ローカル)
        epoch = d["day_num"] * 86400  # local midnight epoch
        d["date"] = f"{epoch}"  # フロント側で変換
        result.append(d)
    return result


@app.get("/api/weather/stream")
async def stream():
    queue: asyncio.Queue = asyncio.Queue()
    _sse_clients.append(queue)

    async def event_generator():
        try:
            while True:
                record = await queue.get()
                yield {"event": "weather", "data": json.dumps(record)}
        except asyncio.CancelledError:
            pass
        finally:
            _sse_clients.remove(queue)

    return EventSourceResponse(event_generator())
