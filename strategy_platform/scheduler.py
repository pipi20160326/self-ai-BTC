from __future__ import annotations

import os
import time
from datetime import datetime

import app_server
import db


def env_list(name: str, default: str) -> list[str]:
    value = os.environ.get(name, default)
    return [item.strip().upper() for item in value.split(",") if item.strip()]


def active_symbols() -> list[str]:
    configured = env_list("STRATEGY_SYMBOLS", "")
    if configured:
        return configured
    return [row["symbol"] for row in db.list_symbols() if row["status"] == "active"]


def run_once() -> None:
    intervals = [item.lower() for item in env_list("STRATEGY_INTERVALS", ",".join(db.INTERVALS))]
    for symbol in active_symbols():
        print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] sync {symbol} {','.join(intervals)}", flush=True)
        summaries = db.update_from_rest(symbol, intervals)
        print(f"[{symbol}] update: {summaries}", flush=True)
        try:
            result = app_server.run_backtest(symbol, {})
            alert = app_server.maybe_send_alert(symbol, result["latest"])
            trend_alert = app_server.maybe_send_trend_transition(symbol, result["trend_transition"])
            print(f"[{symbol}] latest={result['latest']} alert={alert} trend_alert={trend_alert}", flush=True)
        except Exception as exc:
            print(f"[{symbol}] signal check failed: {exc}", flush=True)


def main() -> int:
    db.init_db()
    every_minutes = max(1, int(os.environ.get("STRATEGY_UPDATE_MINUTES", "60")))
    while True:
        try:
            run_once()
        except Exception as exc:
            print(f"[scheduler] failed: {exc}", flush=True)
        time.sleep(every_minutes * 60)


if __name__ == "__main__":
    raise SystemExit(main())
