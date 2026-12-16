"""これまでの欠測を Weather Underground (WU) の観測で補完する。

記録が 5 分より長く空いている時間帯と、装置のレコードで値が抜けている項目 (NULL) を、
WU の観測で埋める。埋め方は app/wunderground.py の説明を参照。

Usage (サーバのホストで。WU からダウンロードした CSV を data/wu/ に置いておく):
    docker compose exec weather-server python3 /app/scripts/wu_backfill.py --csv /app/data/wu --dry-run
    docker compose exec weather-server python3 /app/scripts/wu_backfill.py --csv /app/data/wu
    # 装置の稼働期間の穴は API の 5 分平均で埋める (CSV は 5 分間の最大値なので風速が 0.5 m/s ほど
    # 高めに出る)。環境変数 WU_API_KEY / WU_STATION_ID が要る
    docker compose exec weather-server python3 /app/scripts/wu_backfill.py --csv /app/data/wu --api

オプション:
    --since / --until YYYY-MM-DD   埋める範囲を絞る (局地日)。既定は WU の最初の観測から
                                   装置の最新レコードまで (装置の記録が始まる前の期間も足す)
    --dry-run                      メモリ上の複製で試し、結果を表示するだけ
    --no-backup                    バックアップ (DB と同じ場所に *.bak.wu.<日時>.db) を作らない

何度実行しても重複しない (埋めた所はもう穴ではないので)。
"""
from __future__ import annotations

import argparse
import glob
import os
import sqlite3
import statistics
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import wunderground as wu  # noqa: E402


def fmt(t: float | None) -> str:
    return "-" if t is None else datetime.fromtimestamp(t, wu.TZ).strftime("%Y-%m-%d %H:%M")


def load_csvs(specs: list[str]) -> list[dict]:
    paths: list[str] = []
    for s in specs:
        if os.path.isdir(s):
            paths += sorted(glob.glob(os.path.join(s, "*.csv")))
        elif any(c in s for c in "*?["):
            paths += sorted(glob.glob(s))
        else:
            paths.append(s)
    if not paths:
        sys.exit(f"CSV が見つからない: {' '.join(specs)}")
    by_t: dict[float, dict] = {}
    for p in paths:
        obs = wu.parse_csv(p)
        span = f"{fmt(obs[0]['t'])} 〜 {fmt(obs[-1]['t'])}" if obs else "-"
        print(f"  CSV {p}: {len(obs)} 件 ({span})")
        for o in obs:
            by_t[o["t"]] = o
    return [by_t[t] for t in sorted(by_t)]


def gap_days(gaps: list[wu.Gap], start: float) -> list:
    """start 以降の穴が掛かっている局地日。"""
    days = set()
    for g in gaps:
        lo = max(g.lo, start)
        if g.hi <= lo:
            continue
        d, end = wu.local_day(lo), wu.local_day(g.hi)
        while d <= end:
            days.add(d)
            d += timedelta(days=1)
    return sorted(days)


def fetch_api_days(days: list, max_calls: int) -> dict:
    key = os.environ.get("WU_API_KEY", "")
    station = os.environ.get("WU_STATION_ID", "")
    if not key or not station:
        sys.exit("--api には環境変数 WU_API_KEY と WU_STATION_ID が要る")
    if len(days) > max_calls:
        print(f"  API: 穴のある日が {len(days)} 日。新しい方の {max_calls} 日だけ取る "
              f"(--max-api-calls で変更)")
        days = days[-max_calls:]
    out = {}
    for n, d in enumerate(days, 1):
        if n > 1:
            time.sleep(2.1)   # WU の上限は 1 分に 30 回
        try:
            obs = wu.fetch_day(key, station, d)
        except wu.WUError as e:
            print(f"  API {d}: 失敗 ({e})。この日は CSV を使う")
            continue
        if obs:
            out[d] = obs
        if n % 20 == 0 or n == len(days):
            print(f"  API: {n}/{len(days)} 日")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=os.environ.get("DB_PATH", "data/weather.db"))
    ap.add_argument("--csv", nargs="*", default=[], help="WU の CSV (ファイル・フォルダ・ワイルドカード)")
    ap.add_argument("--api", action="store_true", help="装置の稼働期間の穴を API で埋める")
    ap.add_argument("--max-api-calls", type=int, default=400)
    ap.add_argument("--since", help="YYYY-MM-DD (局地日)")
    ap.add_argument("--until", help="YYYY-MM-DD (局地日、その日を含む)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-backup", action="store_true")
    args = ap.parse_args()

    if not args.csv and not args.api:
        ap.error("--csv か --api (または両方) を指定する")
    db_path = Path(args.db)
    if not db_path.exists():
        sys.exit(f"DB が見つからない: {db_path}")

    disk = sqlite3.connect(str(db_path), timeout=30)
    if args.dry_run:
        conn = sqlite3.connect(":memory:")
        disk.backup(conn)
        disk.close()
        print("[DRY-RUN] メモリ上の複製で試す (DB は変えない)")
    else:
        if not args.no_backup:
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            bak = db_path.parent / f"{db_path.stem}.bak.wu.{ts}{db_path.suffix}"
            with sqlite3.connect(str(bak)) as b:
                disk.backup(b)
            print(f"バックアップ: {bak}")
        conn = disk
    wu.ensure_schema(conn)

    first_dev, last_rec = conn.execute(
        "SELECT (SELECT MIN(recorded_at) FROM weather_records WHERE source IS NULL), "
        "MAX(recorded_at) FROM weather_records").fetchone()
    if last_rec is None:
        sys.exit("DB にレコードが無い")

    print("WU の観測を読む")
    obs = load_csvs(args.csv) if args.csv else []

    def day_start(s: str) -> float:
        return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=wu.TZ).timestamp()

    if args.since:
        t0 = day_start(args.since)
    else:
        t0 = min([o["t"] for o in obs[:1]] + [first_dev or last_rec])
    # 装置の最新レコードより後 (いまの欠測) はサーバが API で埋めるので、ここでは触らない
    t1 = min(last_rec, day_start(args.until) + 86400) if args.until else last_rec
    print(f"範囲: {fmt(t0)} 〜 {fmt(t1)} (装置の記録の始まり: {fmt(first_dev)})")

    gaps = wu.find_gaps(conn, t0, t1)
    print(f"穴: {len(gaps)} か所、計 {sum(g.hi - g.lo for g in gaps) / 3600:.1f} 時間")

    if args.api:
        # API は 1 日 1 回の呼び出しになるので、装置の稼働期間だけ (それより前は CSV)
        # 今日の分は取らない (history/all の応答は 24 時間キャッシュされ、途中までのものが残る)
        today = wu.local_day(time.time())
        days = [d for d in (gap_days(gaps, first_dev) if first_dev else []) if d < today]
        print(f"API から {len(days)} 日分を取る")
        api = fetch_api_days(days, args.max_api_calls)
        api_days = {d.isoformat() for d in api}
        obs = [o for o in obs if o["day"] not in api_days]
        for v in api.values():
            obs.extend(v)
        obs.sort(key=lambda o: o["t"])
        print(f"  API: {len(api)} 日分を使う")

    if not obs:
        sys.exit("WU の観測が無い")

    calib = wu.PressureCalibrator(conn, obs)
    station = wu.station_id_of(conn)

    filled = wu.fill_gaps(conn, obs, gaps, station, calib, commit_each=not args.dry_run)
    nulls = wu.fill_nulls(conn, obs, t0, t1, calib)
    if not args.dry_run:
        conn.commit()

    inserted = sum(len(c) for _, c in filled)
    pre = sum(len(c) for g, c in filled if first_dev is None or g.hi <= first_dev)
    rain = sum(g.rain for g, _ in filled)
    print(f"\n追加: {inserted} 件 (うち装置の記録が始まる前: {pre} 件)、雨量 {rain:.1f} mm")
    print(f"埋めた穴: {len(filled)} / {len(gaps)} か所 (残りは WU にも観測が無い)")
    if calib.ts:
        print(f"気圧の補正 (WU − 装置): 中央値 {statistics.median(calib.diffs):.2f} hPa "
              f"(重なる観測 {len(calib.ts)} 件から。補完する時間の前後 2 日の値で補正)")
    else:
        print(f"気圧の補正: 重なる観測が無いので既定の {wu.DEFAULT_PRESSURE_OFFSET} hPa")
    print("装置のレコードで抜けていた値を埋めた件数: "
          + (", ".join(f"{k} {v}" for k, v in nulls.items()) if nulls else "なし"))
    big = sorted(filled, key=lambda x: -(x[0].hi - x[0].lo))[:15]
    if big:
        print("\n埋めた穴 (長い順):")
        for g, c in big:
            print(f"  {fmt(g.a)} 〜 {fmt(g.b)}  {(g.hi - g.lo) / 3600:7.1f} 時間  {len(c):6d} 件")

    if args.dry_run:
        print("\n[DRY-RUN] 書き込みはしていない")
        return 0

    print("\n瞬間雨量を計算し直す")
    n = wu.recompute_rates(conn, commit_each=True)
    conn.commit()
    conn.close()
    print(f"  {n} 件。完了")
    return 0


if __name__ == "__main__":
    sys.exit(main())
