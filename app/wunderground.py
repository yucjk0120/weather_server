"""Weather Underground (WU) の観測で欠測を補完する。

同じ屋外センサの値が、別の経路 (センサのコンソール → WU) でも記録されている。受信の途絶や
サーバの停止で weather_records に穴が開いたとき、その時間帯を WU の 5 分ごとの観測で埋める。

- 補完したレコードは source = 'wu'。装置から届いたレコードは source = NULL。
- 記録が GAP_SEC より長く空いた区間を穴とみなし、穴の中 (両端から EDGE_SEC 以上離れた所) の
  WU 観測だけを入れる。装置のレコードがある時間帯には入れない。
- 雨量: WU は局地日ごとの積算 (0 時にリセット) なので、直前の観測との差を rainfall_delta に入れる。
  rainfall_total は NULL にする。装置の累計とは基準が違うので、装置の次のレコードの delta は
  0 になり (app/rainfall.py の calc_rainfall)、同じ雨を二重に数えない。
- 穴の後ろに装置のレコードがある (閉じた穴) とき、その delta は穴の間の雨を含んでいる。
  補完で入れた分を差し引いて、残りだけをそのレコードに残す。
- 気圧: WU (コンソール) は装置 (受信機の BME280) より 1.5 hPa ほど高い。重なっている時間の
  差の中央値を引いて、装置の値に合わせる。
- 照度: WU は日射 (W/m²) なので、センサの換算係数で lux に戻す。

標準ライブラリだけで動く (scripts/wu_backfill.py をコンテナ外からも実行できるように)。
"""
from __future__ import annotations

import bisect
import csv
from array import array
import json
import os
import sqlite3
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from app.rainfall import _rate_from_virtuals, _virtual_events_for_tip

SOURCE = "wu"
API_BASE = "https://api.weather.com/v2/pws"

# 記録がこれより長く空いたら欠測とみなす。装置は 16 秒ごと、WU は 5 分 (300〜302 秒) ごと。
# 7 分にすると、穴の中 (両端から EDGE_SEC を除いた 5 分) に WU の観測が必ず 1 つは入り、
# WU で埋めた所 (5 分おき) は穴に見えない
GAP_SEC = 420.0
EDGE_SEC = 60.0            # 穴の端 (前後の実レコード) からこれ以内の WU 観測は入れない
LUX_PER_WM2 = 126.7        # 日射 W/m² → 照度 lux (センサの換算係数。実測でも 126.8)
DEFAULT_PRESSURE_OFFSET = 1.5   # WU − 装置 (hPa)。重なる時間が無いときの既定値
CAL_WINDOW_SEC = 2 * 86400      # 気圧の補正値は、補完する時間の前後 2 日の重なりから求める
CAL_MIN_PAIRS = 12              # これより少なければ、時刻の近い順に CAL_NEAREST 組を使う
CAL_NEAREST = 288               # (5 分ごとで 1 日分)
NULL_FILL_MAX_SEC = 600.0       # 値の抜けを埋めるとき、前後の WU 観測がこれ以内にあること

# 局地時刻 (WU の日付の区切り)。日本は夏時間が無いので固定のずれで足りる。
TZ = timezone(timedelta(minutes=int(os.environ.get("WU_TZ_OFFSET_MIN", "540"))))

FIELDS = ("temperature", "humidity", "wind_dir", "wind_avg", "wind_gust",
          "illuminance", "uv_index", "pressure")

# app/models.py の WeatherInput と同じ範囲。外れた値は使わない。
_RANGES = {
    "temperature": (-60.0, 70.0),
    "humidity": (0.0, 100.0),
    "wind_dir": (0.0, 360.0),
    "wind_avg": (0.0, 200.0),
    "wind_gust": (0.0, 200.0),
    "illuminance": (0.0, 200000.0),
    "uv_index": (0.0, 20.0),
    "pressure": (800.0, 1100.0),
}


class WUError(Exception):
    pass


# ---------------------------------------------------------------------------
# WU の観測を読む
# ---------------------------------------------------------------------------
# 観測 1 件は dict: t (Unix 秒), day (局地日 'YYYY-MM-DD'), acc (その日の積算雨量 mm),
# rain (直前の観測からの雨量 mm), FIELDS の各値 (気圧は WU の値のまま、補正前)

def _num(v) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _kmh(v: float | None) -> float | None:
    return None if v is None else round(v / 3.6, 2)


def _obs(t: float, day: str, acc: float | None, **vals) -> dict:
    o = {"t": t, "day": day, "acc": acc, "rain": None, "since": None}
    for k in FIELDS:
        v = vals.get(k)
        lo, hi = _RANGES[k]
        o[k] = v if v is not None and lo <= v <= hi else None
    return o


def add_rain_deltas(obs: list[dict]) -> list[dict]:
    """時刻順の観測に rain (直前の観測からの雨量) と since (その起点の時刻) を付ける。

    WU の雨量は局地日ごとの積算 (0 時にリセット)。
    """
    day, top, since = None, 0.0, 0.0
    for o in obs:
        if o["day"] != day:
            # その日の最初の観測: 0 時からの積算
            day, top = o["day"], 0.0
            since = datetime.fromtimestamp(o["t"], TZ).replace(
                hour=0, minute=0, second=0, microsecond=0).timestamp()
        if o["acc"] is None:
            continue
        o["rain"] = round(max(0.0, o["acc"] - top), 3)
        o["since"] = since
        top, since = max(top, o["acc"]), o["t"]
    return obs


def parse_csv(path: str) -> list[dict]:
    """WU のサイトからダウンロードした観測の CSV (5 分ごと) を読む。

    CSV の値は 5 分間の最大値 (気温・風速・気圧・日射など)。突風が 0 のときは空欄になっている。
    """
    out = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            t = datetime.strptime(r["UTC Time"], "%Y-%m-%dT%H:%M:%SZ")
            ws = _num(r.get("Wind Speed (km/h)"))
            gust = _num(r.get("Wind Gust (km/h)"))
            if gust is None and ws is not None:
                gust = 0.0
            sr = _num(r.get("Solar Radiation (W/m²)"))
            out.append(_obs(
                t.replace(tzinfo=timezone.utc).timestamp(),
                r["Local Time"][:10],
                _num(r.get("Precipitation Accumulation (mm)")),
                temperature=_num(r.get("Temperature (°C)")),
                humidity=_num(r.get("Humidity (%)")),
                wind_dir=_num(r.get("Wind Direction (°)")),
                wind_avg=_kmh(ws),
                wind_gust=_kmh(gust),
                illuminance=None if sr is None else round(sr * LUX_PER_WM2, 1),
                uv_index=_num(r.get("UV Index")),
                pressure=_num(r.get("Pressure (hPa)")),
            ))
    out.sort(key=lambda o: o["t"])
    return add_rain_deltas(out)


def parse_api(observations: list[dict]) -> list[dict]:
    """API (history/all) の 5 分ごとの集計を読む。平均のある項目は平均、突風・日射・UV は最大。"""
    out = []
    for o in observations:
        m = o.get("metric") or {}
        pmax, pmin = _num(m.get("pressureMax")), _num(m.get("pressureMin"))
        p = (pmax + pmin) / 2 if pmax is not None and pmin is not None else (pmax or pmin)
        sr = _num(o.get("solarRadiationHigh"))
        out.append(_obs(
            float(o["epoch"]),
            str(o.get("obsTimeLocal", ""))[:10],
            _num(m.get("precipTotal")),
            temperature=_num(m.get("tempAvg")),
            humidity=_num(o.get("humidityAvg")),
            wind_dir=_num(o.get("winddirAvg")),
            wind_avg=_kmh(_num(m.get("windspeedAvg"))),
            wind_gust=_kmh(_num(m.get("windgustHigh"))),
            illuminance=None if sr is None else round(sr * LUX_PER_WM2, 1),
            uv_index=_num(o.get("uvHigh")),
            pressure=None if p is None else round(p, 2),
        ))
    out.sort(key=lambda o: o["t"])
    return add_rain_deltas(out)


def _fetch(api_key: str, station: str, path: str, label: str, timeout: float = 30.0,
           **params) -> list[dict]:
    q = urllib.parse.urlencode({
        "stationId": station, "format": "json", "units": "m",
        "numericPrecision": "decimal", **params, "apiKey": api_key,
    })
    req = urllib.request.Request(f"{API_BASE}/{path}?{q}",
                                 headers={"Accept": "application/json"})
    # 例外の文面に URL (API キーを含む) を残さない
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
    except urllib.error.HTTPError as e:
        raise WUError(f"HTTP {e.code} ({label})") from None
    except (urllib.error.URLError, OSError) as e:
        raise WUError(f"{getattr(e, 'reason', e)} ({label})") from None
    if not body.strip():   # 観測が無いと 204 (本文なし) が返る
        return []
    try:
        data = json.loads(body)
    except ValueError:
        raise WUError(f"JSON でない応答 ({label})") from None
    return parse_api(data.get("observations") or [])


def fetch_day(api_key: str, station: str, day: date) -> list[dict]:
    """過ぎた局地日の観測 (5 分ごと) を API から取る。

    今日の日付には使わない: この API の応答は 24 時間キャッシュされるので、最初に取った時点の
    途中までの観測が翌日まで返り続ける。今日の分は fetch_today で取る。
    """
    return _fetch(api_key, station, "history/all", str(day), date=day.strftime("%Y%m%d"))


def fetch_today(api_key: str, station: str) -> list[dict]:
    """今日 (局地日) の 0 時からの観測 (5 分ごと)。応答のキャッシュは 15 分。"""
    return _fetch(api_key, station, "observations/all/1day", "today")


def is_complete_day(obs: list[dict]) -> bool:
    """その日の最後まで観測がそろっているか (古いキャッシュの応答でないか)。"""
    if not obs:
        return False
    last = datetime.fromtimestamp(obs[-1]["t"], TZ)
    return (last.hour, last.minute) >= (23, 30)


def local_day(t: float) -> date:
    return datetime.fromtimestamp(t, TZ).date()


# ---------------------------------------------------------------------------
# DB
# ---------------------------------------------------------------------------
def ensure_schema(conn: sqlite3.Connection) -> None:
    """source 列が無ければ足す (サーバの init_db と同じ。サーバ更新前にスクリプトを流す場合に備えて)。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(weather_records)")}
    if "source" not in cols:
        conn.execute("ALTER TABLE weather_records ADD COLUMN source TEXT")
        conn.commit()


def station_id_of(conn: sqlite3.Connection) -> str:
    """補完レコードの station_id: 装置の最新レコードと同じにする。"""
    row = conn.execute(
        "SELECT station_id FROM weather_records WHERE source IS NULL "
        "ORDER BY recorded_at DESC LIMIT 1").fetchone()
    return row[0] if row else "ST-001"


@dataclass
class Gap:
    a: float | None       # 穴の直前のレコードの時刻 (無ければ None)
    b: float | None       # 穴の直後のレコードの時刻 (無ければ None = いまも欠測中)
    lo: float             # この時刻より後の
    hi: float             # この時刻より前の WU 観測を入れる
    next_id: int | None = None
    next_is_device: bool = False
    rain: float = 0.0     # 補完で入れた雨量 (fill_gaps が入れる)


def find_gaps(conn: sqlite3.Connection, t0: float, t1: float,
              gap_sec: float = GAP_SEC) -> list[Gap]:
    """[t0, t1] で、記録 (装置・補完の別を問わない) が gap_sec より長く空いている区間。"""
    prev = conn.execute(
        "SELECT recorded_at FROM weather_records WHERE recorded_at < ? "
        "ORDER BY recorded_at DESC LIMIT 1", (t0,)).fetchone()
    nxt = conn.execute(
        "SELECT recorded_at FROM weather_records WHERE recorded_at > ? "
        "ORDER BY recorded_at LIMIT 1", (t1,)).fetchone()
    cur = conn.execute(
        "SELECT id, recorded_at, source FROM weather_records "
        "WHERE recorded_at >= ? AND recorded_at <= ? ORDER BY recorded_at", (t0, t1))

    gaps: list[Gap] = []
    last = prev[0] if prev else None

    def close(t, rid, src):
        lo = t0 if last is None else max(t0, last + EDGE_SEC)
        hi = t1 if t is None else min(t1, t - EDGE_SEC)
        base = t0 if last is None else last
        end = t1 if t is None else t
        if end - base > gap_sec and hi > lo:
            gaps.append(Gap(last, t, lo, hi, rid, rid is not None and src is None))

    for rid, t, src in cur:
        close(t, rid, src)
        last = t
    if nxt:
        close(nxt[0], None, "")   # 範囲の後ろの記録 (delta は直さない)
    else:
        close(None, None, "")
    return gaps


class PressureCalibrator:
    """WU の気圧 − 装置の気圧 (WU の観測時刻までの 5 分平均) の組から補正値を出す。"""

    def __init__(self, conn: sqlite3.Connection, obs: list[dict]):
        pairs = []
        withp = [o for o in obs if o["pressure"] is not None]
        if withp:
            ts, acc = array("d"), array("d", [0.0])   # 時刻と気圧の累積和 (全期間でも軽く持てるように)
            for t, p in conn.execute(
                    "SELECT recorded_at, pressure FROM weather_records "
                    "WHERE source IS NULL AND pressure IS NOT NULL "
                    "AND recorded_at > ? AND recorded_at <= ? ORDER BY recorded_at",
                    (withp[0]["t"] - 300, withp[-1]["t"])):
                ts.append(t)
                acc.append(acc[-1] + p)
            for o in withp:
                i = bisect.bisect_right(ts, o["t"] - 300)
                j = bisect.bisect_right(ts, o["t"])
                if j - i >= 3:
                    pairs.append((o["t"], o["pressure"] - (acc[j] - acc[i]) / (j - i)))
        self.ts = [p[0] for p in pairs]
        self.diffs = [p[1] for p in pairs]
        self._cache: dict[tuple[int, int], float] = {}

    def offset(self, t0: float, t1: float) -> float:
        key = (int(t0 // 3600), int(t1 // 3600))
        if key in self._cache:
            return self._cache[key]
        if not self.ts:
            return DEFAULT_PRESSURE_OFFSET
        i = bisect.bisect_left(self.ts, t0 - CAL_WINDOW_SEC)
        j = bisect.bisect_right(self.ts, t1 + CAL_WINDOW_SEC)
        if j - i >= CAL_MIN_PAIRS:
            v = statistics.median(self.diffs[i:j])
        else:
            mid = (t0 + t1) / 2
            k = bisect.bisect_left(self.ts, mid)
            near = sorted(range(max(0, k - CAL_NEAREST), min(len(self.ts), k + CAL_NEAREST)),
                          key=lambda n: abs(self.ts[n] - mid))[:CAL_NEAREST]
            v = statistics.median(self.diffs[n] for n in near)
        self._cache[key] = v
        return v


_INSERT = (
    "INSERT INTO weather_records (station_id, recorded_at, temperature, humidity, "
    "rainfall_total, rainfall_delta, rainfall_rate, wind_dir, wind_avg, wind_gust, "
    "illuminance, uv_index, pressure, source) "
    "VALUES (?, ?, ?, ?, NULL, ?, NULL, ?, ?, ?, ?, ?, ?, ?)"
)


def fill_gaps(conn: sqlite3.Connection, obs: list[dict], gaps: list[Gap],
              station_id: str, calib: PressureCalibrator,
              commit_each: bool = False) -> list[tuple[Gap, list[dict]]]:
    """穴の中の WU 観測を入れる。戻り値: 穴ごとに入れた観測。

    commit_each=True なら穴ごとにコミットする (大量に入れるとき、サーバの書き込みを長く待たせない)。
    """
    times = [o["t"] for o in obs]
    done = []
    for g in gaps:
        cand = obs[bisect.bisect_right(times, g.lo):bisect.bisect_left(times, g.hi)]
        if not cand:
            continue
        off = calib.offset(cand[0]["t"], cand[-1]["t"])
        rains = [o["rain"] or 0.0 for o in cand]
        first = next((k for k, o in enumerate(cand) if o["rain"] is not None), None)
        if first is not None and g.a is not None and cand[first]["since"] < g.a:
            # 最初の観測の雨量は、穴の前 (since〜a) の分も含む。そこは既存のレコードが数えているので引く
            (before,) = conn.execute(
                "SELECT COALESCE(SUM(rainfall_delta), 0.0) FROM weather_records "
                "WHERE recorded_at > ? AND recorded_at <= ?",
                (cand[first]["since"], g.a)).fetchone()
            rains[first] = round(max(0.0, rains[first] - before), 3)
        conn.executemany(_INSERT, [(
            station_id, o["t"], o["temperature"], o["humidity"], r,
            o["wind_dir"], o["wind_avg"], o["wind_gust"], o["illuminance"], o["uv_index"],
            None if o["pressure"] is None else round(o["pressure"] - off, 2), SOURCE,
        ) for o, r in zip(cand, rains)])
        rain = g.rain = sum(rains)
        if g.next_is_device and rain > 0:
            # 穴の後ろの装置レコードの delta は穴の間の雨を含む: 補完で入れた分を差し引く
            conn.execute(
                "UPDATE weather_records SET rainfall_delta = "
                "MAX(0.0, ROUND(COALESCE(rainfall_delta, 0.0) - ?, 3)) WHERE id = ?",
                (rain, g.next_id))
        if commit_each:
            conn.commit()
        done.append((g, cand))
    return done


def _interp(obs_t: list[float], obs: list[dict], field: str, t: float) -> float | None:
    """t の前後の WU 観測から値を出す (風向は近い方、ほかは直線で結ぶ)。"""
    i = bisect.bisect_right(obs_t, t)
    before = next((obs[k] for k in range(i - 1, max(-1, i - 4), -1)
                   if obs[k][field] is not None), None)
    after = next((obs[k] for k in range(i, min(len(obs), i + 3))
                  if obs[k][field] is not None), None)
    if before is not None and t - before["t"] > NULL_FILL_MAX_SEC:
        before = None
    if after is not None and after["t"] - t > NULL_FILL_MAX_SEC:
        after = None
    if before is None and after is None:
        return None
    if before is None or after is None or field == "wind_dir" or after["t"] == before["t"]:
        near = before if after is None or (before is not None and
                                           t - before["t"] <= after["t"] - t) else after
        return near[field]
    w = (t - before["t"]) / (after["t"] - before["t"])
    return before[field] + (after[field] - before[field]) * w


def fill_nulls(conn: sqlite3.Connection, obs: list[dict], t0: float, t1: float,
               calib: PressureCalibrator) -> dict[str, int]:
    """装置のレコードで値が抜けている項目 (NULL) を、前後の WU 観測で埋める。コミットはしない。"""
    obs_t = [o["t"] for o in obs]
    counts = {}
    for f in FIELDS:
        rows = conn.execute(
            f"SELECT id, recorded_at FROM weather_records WHERE source IS NULL "
            f"AND {f} IS NULL AND recorded_at >= ? AND recorded_at <= ?", (t0, t1)).fetchall()
        updates = []
        for rid, t in rows:
            v = _interp(obs_t, obs, f, t)
            if v is None:
                continue
            if f == "pressure":
                v -= calib.offset(t, t)
            updates.append((round(v, 2), rid))
        if updates:
            conn.executemany(f"UPDATE weather_records SET {f} = ? WHERE id = ?", updates)
            counts[f] = len(updates)
    return counts


def recompute_rates(conn: sqlite3.Connection, t0: float | None = None,
                    t1: float | None = None, commit_each: bool = False,
                    batch: int = 5000) -> int:
    """rainfall_rate を app/rainfall.py と同じ方法で計算し直す。

    t0/t1 を渡すと、その間の雨量の変化が及ぶ範囲 (前後 1 時間) だけを直す。
    commit_each=True なら batch 件ごとにコミットする (全件のとき、サーバの書き込みを長く止めないため)。
    """
    if t0 is None or t1 is None:
        where, args = "", ()
        tip_where, tip_args = "", ()
    else:
        # 雨量の変化は前後 40 分までの rate に効く。余裕を見て rate は前後 1 時間、
        # その計算に要る雨量は前後 2 時間を読む
        where, args = "WHERE recorded_at >= ? AND recorded_at <= ?", (t0 - 3600, t1 + 3600)
        tip_where, tip_args = "AND recorded_at >= ? AND recorded_at <= ?", (t0 - 7200, t1 + 7200)

    virtuals: list[float] = []
    prev = None
    for t, d in conn.execute(
            "SELECT recorded_at, rainfall_delta FROM weather_records "
            f"WHERE rainfall_delta > 0 {tip_where} ORDER BY recorded_at", tip_args):
        virtuals.extend(_virtual_events_for_tip(t, d, prev))
        prev = t
    virtuals.sort()

    ids, times = array("q"), array("d")
    for rid, t in conn.execute(f"SELECT id, recorded_at FROM weather_records {where}", args):
        ids.append(rid)
        times.append(t)
    for i in range(0, len(ids), batch):
        conn.executemany(
            "UPDATE weather_records SET rainfall_rate = ? WHERE id = ?",
            [(_rate_from_virtuals(virtuals, times[k]), ids[k])
             for k in range(i, min(i + batch, len(ids)))])
        if commit_each:
            conn.commit()
    return len(ids)


# ---------------------------------------------------------------------------
# サーバ稼働中の補完 (app/main.py から 5 分ごとに別スレッドで呼ぶ)
# ---------------------------------------------------------------------------
LIVE_LOOKBACK_SEC = 24 * 3600   # 直近 24 時間の穴を見る
LIVE_GIVE_UP_SEC = 6 * 3600     # WU にもまだ観測が無い穴は、閉じてからこれだけ経つまで取り直す


class LiveFiller:
    def __init__(self, api_key: str, station: str):
        self.api_key = api_key
        self.station = station
        self.attempted: set[tuple[float | None, float | None]] = set()
        self.day_cache: dict[date, list[dict]] = {}   # 昨日以前の分 (もう変わらない)
        self.api_calls = 0

    def _day(self, day: date, today: date) -> list[dict]:
        if day in self.day_cache:
            return self.day_cache[day]
        self.api_calls += 1
        if day >= today:
            return fetch_today(self.api_key, self.station)
        obs = fetch_day(self.api_key, self.station, day)
        if is_complete_day(obs):   # 途中までの古い応答は覚えず、次の回に取り直す
            self.day_cache[day] = obs
            for d in [d for d in self.day_cache if d < today - timedelta(days=3)]:
                del self.day_cache[d]
        return obs

    def run(self, db_path: str, now: float | None = None) -> dict:
        """直近の穴を埋める。戻り値: 入れた件数と、いまの欠測の続きとして入れたレコード (SSE 用)。"""
        now = time.time() if now is None else now
        t0 = now - LIVE_LOOKBACK_SEC
        self.attempted = {k for k in self.attempted if k[1] is None or k[1] > t0}

        conn = sqlite3.connect(db_path, timeout=30)
        try:
            gaps = [g for g in find_gaps(conn, t0, now) if (g.a, g.b) not in self.attempted]
            if not gaps:
                return {"inserted": 0, "tail": []}

            today = local_day(now)
            days = sorted({local_day(g.lo) + timedelta(days=k)
                           for g in gaps
                           for k in range((local_day(g.hi) - local_day(g.lo)).days + 1)})
            obs: list[dict] = []
            for d in days:
                obs.extend(self._day(d, today))
            obs.sort(key=lambda o: o["t"])

            # 閉じた穴は、WU の観測が穴の後ろまで届いていれば、それ以上は増えないので次からは見ない
            last = obs[-1]["t"] if obs else 0.0
            for g in gaps:
                if g.b is not None and (last >= g.hi or now - g.b > LIVE_GIVE_UP_SEC):
                    self.attempted.add((g.a, g.b))
            if not obs:
                return {"inserted": 0, "tail": []}

            calib = PressureCalibrator(conn, obs)
            done = fill_gaps(conn, obs, gaps, station_id_of(conn), calib)
            inserted = [o for _, c in done for o in c]
            if not inserted:
                return {"inserted": 0, "tail": []}
            recompute_rates(conn, min(o["t"] for o in inserted), max(o["t"] for o in inserted))
            conn.commit()

            # いまも欠測中の穴 (後ろにレコードが無い) に入れた分は、最新の観測として画面に流す
            tail_t = [o["t"] for g, c in done if g.b is None for o in c]
            tail = []
            if tail_t:
                conn.row_factory = sqlite3.Row
                tail = [dict(r) for r in conn.execute(
                    "SELECT * FROM weather_records WHERE source = ? AND recorded_at >= ? "
                    "ORDER BY recorded_at", (SOURCE, min(tail_t)))]
            return {"inserted": len(inserted), "tail": tail,
                    "gaps": [(g.a, g.b) for g, _ in done]}
        finally:
            conn.close()
