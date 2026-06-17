#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import io
import json
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zipfile import ZipFile


ARCHIVE_URL = "https://data.binance.vision/data/spot/daily/klines"
DEFAULT_INTERVALS = ["1d", "4h", "1h", "15m"]
HEADER = [
    "open_time_ms",
    "open_time_utc",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "close_time_ms",
    "close_time_utc",
    "quote_asset_volume",
    "number_of_trades",
    "taker_buy_base_volume",
    "taker_buy_quote_volume",
]


@dataclass
class UpdateSummary:
    interval: str
    before_rows: int
    after_rows: int
    added_rows: int
    first_open_time: int | None
    last_open_time: int | None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Incrementally update Binance BTCUSDT kline CSVs.")
    parser.add_argument("--symbol", default="BTCUSDT")
    parser.add_argument("--data-dir", default="binance_btc_data")
    parser.add_argument("--intervals", nargs="+", default=DEFAULT_INTERVALS)
    parser.add_argument("--end-date", default=None, help="UTC date YYYY-MM-DD. Defaults to today.")
    parser.add_argument("--sleep-seconds", type=float, default=0.08)
    return parser.parse_args()


def normalize_epoch_ms(value: int | str) -> int:
    timestamp = int(value)
    if timestamp >= 10**15:
        return timestamp // 1000
    return timestamp


def ms_to_iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).isoformat()


def day_range(start: date, end: date):
    current = start
    while current <= end:
        yield current
        current += timedelta(days=1)


def archive_url(symbol: str, interval: str, day: date) -> str:
    stamp = f"{day.year:04d}-{day.month:02d}-{day.day:02d}"
    return f"{ARCHIVE_URL}/{symbol}/{interval}/{symbol}-{interval}-{stamp}.zip"


def request_bytes(url: str) -> bytes | None:
    request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "*/*"})
    try:
        with urlopen(request, timeout=45) as response:
            return response.read()
    except HTTPError as exc:
        if exc.code == 404:
            return None
        raise
    except (TimeoutError, URLError):
        return None


def rows_from_zip(blob: bytes) -> list[list[str]]:
    with ZipFile(io.BytesIO(blob)) as zf:
        names = zf.namelist()
        if not names:
            return []
        with zf.open(names[0]) as raw:
            reader = csv.reader(io.TextIOWrapper(raw, encoding="utf-8"))
            return [row for row in reader if row and row[0] != "open_time"]


def archive_row_to_csv(row: list[str]) -> list[str]:
    open_time = normalize_epoch_ms(row[0])
    close_time = normalize_epoch_ms(row[6])
    return [
        str(open_time),
        ms_to_iso(open_time),
        row[1],
        row[2],
        row[3],
        row[4],
        row[5],
        str(close_time),
        ms_to_iso(close_time),
        row[7],
        row[8],
        row[9],
        row[10],
    ]


def read_existing(path: Path) -> dict[int, list[str]]:
    rows: dict[int, list[str]] = {}
    if not path.exists():
        return rows
    with path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader, None)
        if header != HEADER:
            raise RuntimeError(f"Unexpected CSV header in {path}")
        for row in reader:
            if not row:
                continue
            rows[int(row[0])] = row
    return rows


def write_csv(path: Path, rows: dict[int, list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(HEADER)
        for open_time in sorted(rows):
            writer.writerow(rows[open_time])


def update_interval(symbol: str, interval: str, data_dir: Path, end_day: date, sleep_seconds: float) -> UpdateSummary:
    path = data_dir / f"{symbol.lower()}_{interval}.csv"
    existing = read_existing(path)
    before = len(existing)
    first_open = min(existing) if existing else None
    last_open = max(existing) if existing else None
    start_day = date(2017, 8, 17) if last_open is None else datetime.fromtimestamp(last_open / 1000, tz=UTC).date()

    for current_day in day_range(start_day, end_day):
        blob = request_bytes(archive_url(symbol, interval, current_day))
        if blob is None:
            continue
        for row in rows_from_zip(blob):
            csv_row = archive_row_to_csv(row)
            existing[int(csv_row[0])] = csv_row
        time.sleep(sleep_seconds)

    write_csv(path, existing)
    after = len(existing)
    return UpdateSummary(
        interval=interval,
        before_rows=before,
        after_rows=after,
        added_rows=after - before,
        first_open_time=min(existing) if existing else first_open,
        last_open_time=max(existing) if existing else last_open,
    )


def main() -> int:
    args = parse_args()
    data_dir = Path(args.data_dir)
    end_day = datetime.strptime(args.end_date, "%Y-%m-%d").date() if args.end_date else datetime.now(tz=UTC).date()
    summaries = [
        update_interval(args.symbol, interval, data_dir, end_day, args.sleep_seconds)
        for interval in args.intervals
    ]
    manifest = {
        "symbol": args.symbol,
        "source_used": "archive_daily_incremental",
        "updated_at_utc": datetime.now(tz=UTC).isoformat(),
        "end_date": end_day.isoformat(),
        "intervals": [
            {
                "interval": item.interval,
                "rows": item.after_rows,
                "added_rows": item.added_rows,
                "first_open_time_utc": ms_to_iso(item.first_open_time) if item.first_open_time else None,
                "last_open_time_utc": ms_to_iso(item.last_open_time) if item.last_open_time else None,
            }
            for item in summaries
        ],
    }
    (data_dir / f"{args.symbol.lower()}_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    for item in summaries:
        print(
            f"{item.interval}: {item.before_rows} -> {item.after_rows} "
            f"(+{item.added_rows}), last={ms_to_iso(item.last_open_time) if item.last_open_time else 'n/a'}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
