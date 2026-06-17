#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import io
import json
import sys
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zipfile import ZipFile


API_URL = "https://api.binance.com/api/v3/klines"
ARCHIVE_URL = "https://data.binance.vision/data/spot"
MAX_LIMIT = 1000

INTERVAL_MS = {
    "15m": 15 * 60 * 1000,
    "1h": 60 * 60 * 1000,
    "4h": 4 * 60 * 60 * 1000,
    "1d": 24 * 60 * 60 * 1000,
}


@dataclass
class FetchSummary:
    interval: str
    rows: int
    first_open_time: int | None
    last_open_time: int | None
    output_file: str


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Download BTC spot klines from Binance into CSV files."
    )
    parser.add_argument("--symbol", default="BTCUSDT", help="Binance spot symbol")
    parser.add_argument(
        "--intervals",
        nargs="+",
        default=["1d", "4h", "1h", "15m"],
        help="Intervals to fetch",
    )
    parser.add_argument(
        "--start-date",
        default="2017-01-01",
        help="UTC start date in YYYY-MM-DD format",
    )
    parser.add_argument(
        "--end-date",
        default=None,
        help="Optional UTC end date in YYYY-MM-DD format",
    )
    parser.add_argument(
        "--output-dir",
        default="binance_btc_data",
        help="Directory for CSV outputs",
    )
    parser.add_argument(
        "--sleep-seconds",
        type=float,
        default=0.12,
        help="Pause between requests to stay well under rate limits",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=5,
        help="Retries per request",
    )
    parser.add_argument(
        "--source",
        choices=["auto", "rest", "archive"],
        default="auto",
        help="Data source selection",
    )
    return parser.parse_args()


def to_utc_ms(date_str: str) -> int:
    dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=UTC)
    return int(dt.timestamp() * 1000)


def ms_to_iso(ms: int | None) -> str | None:
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=UTC).isoformat()


def normalize_epoch_ms(value: int | str) -> int:
    timestamp = int(value)
    if timestamp >= 10**15:
        return timestamp // 1000
    return timestamp


def month_starts(start_dt: date, end_dt: date) -> Iterable[date]:
    current = date(start_dt.year, start_dt.month, 1)
    last = date(end_dt.year, end_dt.month, 1)
    while current <= last:
        yield current
        if current.month == 12:
            current = date(current.year + 1, 1, 1)
        else:
            current = date(current.year, current.month + 1, 1)


def day_starts(start_dt: date, end_dt: date) -> Iterable[date]:
    current = start_dt
    while current <= end_dt:
        yield current
        current += timedelta(days=1)


def request_klines(
    symbol: str,
    interval: str,
    start_time: int,
    end_time: int | None,
    retries: int,
) -> list[list]:
    params = {
        "symbol": symbol,
        "interval": interval,
        "startTime": start_time,
        "limit": MAX_LIMIT,
    }
    if end_time is not None:
        params["endTime"] = end_time

    url = f"{API_URL}?{urlencode(params)}"
    request = Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Accept": "application/json",
        },
    )

    backoff = 1.0
    for attempt in range(1, retries + 1):
        try:
            with urlopen(request, timeout=30) as response:
                payload = response.read().decode("utf-8")
                data = json.loads(payload)
                if not isinstance(data, list):
                    raise RuntimeError(f"Unexpected response: {data}")
                return data
        except HTTPError as exc:
            retry_after = exc.headers.get("Retry-After")
            if exc.code in (418, 429) and retry_after:
                time.sleep(float(retry_after))
                continue
            body = exc.read().decode("utf-8", errors="replace")
            if attempt == retries:
                raise RuntimeError(f"HTTP {exc.code}: {body}") from exc
        except (URLError, TimeoutError, json.JSONDecodeError) as exc:
            if attempt == retries:
                raise RuntimeError(f"Request failed after {retries} attempts: {exc}") from exc
        time.sleep(backoff)
        backoff = min(backoff * 2, 20)

    raise RuntimeError("Unreachable retry state")


def request_bytes(url: str, retries: int) -> bytes | None:
    request = Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Accept": "*/*",
        },
    )
    backoff = 1.0
    for attempt in range(1, retries + 1):
        try:
            with urlopen(request, timeout=60) as response:
                return response.read()
        except HTTPError as exc:
            if exc.code == 404:
                return None
            body = exc.read().decode("utf-8", errors="replace")
            if attempt == retries:
                raise RuntimeError(f"HTTP {exc.code}: {body}") from exc
        except (URLError, TimeoutError) as exc:
            if attempt == retries:
                raise RuntimeError(f"Download failed after {retries} attempts: {exc}") from exc
        time.sleep(backoff)
        backoff = min(backoff * 2, 20)

    raise RuntimeError("Unreachable retry state")


def archive_url(symbol: str, interval: str, period: date, frequency: str) -> str:
    if frequency == "monthly":
        stamp = f"{period.year:04d}-{period.month:02d}"
    elif frequency == "daily":
        stamp = f"{period.year:04d}-{period.month:02d}-{period.day:02d}"
    else:
        raise ValueError(f"Unsupported frequency: {frequency}")
    return (
        f"{ARCHIVE_URL}/{frequency}/klines/{symbol}/{interval}/"
        f"{symbol}-{interval}-{stamp}.zip"
    )


def rows_from_archive(blob: bytes) -> list[list[str]]:
    with ZipFile(io.BytesIO(blob)) as zf:
        names = zf.namelist()
        if not names:
            return []
        with zf.open(names[0]) as raw:
            text = io.TextIOWrapper(raw, encoding="utf-8")
            reader = csv.reader(text)
            return [row for row in reader if row]


def write_rows(writer: csv.writer, rows: Iterable[list]) -> int:
    count = 0
    for row in rows:
        open_time_ms = normalize_epoch_ms(row[0])
        close_time_ms = normalize_epoch_ms(row[6])
        writer.writerow(
            [
                open_time_ms,
                ms_to_iso(open_time_ms),
                row[1],
                row[2],
                row[3],
                row[4],
                row[5],
                close_time_ms,
                ms_to_iso(close_time_ms),
                row[7],
                row[8],
                row[9],
                row[10],
            ]
        )
        count += 1
    return count


def fetch_interval(
    symbol: str,
    interval: str,
    start_ms: int,
    end_ms: int | None,
    output_dir: Path,
    sleep_seconds: float,
    retries: int,
) -> FetchSummary:
    step_ms = INTERVAL_MS[interval]
    output_file = output_dir / f"{symbol.lower()}_{interval}.csv"

    total_rows = 0
    first_open_time = None
    last_open_time = None
    cursor = start_ms

    with output_file.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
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
        )

        while True:
            batch = request_klines(symbol, interval, cursor, end_ms, retries)
            if not batch:
                break

            if first_open_time is None:
                first_open_time = batch[0][0]

            total_rows += write_rows(writer, batch)
            last_open_time = batch[-1][0]

            if len(batch) < MAX_LIMIT:
                break

            next_cursor = last_open_time + step_ms
            if next_cursor <= cursor:
                raise RuntimeError(
                    f"Cursor did not advance for {symbol} {interval}: {cursor} -> {next_cursor}"
                )

            if end_ms is not None and next_cursor > end_ms:
                break

            cursor = next_cursor
            time.sleep(sleep_seconds)

    return FetchSummary(
        interval=interval,
        rows=total_rows,
        first_open_time=first_open_time,
        last_open_time=last_open_time,
        output_file=str(output_file),
    )


def fetch_interval_archive(
    symbol: str,
    interval: str,
    start_ms: int,
    end_ms: int | None,
    output_dir: Path,
    sleep_seconds: float,
    retries: int,
) -> FetchSummary:
    output_file = output_dir / f"{symbol.lower()}_{interval}.csv"
    start_dt = datetime.fromtimestamp(start_ms / 1000, tz=UTC).date()
    effective_end_ms = end_ms if end_ms is not None else int(datetime.now(tz=UTC).timestamp() * 1000)
    end_dt = datetime.fromtimestamp(effective_end_ms / 1000, tz=UTC).date()

    total_rows = 0
    first_open_time = None
    last_open_time = None
    seen_open_times: set[int] = set()

    with output_file.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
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
        )

        for month_start in month_starts(start_dt, end_dt):
            url = archive_url(symbol, interval, month_start, "monthly")
            blob = request_bytes(url, retries)
            if blob is None:
                continue
            rows = rows_from_archive(blob)
            for row in rows:
                open_time = normalize_epoch_ms(row[0])
                if open_time < start_ms or (end_ms is not None and open_time > end_ms):
                    continue
                if open_time in seen_open_times:
                    continue
                seen_open_times.add(open_time)
                if first_open_time is None:
                    first_open_time = open_time
                last_open_time = open_time
                total_rows += write_rows(writer, [row])
            time.sleep(sleep_seconds)

        current_month_start = date(end_dt.year, end_dt.month, 1)
        for day_start in day_starts(current_month_start, end_dt):
            url = archive_url(symbol, interval, day_start, "daily")
            blob = request_bytes(url, retries)
            if blob is None:
                continue
            rows = rows_from_archive(blob)
            for row in rows:
                open_time = normalize_epoch_ms(row[0])
                if open_time < start_ms or (end_ms is not None and open_time > end_ms):
                    continue
                if open_time in seen_open_times:
                    continue
                seen_open_times.add(open_time)
                if first_open_time is None:
                    first_open_time = open_time
                last_open_time = open_time
                total_rows += write_rows(writer, [row])
            time.sleep(sleep_seconds)

    return FetchSummary(
        interval=interval,
        rows=total_rows,
        first_open_time=first_open_time,
        last_open_time=last_open_time,
        output_file=str(output_file),
    )


def main() -> int:
    args = parse_args()

    invalid = [interval for interval in args.intervals if interval not in INTERVAL_MS]
    if invalid:
        raise SystemExit(f"Unsupported intervals: {', '.join(invalid)}")

    start_ms = to_utc_ms(args.start_date)
    end_ms = to_utc_ms(args.end_date) if args.end_date else None

    if end_ms is not None and end_ms < start_ms:
        raise SystemExit("end-date must be on or after start-date")

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    rest_available = args.source == "rest"
    if args.source == "auto":
        try:
            probe = request_klines(args.symbol, args.intervals[0], start_ms, end_ms, retries=1)
            rest_available = isinstance(probe, list)
        except Exception:
            rest_available = False

    source_used = "rest" if rest_available else "archive"
    if args.source == "rest" and not rest_available:
        raise SystemExit("REST source requested, but the Binance REST endpoint is unreachable")

    summaries: list[FetchSummary] = []
    for interval in args.intervals:
        print(
            f"Fetching {args.symbol} {interval} from {args.start_date} via {source_used}...",
            flush=True,
        )
        if source_used == "rest":
            summary = fetch_interval(
                symbol=args.symbol,
                interval=interval,
                start_ms=start_ms,
                end_ms=end_ms,
                output_dir=output_dir,
                sleep_seconds=args.sleep_seconds,
                retries=args.retries,
            )
        else:
            summary = fetch_interval_archive(
                symbol=args.symbol,
                interval=interval,
                start_ms=start_ms,
                end_ms=end_ms,
                output_dir=output_dir,
                sleep_seconds=args.sleep_seconds,
                retries=args.retries,
            )
        summaries.append(summary)
        print(
            f"  wrote {summary.rows} rows to {summary.output_file} "
            f"({ms_to_iso(summary.first_open_time)} -> {ms_to_iso(summary.last_open_time)})",
            flush=True,
        )

    manifest_path = output_dir / f"{args.symbol.lower()}_manifest.json"
    manifest = {
        "symbol": args.symbol,
        "source_used": source_used,
        "start_date": args.start_date,
        "end_date": args.end_date,
        "generated_at_utc": datetime.now(tz=UTC).isoformat(),
        "intervals": [
            {
                "interval": item.interval,
                "rows": item.rows,
                "first_open_time_utc": ms_to_iso(item.first_open_time),
                "last_open_time_utc": ms_to_iso(item.last_open_time),
                "output_file": item.output_file,
            }
            for item in summaries
        ],
    }
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"Manifest written to {manifest_path}", flush=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("Interrupted by user", file=sys.stderr)
        raise SystemExit(130)
