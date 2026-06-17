"""
Binance K线数据下载器
- 支持 1h / 4h / 1d 三个周期
- 自动分页获取历史数据（每次1000条）
- 保存为 CSV 文件
"""
import os, time, requests, pandas as pd
from datetime import datetime, timezone
from config import BASE_URL, SYMBOL, INTERVALS, BACKTEST_START, BACKTEST_END, DATA_DIR


def fetch_klines(symbol: str, interval: str, start_str: str, end_str: str) -> list:
    """分页获取K线数据"""
    # 转换时间戳
    start_ms = int(datetime.strptime(start_str, "%Y-%m-%d").replace(
        tzinfo=timezone.utc).timestamp() * 1000)
    end_ms = int(datetime.strptime(end_str, "%Y-%m-%d").replace(
        tzinfo=timezone.utc).timestamp() * 1000)

    all_data = []
    cursor = start_ms
    page = 0

    while cursor <= end_ms:
        resp = requests.get(f"{BASE_URL}/klines", params={
            "symbol": symbol,
            "interval": interval,
            "startTime": cursor,
            "endTime": end_ms,
            "limit": 1000,
        }, timeout=30)
        resp.raise_for_status()
        data = resp.json()

        if not data:
            break

        all_data.extend(data)
        page += 1

        # 下一页从最后一条的收盘时间开始
        cursor = data[-1][0] + 1

        # 如果返回数据少于1000条，说明到头了
        if len(data) < 1000:
            break

        # 防封禁
        time.sleep(0.3)

    print(f"  [{interval}] 获取 {page} 页，共 {len(all_data)} 条K线")
    return all_data


def parse_klines(raw: list) -> pd.DataFrame:
    """将原始数据转为 DataFrame"""
    df = pd.DataFrame(raw, columns=[
        "open_time", "open", "high", "low", "close", "volume",
        "close_time", "quote_volume", "trades",
        "taker_buy_base", "taker_buy_quote", "ignore"
    ])
    # 类型转换
    for col in ["open", "high", "low", "close", "volume", "quote_volume", "trades",
                "taker_buy_base", "taker_buy_quote"]:
        df[col] = df[col].astype(float)

    # 时间转换
    df["datetime"] = pd.to_datetime(df["open_time"], unit="ms")
    df["close_datetime"] = pd.to_datetime(df["close_time"], unit="ms")

    return df


def download_all():
    """下载所有周期的数据"""
    os.makedirs(DATA_DIR, exist_ok=True)

    for interval in INTERVALS:
        print(f"\n{'='*60}")
        print(f"下载 {SYMBOL} {interval} K线数据")
        print(f"{'='*60}")

        out_path = os.path.join(DATA_DIR, f"{SYMBOL}_{interval}.csv")

        # 如果已有数据且文件非空，检查是否覆盖
        if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
            existing = pd.read_csv(out_path)
            print(f"  本地已有 {len(existing)} 条，跳过下载（如需重新下载请删除文件）")
            continue

        raw = fetch_klines(SYMBOL, interval, BACKTEST_START, BACKTEST_END)

        if not raw:
            print(f"  ⚠ 未获取到数据")
            continue

        df = parse_klines(raw)
        df.to_csv(out_path, index=False)
        print(f"  ✅ 保存到 {out_path}")

    print(f"\n{'='*60}")
    print("下载完成！")
    print(f"{'='*60}")


def show_summary():
    """打印数据摘要"""
    for interval in INTERVALS:
        path = os.path.join(DATA_DIR, f"{SYMBOL}_{interval}.csv")
        if not os.path.exists(path):
            continue
        df = pd.read_csv(path, parse_dates=["datetime", "close_datetime"])
        print(f"\n{interval}: {len(df)} 条 | {df['datetime'].iloc[0].strftime('%Y-%m-%d')} → {df['datetime'].iloc[-1].strftime('%Y-%m-%d')}")
        print(f"  价格范围: ${df['low'].min():,.2f} ~ ${df['high'].max():,.2f}")
        print(f"  最新收盘: ${df['close'].iloc[-1]:,.2f}")


if __name__ == "__main__":
    download_all()
    show_summary()
