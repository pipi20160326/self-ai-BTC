from __future__ import annotations

from pathlib import Path

from db import INTERVALS, import_csv, init_db, upsert_symbol


ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "binance_btc_data"


def main() -> int:
    symbol = "BTCUSDT"
    init_db()
    upsert_symbol(symbol)
    for interval in INTERVALS:
        path = DATA_DIR / f"{symbol.lower()}_{interval}.csv"
        if not path.exists():
            print(f"skip missing {path}")
            continue
        rows = import_csv(symbol, interval, path)
        print(f"imported {symbol} {interval}: {rows} rows")
    print("database ready: crypto_strategy")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
