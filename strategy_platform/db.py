from __future__ import annotations

import csv
import io
import json
import os
import time
import urllib.parse
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Iterable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zipfile import ZipFile

import pymysql


DB_NAME = "crypto_strategy"


def load_local_config() -> dict:
    path = Path(__file__).resolve().parent / "local_config.json"
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


LOCAL_CONFIG = load_local_config()
DB_CONFIG = {
    "host": os.environ.get("MYSQL_HOST", LOCAL_CONFIG.get("mysql_host", "127.0.0.1")),
    "port": int(os.environ.get("MYSQL_PORT", LOCAL_CONFIG.get("mysql_port", 3306))),
    "user": os.environ.get("MYSQL_USER", LOCAL_CONFIG.get("mysql_user", "root")),
    "password": os.environ.get("MYSQL_PASSWORD", LOCAL_CONFIG.get("mysql_password", "")),
    "charset": "utf8mb4",
    "autocommit": False,
    "cursorclass": pymysql.cursors.DictCursor,
}
ARCHIVE_URL = "https://data.binance.vision/data/spot/daily/klines"
SPOT_KLINES_URLS = (
    "https://data-api.binance.vision/api/v3/klines",
    "https://api.binance.com/api/v3/klines",
)
INTERVALS = ("15m", "1h", "4h", "1d")
INTERVAL_MS = {
    "15m": 15 * 60 * 1000,
    "1h": 60 * 60 * 1000,
    "4h": 4 * 60 * 60 * 1000,
    "1d": 24 * 60 * 60 * 1000,
}
CSV_HEADER = [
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


def connect(database: str | None = DB_NAME):
    config = dict(DB_CONFIG)
    if database:
        config["database"] = database
    return pymysql.connect(**config)


def init_db() -> None:
    with connect(database=None) as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS {DB_NAME} "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci"
            )
        conn.commit()

    schema = [
        """
        CREATE TABLE IF NOT EXISTS symbols (
            symbol VARCHAR(32) PRIMARY KEY,
            base_asset VARCHAR(20) NULL,
            quote_asset VARCHAR(20) NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'active',
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE IF NOT EXISTS klines (
            symbol VARCHAR(32) NOT NULL,
            interval_name VARCHAR(8) NOT NULL,
            open_time_ms BIGINT NOT NULL,
            open_time_utc DATETIME NOT NULL,
            open_price DOUBLE NOT NULL,
            high_price DOUBLE NOT NULL,
            low_price DOUBLE NOT NULL,
            close_price DOUBLE NOT NULL,
            volume DOUBLE NOT NULL,
            close_time_ms BIGINT NOT NULL,
            close_time_utc DATETIME NOT NULL,
            quote_asset_volume DOUBLE NOT NULL,
            number_of_trades BIGINT NOT NULL,
            taker_buy_base_volume DOUBLE NOT NULL,
            taker_buy_quote_volume DOUBLE NOT NULL,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (symbol, interval_name, open_time_ms),
            KEY idx_kline_lookup (symbol, interval_name, close_time_ms)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE IF NOT EXISTS backtest_runs (
            id BIGINT PRIMARY KEY AUTO_INCREMENT,
            symbol VARCHAR(32) NOT NULL,
            strategy_version VARCHAR(32) NOT NULL,
            params_json JSON NOT NULL,
            metrics_json JSON NOT NULL,
            latest_signal_json JSON NULL,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            KEY idx_runs_symbol_created (symbol, created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE IF NOT EXISTS backtest_trades (
            id BIGINT PRIMARY KEY AUTO_INCREMENT,
            run_id BIGINT NOT NULL,
            symbol VARCHAR(32) NOT NULL,
            side VARCHAR(12) NOT NULL,
            prediction VARCHAR(32) NOT NULL,
            entry_time_ms BIGINT NOT NULL,
            entry_price DOUBLE NOT NULL,
            stop_price DOUBLE NOT NULL,
            final_stop_price DOUBLE NOT NULL,
            tp1_price DOUBLE NOT NULL,
            tp2_price DOUBLE NOT NULL,
            exit_time_ms BIGINT NOT NULL,
            exit_price DOUBLE NOT NULL,
            score DOUBLE NOT NULL,
            range_score DOUBLE NOT NULL,
            pnl_cash DOUBLE NOT NULL,
            pnl_pct DOUBLE NOT NULL,
            r_multiple DOUBLE NOT NULL,
            reason VARCHAR(255) NOT NULL,
            setup TEXT NOT NULL,
            KEY idx_trades_run (run_id),
            KEY idx_trades_symbol_entry (symbol, entry_time_ms),
            CONSTRAINT fk_trades_run FOREIGN KEY (run_id) REFERENCES backtest_runs(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE IF NOT EXISTS notification_settings (
            id TINYINT PRIMARY KEY DEFAULT 1,
            config_json JSON NOT NULL,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE IF NOT EXISTS sent_alerts (
            id BIGINT PRIMARY KEY AUTO_INCREMENT,
            symbol VARCHAR(32) NOT NULL,
            signal_time_ms BIGINT NOT NULL,
            channel VARCHAR(32) NOT NULL,
            side VARCHAR(12) NOT NULL,
            score DOUBLE NOT NULL,
            message TEXT NOT NULL,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uk_alert_once (symbol, signal_time_ms, channel)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
    ]
    with connect() as conn:
        with conn.cursor() as cur:
            for statement in schema:
                cur.execute(statement)
        conn.commit()


def split_symbol(symbol: str) -> tuple[str | None, str | None]:
    symbol = symbol.upper()
    for quote in ("USDT", "FDUSD", "USDC", "BTC", "ETH", "BNB"):
        if symbol.endswith(quote) and len(symbol) > len(quote):
            return symbol[: -len(quote)], quote
    return None, None


def upsert_symbol(symbol: str) -> None:
    base, quote = split_symbol(symbol)
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO symbols (symbol, base_asset, quote_asset)
                VALUES (%s, %s, %s)
                ON DUPLICATE KEY UPDATE status='active', updated_at=CURRENT_TIMESTAMP
                """,
                (symbol.upper(), base, quote),
            )
        conn.commit()


def list_symbols() -> list[dict]:
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT s.symbol, s.base_asset, s.quote_asset, s.status,
                   MAX(CASE WHEN k.interval_name='1h' THEN k.open_time_ms END) AS last_1h,
                   MAX(CASE WHEN k.interval_name='4h' THEN k.open_time_ms END) AS last_4h,
                   MAX(CASE WHEN k.interval_name='1d' THEN k.open_time_ms END) AS last_1d
            FROM symbols s
            LEFT JOIN klines k ON k.symbol = s.symbol
            GROUP BY s.symbol, s.base_asset, s.quote_asset, s.status
            ORDER BY s.symbol
            """
        )
        return list(cur.fetchall())


def symbol_status(symbol: str) -> dict:
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT interval_name,
                   COUNT(*) AS rows_count,
                   MIN(open_time_ms) AS first_open_time,
                   MAX(open_time_ms) AS last_open_time,
                   MAX(close_time_ms) AS last_close_time
            FROM klines
            WHERE symbol=%s
            GROUP BY interval_name
            """,
            (symbol.upper(),),
        )
        rows = {row["interval_name"]: row for row in cur.fetchall()}
    return {
        "symbol": symbol.upper(),
        "intervals": [
            {
                "interval": interval,
                "rows": int((rows.get(interval) or {}).get("rows_count") or 0),
                "first_open_time": (rows.get(interval) or {}).get("first_open_time"),
                "last_open_time": (rows.get(interval) or {}).get("last_open_time"),
                "last_close_time": (rows.get(interval) or {}).get("last_close_time"),
            }
            for interval in INTERVALS
        ],
    }


def normalize_epoch_ms(value: int | str) -> int:
    timestamp = int(value)
    if timestamp >= 10**15:
        return timestamp // 1000
    return timestamp


def ms_to_db_datetime(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%d %H:%M:%S")


def csv_row_to_record(symbol: str, interval: str, row: list[str]) -> tuple:
    open_time = normalize_epoch_ms(row[0])
    if len(row) >= 13:
        open_idx = 2
        high_idx = 3
        low_idx = 4
        close_idx = 5
        volume_idx = 6
        close_time_idx = 7
        quote_idx = 9
        trades_idx = 10
        taker_base_idx = 11
        taker_quote_idx = 12
    else:
        open_idx = 1
        high_idx = 2
        low_idx = 3
        close_idx = 4
        volume_idx = 5
        close_time_idx = 6
        quote_idx = 7
        trades_idx = 8
        taker_base_idx = 9
        taker_quote_idx = 10

    close_time = normalize_epoch_ms(row[close_time_idx])
    return (
        symbol.upper(),
        interval,
        open_time,
        ms_to_db_datetime(open_time),
        float(row[open_idx]),
        float(row[high_idx]),
        float(row[low_idx]),
        float(row[close_idx]),
        float(row[volume_idx]),
        close_time,
        ms_to_db_datetime(close_time),
        float(row[quote_idx]),
        int(float(row[trades_idx])),
        float(row[taker_base_idx]),
        float(row[taker_quote_idx]),
    )


def import_csv(symbol: str, interval: str, csv_path: Path, batch_size: int = 5000) -> int:
    upsert_symbol(symbol)
    sql = """
        INSERT INTO klines (
            symbol, interval_name, open_time_ms, open_time_utc, open_price, high_price,
            low_price, close_price, volume, close_time_ms, close_time_utc,
            quote_asset_volume, number_of_trades, taker_buy_base_volume, taker_buy_quote_volume
        )
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON DUPLICATE KEY UPDATE
            open_price=VALUES(open_price),
            high_price=VALUES(high_price),
            low_price=VALUES(low_price),
            close_price=VALUES(close_price),
            volume=VALUES(volume),
            close_time_ms=VALUES(close_time_ms),
            close_time_utc=VALUES(close_time_utc),
            quote_asset_volume=VALUES(quote_asset_volume),
            number_of_trades=VALUES(number_of_trades),
            taker_buy_base_volume=VALUES(taker_buy_base_volume),
            taker_buy_quote_volume=VALUES(taker_buy_quote_volume)
    """
    total = 0
    batch: list[tuple] = []
    with csv_path.open("r", encoding="utf-8", newline="") as fh, connect() as conn:
        reader = csv.reader(fh)
        header = next(reader, None)
        if header != CSV_HEADER:
            raise RuntimeError(f"Unexpected CSV header in {csv_path}")
        with conn.cursor() as cur:
            for row in reader:
                if not row:
                    continue
                batch.append(csv_row_to_record(symbol, interval, row))
                if len(batch) >= batch_size:
                    cur.executemany(sql, batch)
                    conn.commit()
                    total += len(batch)
                    batch.clear()
            if batch:
                cur.executemany(sql, batch)
                conn.commit()
                total += len(batch)
    return total


def latest_open_time(symbol: str, interval: str) -> int | None:
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT MAX(open_time_ms) AS last_time FROM klines WHERE symbol=%s AND interval_name=%s",
            (symbol.upper(), interval),
        )
        row = cur.fetchone()
        return row["last_time"] if row and row["last_time"] is not None else None


def format_kline_rows(rows: list[dict]) -> list[dict]:
    return [
        {
            "time": row["open_time_ms"],
            "close_time": row["close_time_ms"],
            "date": datetime.fromtimestamp(row["open_time_ms"] / 1000, tz=UTC).strftime("%Y-%m-%d %H:%M"),
            "open": row["open_price"],
            "high": row["high_price"],
            "low": row["low_price"],
            "close": row["close_price"],
            "volume": row["volume"],
        }
        for row in rows
    ]


def read_klines(symbol: str, interval: str, limit: int = 1000, before: int | None = None) -> list[dict]:
    limit = max(1, min(int(limit), 5000))
    now_ms = int(datetime.now(tz=UTC).timestamp() * 1000)
    with connect() as conn, conn.cursor() as cur:
        if before:
            cur.execute(
                """
                SELECT open_time_ms, close_time_ms, open_price, high_price, low_price,
                       close_price, volume
                FROM klines
                WHERE symbol=%s AND interval_name=%s AND open_time_ms < %s AND close_time_ms <= %s
                ORDER BY open_time_ms DESC
                LIMIT %s
                """,
                (symbol.upper(), interval, int(before), now_ms, limit),
            )
        else:
            cur.execute(
                """
                SELECT open_time_ms, close_time_ms, open_price, high_price, low_price,
                       close_price, volume
                FROM klines
                WHERE symbol=%s AND interval_name=%s AND close_time_ms <= %s
                ORDER BY open_time_ms DESC
                LIMIT %s
                """,
                (symbol.upper(), interval, now_ms, limit),
            )
        rows = list(reversed(cur.fetchall()))
    return format_kline_rows(rows)


def read_klines_window(symbol: str, interval: str, center: int, limit: int = 520) -> list[dict]:
    limit = max(60, min(int(limit), 5000))
    before_limit = max(1, limit // 2)
    after_limit = max(1, limit - before_limit)
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT open_time_ms, close_time_ms, open_price, high_price, low_price,
                   close_price, volume
            FROM klines
            WHERE symbol=%s AND interval_name=%s AND open_time_ms <= %s
            ORDER BY open_time_ms DESC
            LIMIT %s
            """,
            (symbol.upper(), interval, int(center), before_limit),
        )
        before_rows = list(reversed(cur.fetchall()))
        cur.execute(
            """
            SELECT open_time_ms, close_time_ms, open_price, high_price, low_price,
                   close_price, volume
            FROM klines
            WHERE symbol=%s AND interval_name=%s AND open_time_ms > %s
            ORDER BY open_time_ms ASC
            LIMIT %s
            """,
            (symbol.upper(), interval, int(center), after_limit),
        )
        after_rows = list(cur.fetchall())
    return format_kline_rows(before_rows + after_rows)


def export_csvs(symbol: str, output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    now_ms = int(datetime.now(tz=UTC).timestamp() * 1000)
    with connect() as conn, conn.cursor() as cur:
        for interval in ("1d", "4h", "1h"):
            cur.execute(
                """
                SELECT * FROM klines
                WHERE symbol=%s AND interval_name=%s AND close_time_ms <= %s
                ORDER BY open_time_ms
                """,
                (symbol.upper(), interval, now_ms),
            )
            rows = cur.fetchall()
            path = output_dir / f"{symbol.lower()}_{interval}.csv"
            with path.open("w", encoding="utf-8", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(CSV_HEADER)
                for row in rows:
                    writer.writerow(
                        [
                            row["open_time_ms"],
                            datetime.fromtimestamp(row["open_time_ms"] / 1000, tz=UTC).isoformat(),
                            row["open_price"],
                            row["high_price"],
                            row["low_price"],
                            row["close_price"],
                            row["volume"],
                            row["close_time_ms"],
                            datetime.fromtimestamp(row["close_time_ms"] / 1000, tz=UTC).isoformat(),
                            row["quote_asset_volume"],
                            row["number_of_trades"],
                            row["taker_buy_base_volume"],
                            row["taker_buy_quote_volume"],
                        ]
                    )


def archive_url(symbol: str, interval: str, day: date) -> str:
    stamp = day.isoformat()
    return f"{ARCHIVE_URL}/{symbol.upper()}/{interval}/{symbol.upper()}-{interval}-{stamp}.zip"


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


def request_json(url: str) -> object | None:
    request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    try:
        with urlopen(request, timeout=45) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        if exc.code == 404:
            return None
        raise
    except (TimeoutError, URLError):
        return None


def day_range(start: date, end: date) -> Iterable[date]:
    current = start
    while current <= end:
        yield current
        current += timedelta(days=1)


def update_from_archive(symbol: str, intervals: Iterable[str] = INTERVALS, start_date: date | None = None) -> list[dict]:
    upsert_symbol(symbol)
    end_day = datetime.now(tz=UTC).date()
    summaries: list[dict] = []
    insert_sql = """
        INSERT INTO klines (
            symbol, interval_name, open_time_ms, open_time_utc, open_price, high_price,
            low_price, close_price, volume, close_time_ms, close_time_utc,
            quote_asset_volume, number_of_trades, taker_buy_base_volume, taker_buy_quote_volume
        )
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON DUPLICATE KEY UPDATE
            open_time_utc=VALUES(open_time_utc),
            open_price=VALUES(open_price),
            high_price=VALUES(high_price),
            low_price=VALUES(low_price),
            close_price=VALUES(close_price),
            volume=VALUES(volume),
            close_time_ms=VALUES(close_time_ms),
            close_time_utc=VALUES(close_time_utc),
            quote_asset_volume=VALUES(quote_asset_volume),
            number_of_trades=VALUES(number_of_trades),
            taker_buy_base_volume=VALUES(taker_buy_base_volume),
            taker_buy_quote_volume=VALUES(taker_buy_quote_volume)
    """
    with connect() as conn:
        for interval in intervals:
            last_ms = latest_open_time(symbol, interval)
            if start_date:
                start_day = start_date
            elif last_ms:
                start_day = datetime.fromtimestamp(last_ms / 1000, tz=UTC).date()
            else:
                start_day = date(2017, 8, 17)

            added = 0
            before_last = last_ms
            with conn.cursor() as cur:
                for current_day in day_range(start_day, end_day):
                    blob = request_bytes(archive_url(symbol, interval, current_day))
                    if blob is None:
                        continue
                    batch = [csv_row_to_record(symbol, interval, row) for row in rows_from_zip(blob)]
                    if batch:
                        cur.executemany(insert_sql, batch)
                        conn.commit()
                        added += len(batch)
                    time.sleep(0.03)
            summaries.append(
                {
                    "interval": interval,
                    "downloaded_rows": added,
                    "previous_last": before_last,
                    "last": latest_open_time(symbol, interval),
                }
            )
    return summaries


def update_from_rest(
    symbol: str,
    intervals: Iterable[str] = INTERVALS,
    start_date: date | None = None,
    max_batches: int | None = None,
) -> list[dict]:
    upsert_symbol(symbol)
    now_ms = int(datetime.now(tz=UTC).timestamp() * 1000)
    summaries: list[dict] = []
    insert_sql = """
        INSERT INTO klines (
            symbol, interval_name, open_time_ms, open_time_utc, open_price, high_price,
            low_price, close_price, volume, close_time_ms, close_time_utc,
            quote_asset_volume, number_of_trades, taker_buy_base_volume, taker_buy_quote_volume
        )
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON DUPLICATE KEY UPDATE
            open_price=VALUES(open_price),
            high_price=VALUES(high_price),
            low_price=VALUES(low_price),
            close_price=VALUES(close_price),
            volume=VALUES(volume),
            close_time_ms=VALUES(close_time_ms),
            close_time_utc=VALUES(close_time_utc),
            quote_asset_volume=VALUES(quote_asset_volume),
            number_of_trades=VALUES(number_of_trades),
            taker_buy_base_volume=VALUES(taker_buy_base_volume),
            taker_buy_quote_volume=VALUES(taker_buy_quote_volume)
    """
    with connect() as conn:
        for interval in intervals:
            if interval not in INTERVAL_MS:
                raise ValueError(f"Unsupported interval: {interval}")
            last_ms = latest_open_time(symbol, interval)
            if start_date:
                cursor_ms = int(datetime(start_date.year, start_date.month, start_date.day, tzinfo=UTC).timestamp() * 1000)
            elif last_ms is not None:
                # Re-request the last candle too, so a still-forming candle can be corrected.
                cursor_ms = max(0, last_ms)
            else:
                cursor_ms = int(datetime(2017, 8, 17, tzinfo=UTC).timestamp() * 1000)

            added = 0
            before_last = last_ms
            batches = 0
            last_error = None
            with conn.cursor() as cur:
                while cursor_ms <= now_ms:
                    query = urllib.parse.urlencode(
                        {
                            "symbol": symbol.upper(),
                            "interval": interval,
                            "startTime": cursor_ms,
                            "limit": 1000,
                        }
                    )
                    payload = None
                    for base_url in SPOT_KLINES_URLS:
                        payload = request_json(f"{base_url}?{query}")
                        if payload is not None:
                            break
                    if payload is None:
                        last_error = "Binance REST request failed"
                        break
                    if isinstance(payload, dict):
                        last_error = payload.get("msg") or json.dumps(payload, ensure_ascii=False)
                        break
                    if not payload:
                        break
                    batch = [csv_row_to_record(symbol, interval, [str(item) for item in row]) for row in payload]
                    cur.executemany(insert_sql, batch)
                    conn.commit()
                    added += len(batch)
                    batches += 1
                    next_ms = int(payload[-1][0]) + INTERVAL_MS[interval]
                    if next_ms <= cursor_ms:
                        break
                    cursor_ms = next_ms
                    if max_batches is not None and batches >= max_batches:
                        break
                    if len(payload) < 1000:
                        break
                    time.sleep(0.08)
            summaries.append(
                {
                    "interval": interval,
                    "downloaded_rows": added,
                    "previous_last": before_last,
                    "last": latest_open_time(symbol, interval),
                    "error": last_error,
                }
            )
    return summaries


def save_backtest(symbol: str, params: dict, metrics: dict, latest_signal: dict, trades: list[dict]) -> int:
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO backtest_runs (symbol, strategy_version, params_json, metrics_json, latest_signal_json)
            VALUES (%s, 'v3_composite_trend', %s, %s, %s)
            """,
            (
                symbol.upper(),
                json.dumps(params, ensure_ascii=False),
                json.dumps(metrics, ensure_ascii=False),
                json.dumps(latest_signal, ensure_ascii=False),
            ),
        )
        run_id = cur.lastrowid
        trade_rows = [
            (
                run_id,
                symbol.upper(),
                t["side"],
                t["prediction"],
                t["entry_time"],
                t["entry_price"],
                t["stop"],
                t["final_stop"],
                t["tp1"],
                t["tp2"],
                t["exit_time"],
                t["exit_price"],
                t["score"],
                t["range_score"],
                t["pnl_cash"],
                t["pnl_pct"],
                t["r"],
                t["reason"],
                t["setup"],
            )
            for t in trades
        ]
        if trade_rows:
            cur.executemany(
                """
                INSERT INTO backtest_trades (
                    run_id, symbol, side, prediction, entry_time_ms, entry_price,
                    stop_price, final_stop_price, tp1_price, tp2_price,
                    exit_time_ms, exit_price, score, range_score, pnl_cash, pnl_pct,
                    r_multiple, reason, setup
                )
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """,
                trade_rows,
            )
        conn.commit()
        return int(run_id)


def save_notification_settings(config: dict) -> None:
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO notification_settings (id, config_json)
            VALUES (1, %s)
            ON DUPLICATE KEY UPDATE config_json=VALUES(config_json)
            """,
            (json.dumps(config, ensure_ascii=False),),
        )
        conn.commit()


def load_notification_settings() -> dict:
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT config_json FROM notification_settings WHERE id=1")
        row = cur.fetchone()
        if not row:
            return {}
        value = row["config_json"]
        return value if isinstance(value, dict) else json.loads(value)
