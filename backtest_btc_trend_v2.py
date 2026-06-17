#!/usr/bin/env python3
from __future__ import annotations

import argparse
import bisect
import csv
import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path


DATA_DIR = Path("binance_btc_data")
OUT_DIR = Path("backtest_reports")


@dataclass
class Position:
    entry_time: int
    entry_signal_time: int
    entry_price: float
    entry_daily_close: float
    qty: float
    gross_invested: float
    entry_fee: float
    entry_reason: str
    entry_index: int


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="BTC trend strategy V2: daily MA20/60/120 + Vegas filter with 15m execution."
    )
    parser.add_argument("--data-dir", default=str(DATA_DIR))
    parser.add_argument("--out-dir", default=str(OUT_DIR))
    parser.add_argument("--initial-cash", type=float, default=100_000)
    parser.add_argument("--position-fraction", type=float, default=1.0)
    parser.add_argument("--fee-rate", type=float, default=0.0004)
    parser.add_argument("--slippage-rate", type=float, default=0.0002)
    parser.add_argument("--ma-slope-days", type=int, default=5)
    parser.add_argument("--cooldown-days", type=int, default=3)
    return parser.parse_args()


def read_candles(path: Path) -> list[dict]:
    rows: list[dict] = []
    with path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            rows.append(
                {
                    "open_time": int(row["open_time_ms"]),
                    "close_time": int(row["close_time_ms"]),
                    "open": float(row["open"]),
                    "high": float(row["high"]),
                    "low": float(row["low"]),
                    "close": float(row["close"]),
                    "volume": float(row["volume"]),
                }
            )
    return rows


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%d %H:%M")


def day(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%d")


def add_ma(rows: list[dict], period: int, target: str) -> None:
    total = 0.0
    for i, row in enumerate(rows):
        total += row["close"]
        if i >= period:
            total -= rows[i - period]["close"]
        row[target] = total / period if i >= period - 1 else None


def add_atr(rows: list[dict], period: int, target: str) -> None:
    total = 0.0
    trs: list[float] = []
    for i, row in enumerate(rows):
        prev_close = rows[i - 1]["close"] if i else row["close"]
        tr = max(
            row["high"] - row["low"],
            abs(row["high"] - prev_close),
            abs(row["low"] - prev_close),
        )
        trs.append(tr)
        total += tr
        if i >= period:
            total -= trs[i - period]
        row[target] = total / period if i >= period - 1 else None


def build_daily_features(rows: list[dict], slope_days: int) -> None:
    for period in (20, 55, 60, 78, 120):
        add_ma(rows, period, f"ma{period}")
    add_atr(rows, 14, "atr14")

    raw_trends: list[int] = []
    confirmed = 0
    for i, row in enumerate(rows):
        if row["ma20"] is None or row["ma60"] is None:
            raw = 0
        elif row["ma20"] > row["ma60"]:
            raw = 1
        elif row["ma20"] < row["ma60"]:
            raw = -1
        else:
            raw = 0
        raw_trends.append(raw)

        if i >= 2 and raw_trends[i] == raw_trends[i - 1] == raw_trends[i - 2]:
            confirmed = raw
        row["confirmed_trend"] = confirmed

        has_all = all(row.get(f"ma{p}") is not None for p in (20, 55, 60, 78, 120))
        ma20_rising = bool(
            has_all
            and i >= slope_days
            and rows[i - slope_days]["ma20"] is not None
            and row["ma20"] > rows[i - slope_days]["ma20"]
        )
        ma20_falling = bool(
            has_all
            and i >= slope_days
            and rows[i - slope_days]["ma20"] is not None
            and row["ma20"] < rows[i - slope_days]["ma20"]
        )

        row["ma_stack_bull"] = bool(has_all and row["ma20"] > row["ma60"] > row["ma120"])
        row["ma_stack_bear"] = bool(has_all and row["ma20"] < row["ma60"] < row["ma120"])
        row["vegas_bull"] = bool(has_all and row["close"] > row["ma55"] and row["close"] > row["ma78"])
        row["vegas_bear"] = bool(has_all and row["close"] < row["ma55"] and row["close"] < row["ma78"])
        row["trend_up"] = bool(row["ma_stack_bull"] and row["vegas_bull"] and ma20_rising)
        row["trend_down"] = bool(row["ma_stack_bear"] and row["vegas_bear"] and ma20_falling)

        if row["trend_up"]:
            row["trend_state"] = "up"
            row["trend_label"] = "上升趋势"
            row["trend_color"] = "#ef4444"
        elif row["trend_down"]:
            row["trend_state"] = "down"
            row["trend_label"] = "下跌趋势"
            row["trend_color"] = "#22c55e"
        else:
            row["trend_state"] = "range"
            row["trend_label"] = "震荡/过渡"
            row["trend_color"] = "#94a3b8"


def next_15m_bar(m15: list[dict], open_times: list[int], after_time: int) -> dict | None:
    idx = bisect.bisect_left(open_times, after_time)
    if idx >= len(m15):
        return None
    return m15[idx]


def mark_equity(cash: float, position: Position | None, price: float) -> float:
    if position is None:
        return cash
    return cash + position.qty * price


def max_drawdown(equity_curve: list[tuple[int, float]]) -> tuple[float, int | None, int | None]:
    if not equity_curve:
        return 0.0, None, None
    peak = equity_curve[0][1]
    peak_time = equity_curve[0][0]
    worst = 0.0
    worst_peak_time = peak_time
    worst_time = peak_time
    for t, value in equity_curve:
        if value > peak:
            peak = value
            peak_time = t
        if peak > 0:
            dd = value / peak - 1
            if dd < worst:
                worst = dd
                worst_peak_time = peak_time
                worst_time = t
    return worst, worst_peak_time, worst_time


def close_position(
    position: Position,
    exit_bar: dict,
    exit_signal_time: int,
    exit_reason: str,
    cash: float,
    fee_rate: float,
    slippage_rate: float,
    trades: list[dict],
) -> float:
    exit_price = exit_bar["open"] * (1 - slippage_rate)
    proceeds = position.qty * exit_price
    exit_fee = proceeds * fee_rate
    cash += proceeds - exit_fee
    pnl_cash = proceeds - exit_fee - position.gross_invested
    pnl_pct = pnl_cash / position.gross_invested if position.gross_invested else 0.0
    trades.append(
        {
            "entry_time": position.entry_time,
            "entry_signal_time": position.entry_signal_time,
            "entry_price": position.entry_price,
            "entry_daily_close": position.entry_daily_close,
            "exit_time": exit_bar["open_time"],
            "exit_signal_time": exit_signal_time,
            "exit_price": exit_price,
            "pnl_cash": pnl_cash,
            "pnl_pct": pnl_pct,
            "days_held": max(1, round((exit_bar["open_time"] - position.entry_time) / 86_400_000)),
            "reason": exit_reason,
            "entry_reason": position.entry_reason,
            "fees": position.entry_fee + exit_fee,
        }
    )
    return cash


def run_backtest(args: argparse.Namespace) -> dict:
    data_dir = Path(args.data_dir)
    d1 = read_candles(data_dir / "btcusdt_1d.csv")
    m15 = read_candles(data_dir / "btcusdt_15m.csv")
    build_daily_features(d1, args.ma_slope_days)

    m15_open_times = [row["open_time"] for row in m15]
    cash = args.initial_cash
    position: Position | None = None
    live_position_at_end = False
    trades: list[dict] = []
    equity_curve: list[tuple[int, float]] = []
    last_exit_index = -10_000
    valid_start_index = next((i for i, row in enumerate(d1) if row["ma120"] is not None), 0)

    for i, row in enumerate(d1):
        equity_curve.append((row["close_time"], mark_equity(cash, position, row["close"])))
        if i < valid_start_index:
            continue

        exec_bar = next_15m_bar(m15, m15_open_times, row["close_time"] + 1)
        if exec_bar is None:
            continue

        if position is not None:
            if row["ma20"] is not None and row["close"] < row["ma20"]:
                cash = close_position(
                    position,
                    exec_bar,
                    row["close_time"],
                    "跌破日线 MA20",
                    cash,
                    args.fee_rate,
                    args.slippage_rate,
                    trades,
                )
                position = None
                last_exit_index = i
            continue

        can_enter = row["trend_up"] and i - last_exit_index >= args.cooldown_days
        if can_enter:
            entry_price = exec_bar["open"] * (1 + args.slippage_rate)
            gross_invested = cash * max(0.0, min(1.0, args.position_fraction))
            entry_fee = gross_invested * args.fee_rate
            qty = (gross_invested - entry_fee) / entry_price if entry_price > 0 else 0.0
            if qty > 0:
                cash -= gross_invested
                position = Position(
                    entry_time=exec_bar["open_time"],
                    entry_signal_time=row["close_time"],
                    entry_price=entry_price,
                    entry_daily_close=row["close"],
                    qty=qty,
                    gross_invested=gross_invested,
                    entry_fee=entry_fee,
                    entry_reason="日线 MA20/60/120 多头排列 + Vegas 上方 + MA20 上行",
                    entry_index=i,
                )

    if position is not None:
        live_position_at_end = True
        last_bar = m15[-1]
        synthetic_exit = {"open": last_bar["close"], "open_time": last_bar["close_time"]}
        cash = close_position(
            position,
            synthetic_exit,
            d1[-1]["close_time"],
            "数据结束仍持仓，按最后价格估值",
            cash,
            args.fee_rate,
            args.slippage_rate,
            trades,
        )
        equity_curve.append((last_bar["close_time"], cash))

    return {
        "args": vars(args),
        "d1": d1,
        "m15": m15,
        "trades": trades,
        "equity_curve": equity_curve,
        "final_cash": cash,
        "valid_start_index": valid_start_index,
        "live_position_at_end": live_position_at_end,
    }


def pct(value: float) -> str:
    return f"{value * 100:.2f}%"


def money(value: float) -> str:
    return f"${value:,.2f}"


def compute_buy_hold(d1: list[dict], valid_start_index: int, initial_cash: float) -> dict:
    start = d1[valid_start_index]["close"]
    end = d1[-1]["close"]
    curve: list[tuple[int, float]] = []
    for row in d1[valid_start_index:]:
        curve.append((row["close_time"], initial_cash * row["close"] / start))
    dd, _, _ = max_drawdown(curve)
    return {"return": end / start - 1, "max_drawdown": dd, "start_price": start, "end_price": end}


def compute_metrics(result: dict) -> dict:
    args = result["args"]
    trades = result["trades"]
    equity = result["equity_curve"]
    end_equity = equity[-1][1] if equity else args["initial_cash"]
    total_return = end_equity / args["initial_cash"] - 1
    start_time = equity[0][0] if equity else None
    end_time = equity[-1][0] if equity else None
    years = (end_time - start_time) / 1000 / 86_400 / 365.25 if start_time and end_time and end_time > start_time else 0
    cagr = (end_equity / args["initial_cash"]) ** (1 / years) - 1 if years > 0 and end_equity > 0 else 0.0
    dd, dd_peak, dd_trough = max_drawdown(equity)
    wins = [trade for trade in trades if trade["pnl_cash"] > 0]
    losses = [trade for trade in trades if trade["pnl_cash"] <= 0]
    gross_win = sum(trade["pnl_cash"] for trade in wins)
    gross_loss = abs(sum(trade["pnl_cash"] for trade in losses))
    exposure_days = sum(trade["days_held"] for trade in trades)
    total_days = max(1, round((result["d1"][-1]["close_time"] - result["d1"][result["valid_start_index"]]["close_time"]) / 86_400_000))
    buy_hold = compute_buy_hold(result["d1"], result["valid_start_index"], args["initial_cash"])
    return {
        "start_equity": args["initial_cash"],
        "end_equity": end_equity,
        "total_return": total_return,
        "cagr": cagr,
        "max_drawdown": dd,
        "drawdown_peak_time": dd_peak,
        "drawdown_trough_time": dd_trough,
        "trade_count": len(trades),
        "win_rate": len(wins) / len(trades) if trades else 0.0,
        "profit_factor": gross_win / gross_loss if gross_loss else 999.0 if gross_win > 0 else 0.0,
        "avg_trade_pct": sum(trade["pnl_pct"] for trade in trades) / len(trades) if trades else 0.0,
        "avg_hold_days": sum(trade["days_held"] for trade in trades) / len(trades) if trades else 0.0,
        "best_trade_pct": max((trade["pnl_pct"] for trade in trades), default=0.0),
        "worst_trade_pct": min((trade["pnl_pct"] for trade in trades), default=0.0),
        "return_drawdown": total_return / abs(dd) if dd else 0.0,
        "exposure": exposure_days / total_days,
        "buy_hold_return": buy_hold["return"],
        "buy_hold_max_drawdown": buy_hold["max_drawdown"],
    }


def current_action(result: dict) -> dict:
    latest = result["d1"][-1]
    if result["live_position_at_end"]:
        return {
            "label": "持有多单",
            "class": "long",
            "text": "趋势仓仍在场内；只要日线没有跌破 MA20，V2 继续持有。",
        }
    if latest["trend_up"]:
        return {
            "label": "等待买入",
            "class": "long",
            "text": "日线趋势仍偏多，但当前没有持仓；下一步等 15m 执行层给到确认价。",
        }
    if latest["trend_down"]:
        return {
            "label": "卖出/观望",
            "class": "short",
            "text": "日线处在下跌趋势；多头策略空仓，后续做空版可以在这里接入。",
        }
    return {
        "label": "震荡观望",
        "class": "range",
        "text": "均线结构没有形成清晰方向；V2 不开新仓，避免震荡磨损。",
    }


def build_chart_data(d1: list[dict], trades: list[dict]) -> list[dict]:
    entry_by_day: dict[str, list[dict]] = {}
    exit_by_day: dict[str, list[dict]] = {}
    for trade in trades:
        entry_by_day.setdefault(day(trade["entry_time"]), []).append(trade)
        exit_by_day.setdefault(day(trade["exit_time"]), []).append(trade)

    chart_data: list[dict] = []
    for idx, row in enumerate(d1):
        date_key = day(row["open_time"])
        chart_data.append(
            {
                "idx": idx,
                "date": date_key,
                "time": row["close_time"],
                "o": round(row["open"], 2),
                "h": round(row["high"], 2),
                "l": round(row["low"], 2),
                "c": round(row["close"], 2),
                "ma20": round(row["ma20"], 2) if row["ma20"] is not None else None,
                "ma55": round(row["ma55"], 2) if row["ma55"] is not None else None,
                "ma60": round(row["ma60"], 2) if row["ma60"] is not None else None,
                "ma78": round(row["ma78"], 2) if row["ma78"] is not None else None,
                "ma120": round(row["ma120"], 2) if row["ma120"] is not None else None,
                "trend": row["trend_state"],
                "trendLabel": row["trend_label"],
                "trendColor": row["trend_color"],
                "buy": [
                    {"price": round(t["entry_price"], 2), "time": iso(t["entry_time"])}
                    for t in entry_by_day.get(date_key, [])
                ],
                "sell": [
                    {"price": round(t["exit_price"], 2), "time": iso(t["exit_time"])}
                    for t in exit_by_day.get(date_key, [])
                ],
            }
        )
    return chart_data


def write_trades_csv(trades: list[dict], path: Path) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=[
                "entry_time_utc",
                "entry_signal_utc",
                "entry_price",
                "exit_time_utc",
                "exit_signal_utc",
                "exit_price",
                "pnl_cash",
                "pnl_pct",
                "days_held",
                "reason",
                "entry_reason",
                "fees",
            ],
        )
        writer.writeheader()
        for trade in trades:
            writer.writerow(
                {
                    "entry_time_utc": iso(trade["entry_time"]),
                    "entry_signal_utc": iso(trade["entry_signal_time"]),
                    "entry_price": f"{trade['entry_price']:.8f}",
                    "exit_time_utc": iso(trade["exit_time"]),
                    "exit_signal_utc": iso(trade["exit_signal_time"]),
                    "exit_price": f"{trade['exit_price']:.8f}",
                    "pnl_cash": f"{trade['pnl_cash']:.8f}",
                    "pnl_pct": f"{trade['pnl_pct']:.8f}",
                    "days_held": trade["days_held"],
                    "reason": trade["reason"],
                    "entry_reason": trade["entry_reason"],
                    "fees": f"{trade['fees']:.8f}",
                }
            )


def generate_html(result: dict, metrics: dict, chart_data: list[dict], out_path: Path) -> None:
    action = current_action(result)
    latest = result["d1"][-1]
    trades = result["trades"]
    rows = []
    for trade in trades[-120:]:
        cls = "win" if trade["pnl_cash"] > 0 else "loss"
        rows.append(
            f"""
            <tr class="{cls}">
              <td>{iso(trade['entry_time'])}</td>
              <td>${trade['entry_price']:,.2f}</td>
              <td>{iso(trade['exit_time'])}</td>
              <td>${trade['exit_price']:,.2f}</td>
              <td>{trade['days_held']} 天</td>
              <td>{trade['reason']}</td>
              <td>{pct(trade['pnl_pct'])}</td>
              <td>{money(trade['pnl_cash'])}</td>
            </tr>
            """
        )

    signal_items = []
    for trade in trades[-80:]:
        signal_items.append(f'<span class="sig buy">BUY ${trade["entry_price"]:,.0f} {day(trade["entry_time"])}</span>')
        signal_items.append(f'<span class="sig sell">SELL ${trade["exit_price"]:,.0f} {day(trade["exit_time"])}</span>')

    payload = {
        "metrics": metrics,
        "latest": {
            "date": day(latest["close_time"]),
            "close": latest["close"],
            "trend": latest["trend_label"],
            "action": action["label"],
        },
        "args": result["args"],
    }
    chart_json = json.dumps(chart_data, ensure_ascii=False, separators=(",", ":"))
    payload_json = json.dumps(payload, ensure_ascii=False)

    out_path.write_text(
        f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>BTC 趋势策略 V2 回测报告</title>
<style>
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
body {{
  background: #0b111b;
  color: #dbeafe;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif;
  line-height: 1.55;
}}
.container {{ max-width: 1540px; margin: 0 auto; padding: 16px; }}
h1 {{ text-align: center; color: #93c5fd; font-size: 25px; margin: 10px 0 6px; letter-spacing: 0; }}
.subtitle {{ text-align: center; color: #94a3b8; font-size: 13px; margin-bottom: 14px; }}
.decision {{
  display: grid; grid-template-columns: 220px 1fr 260px; gap: 12px;
  background: linear-gradient(135deg, #111827, #182236);
  border: 1px solid #334155; border-radius: 8px; padding: 14px; margin: 14px 0;
}}
.badge {{
  display: flex; align-items: center; justify-content: center; border-radius: 6px;
  font-size: 28px; font-weight: 800; min-height: 84px;
}}
.badge.long {{ color: #fecaca; background: #451a1a; border: 1px solid #991b1b; }}
.badge.short {{ color: #bbf7d0; background: #052e1a; border: 1px solid #166534; }}
.badge.range {{ color: #fde68a; background: #422006; border: 1px solid #92400e; }}
.decision h2 {{ color: #bfdbfe; font-size: 17px; margin-bottom: 5px; }}
.decision p {{ color: #cbd5e1; font-size: 13px; }}
.mini {{ display: grid; gap: 6px; color: #cbd5e1; font-size: 13px; }}
.stats {{ display: grid; grid-template-columns: repeat(8, 1fr); gap: 10px; margin: 14px 0; }}
.stat {{ background: #172033; border: 1px solid #334155; border-radius: 8px; padding: 12px; min-height: 78px; }}
.stat .val {{ color: #60a5fa; font-size: 20px; font-weight: 800; white-space: nowrap; }}
.stat .val.green {{ color: #22c55e; }}
.stat .val.red {{ color: #ef4444; }}
.stat .lbl {{ color: #94a3b8; font-size: 11px; margin-top: 4px; }}
.chart-wrap {{ background: #172033; border: 1px solid #334155; border-radius: 10px; padding: 14px; margin: 14px 0; overflow: hidden; }}
.chart-header {{ display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 10px; }}
.chart-title {{ color: #bfdbfe; font-size: 16px; font-weight: 700; }}
.controls {{ display: flex; gap: 6px; flex-wrap: wrap; }}
button {{ background: #263348; color: #e2e8f0; border: 1px solid #475569; border-radius: 5px; padding: 5px 12px; cursor: pointer; font-size: 12px; }}
button:hover, button.active {{ background: #2563eb; border-color: #60a5fa; }}
.legend {{ display: flex; gap: 14px; flex-wrap: wrap; color: #cbd5e1; font-size: 12px; margin-bottom: 10px; }}
.legend span {{ display: inline-flex; align-items: center; gap: 5px; }}
.line {{ width: 18px; height: 3px; border-radius: 2px; display: inline-block; }}
.dot {{ width: 10px; height: 10px; border-radius: 50%; display: inline-block; }}
.chart-area {{ position: relative; overflow: hidden; border-radius: 7px; background: #0f172a; cursor: grab; }}
.chart-area:active {{ cursor: grabbing; }}
#chartCanvas {{ display: block; width: 100%; }}
.signals {{ background: #172033; border: 1px solid #334155; border-radius: 8px; padding: 12px; margin: 14px 0; max-height: 155px; overflow: auto; }}
.sig {{ display: inline-block; margin: 0 8px 7px 0; font-size: 12px; font-weight: 700; }}
.sig.buy {{ color: #f87171; }}
.sig.sell {{ color: #4ade80; }}
.table-wrap {{ background: #172033; border: 1px solid #334155; border-radius: 10px; padding: 14px; margin: 14px 0; max-height: 620px; overflow: auto; }}
.table-title {{ color: #bfdbfe; font-weight: 700; margin-bottom: 8px; }}
table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
th {{ background: #0f172a; color: #93c5fd; padding: 9px 7px; position: sticky; top: 0; text-align: left; border-bottom: 1px solid #334155; }}
td {{ padding: 8px 7px; border-bottom: 1px solid #233044; color: #dbeafe; }}
tr.win td:nth-last-child(-n+2) {{ color: #4ade80; font-weight: 700; }}
tr.loss td:nth-last-child(-n+2) {{ color: #f87171; font-weight: 700; }}
.note {{ color: #cbd5e1; background: #101827; border-left: 4px solid #d97706; padding: 12px 14px; margin: 14px 0; border-radius: 6px; font-size: 13px; }}
footer {{ text-align: center; color: #64748b; margin: 24px 0 10px; font-size: 11px; }}
@media (max-width: 980px) {{
  .stats {{ grid-template-columns: repeat(2, 1fr); }}
  .decision {{ grid-template-columns: 1fr; }}
  .badge {{ min-height: 68px; font-size: 24px; }}
  h1 {{ font-size: 20px; }}
  table {{ font-size: 11px; }}
}}
</style>
</head>
<body>
<div class="container">
  <h1>BTC/USDT 趋势策略 V2 回测报告</h1>
  <p class="subtitle">MA20/60/120 + Vegas MA55/78 趋势过滤，日线发信号，下一根 15m 开盘执行。数据范围：{day(result['d1'][0]['open_time'])} ~ {day(result['d1'][-1]['open_time'])}</p>

  <section class="decision">
    <div class="badge {action['class']}">{action['label']}</div>
    <div>
      <h2>当前趋势判断：{latest['trend_label']}</h2>
      <p>{action['text']}</p>
      <p>最新日线收盘：${latest['close']:,.2f}，MA20：${latest['ma20']:,.2f}，MA60：${latest['ma60']:,.2f}，MA120：${latest['ma120']:,.2f}。</p>
    </div>
    <div class="mini">
      <div>趋势线：MA20 与 MA60 的确认方向</div>
      <div>买入区：多头排列 + Vegas 上方 + MA20 上行</div>
      <div>卖出线：日线收盘跌破 MA20</div>
    </div>
  </section>

  <section class="stats">
    <div class="stat"><div class="val">{money(metrics['end_equity'])}</div><div class="lbl">最终权益</div></div>
    <div class="stat"><div class="val {'green' if metrics['total_return'] >= 0 else 'red'}">{pct(metrics['total_return'])}</div><div class="lbl">总收益</div></div>
    <div class="stat"><div class="val {'green' if metrics['cagr'] >= 0 else 'red'}">{pct(metrics['cagr'])}</div><div class="lbl">年化收益</div></div>
    <div class="stat"><div class="val red">{pct(metrics['max_drawdown'])}</div><div class="lbl">最大回撤</div></div>
    <div class="stat"><div class="val">{metrics['trade_count']}</div><div class="lbl">交易次数</div></div>
    <div class="stat"><div class="val">{pct(metrics['win_rate'])}</div><div class="lbl">胜率</div></div>
    <div class="stat"><div class="val">{metrics['profit_factor']:.2f}</div><div class="lbl">利润因子</div></div>
    <div class="stat"><div class="val">{pct(metrics['exposure'])}</div><div class="lbl">持仓时间占比</div></div>
  </section>

  <div class="chart-wrap">
    <div class="chart-header">
      <div class="chart-title">日线蜡烛图 + 趋势线 + 买卖点</div>
      <div class="controls">
        <button onclick="setRange('all')" class="active">全部</button>
        <button onclick="setRange(1095)">3年</button>
        <button onclick="setRange(365)">1年</button>
        <button onclick="setRange(180)">半年</button>
        <button onclick="setRange(90)">3月</button>
        <button onclick="toggleMA()">均线</button>
        <button onclick="toggleTrend()">趋势线</button>
        <button onclick="resetZoom()">重置</button>
      </div>
    </div>
    <div class="legend">
      <span><i class="line" style="background:#ef4444"></i>上升趋势线</span>
      <span><i class="line" style="background:#22c55e"></i>下跌趋势线</span>
      <span><i class="line" style="background:#94a3b8"></i>震荡/过渡</span>
      <span><i class="line" style="background:#f97316"></i>MA20</span>
      <span><i class="line" style="background:#a855f7"></i>MA55</span>
      <span><i class="line" style="background:#06b6d4"></i>MA60</span>
      <span><i class="line" style="background:#22c55e"></i>MA78</span>
      <span><i class="line" style="background:#ef4444"></i>MA120</span>
      <span><i class="dot" style="background:#ef4444"></i>BUY</span>
      <span><i class="dot" style="background:#22c55e"></i>SELL</span>
    </div>
    <div class="chart-area" id="chartArea"><canvas id="chartCanvas"></canvas></div>
  </div>

  <div class="signals">{''.join(signal_items) if signal_items else '本次回测没有交易信号。'}</div>

  <div class="note">
    本版目标是减少 V1 的 15m 震荡磨损：日线趋势决定是否允许持仓，15m 只负责成交价。手续费 {result['args']['fee_rate']:.4%}，滑点 {result['args']['slippage_rate']:.4%}，仓位比例 {result['args']['position_fraction']:.0%}。同起点买入持有收益 {pct(metrics['buy_hold_return'])}，买入持有最大回撤 {pct(metrics['buy_hold_max_drawdown'])}。
  </div>

  <div class="table-wrap">
    <div class="table-title">交易明细，最近 120 笔</div>
    <table>
      <thead><tr><th>买入时间</th><th>买入价</th><th>卖出时间</th><th>卖出价</th><th>持仓</th><th>卖出原因</th><th>收益率</th><th>盈亏</th></tr></thead>
      <tbody>{''.join(rows)}</tbody>
    </table>
  </div>

  <script type="application/json" id="reportPayload">{payload_json}</script>
  <footer>V2: daily trend core, 15m execution, no parameter optimization. Generated {datetime.now(tz=UTC).strftime('%Y-%m-%d %H:%M UTC')}</footer>
</div>

<script>
const DATA = {chart_json};
const canvas = document.getElementById('chartCanvas');
const ctx = canvas.getContext('2d');
const area = document.getElementById('chartArea');
const PAD = {{ top: 22, right: 86, bottom: 38, left: 68 }};
let viewStart = 0;
let viewEnd = DATA.length;
let showMA = true;
let showTrend = true;
let dragging = false;
let dragX = 0;
let dragStart = 0;

function resize() {{
  const w = area.clientWidth;
  const h = Math.max(500, Math.min(720, window.innerHeight * 0.58));
  const ratio = window.devicePixelRatio || 1;
  canvas.width = w * ratio;
  canvas.height = h * ratio;
  canvas.style.width = w + 'px';
  canvas.style.height = h + 'px';
  ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
  canvas._w = w;
  canvas._h = h;
}}

function visible() {{ return DATA.slice(viewStart, viewEnd); }}
function fmtPrice(v) {{ return '$' + Math.round(v).toLocaleString(); }}

function drawLine(vis, key, color, scaleX, scaleY) {{
  ctx.strokeStyle = color;
  ctx.lineWidth = 1.2;
  ctx.globalAlpha = 0.82;
  ctx.beginPath();
  let started = false;
  vis.forEach((d, i) => {{
    if (d[key] === null) return;
    const x = scaleX(i);
    const y = scaleY(d[key]);
    if (!started) {{ ctx.moveTo(x, y); started = true; }}
    else ctx.lineTo(x, y);
  }});
  ctx.stroke();
  ctx.globalAlpha = 1;
}}

function draw() {{
  const W = canvas._w, H = canvas._h;
  const vis = visible();
  if (!vis.length) return;
  const plotW = W - PAD.left - PAD.right;
  const plotH = H - PAD.top - PAD.bottom;
  const candleW = plotW / vis.length;
  const bodyW = Math.max(1, Math.min(11, candleW * 0.65));
  let minP = Infinity, maxP = -Infinity;
  vis.forEach(d => {{
    minP = Math.min(minP, d.l);
    maxP = Math.max(maxP, d.h);
    if (showMA) {{
      ['ma20','ma55','ma60','ma78','ma120'].forEach(k => {{
        if (d[k] !== null) {{ minP = Math.min(minP, d[k]); maxP = Math.max(maxP, d[k]); }}
      }});
    }}
  }});
  const extra = (maxP - minP || 1) * 0.06;
  minP -= extra; maxP += extra;
  const scaleX = i => PAD.left + (i + 0.5) * candleW;
  const scaleY = p => PAD.top + (1 - (p - minP) / (maxP - minP)) * plotH;

  ctx.clearRect(0, 0, W, H);
  ctx.fillStyle = '#0f172a';
  ctx.fillRect(0, 0, W, H);

  ctx.strokeStyle = '#223047';
  ctx.lineWidth = 0.8;
  ctx.font = '11px sans-serif';
  ctx.fillStyle = '#94a3b8';
  ctx.textAlign = 'right';
  for (let i = 0; i <= 6; i++) {{
    const p = maxP - (maxP - minP) * i / 6;
    const y = scaleY(p);
    ctx.beginPath(); ctx.moveTo(PAD.left, y); ctx.lineTo(W - PAD.right, y); ctx.stroke();
    ctx.fillText(fmtPrice(p), W - 8, y + 4);
  }}

  ctx.textAlign = 'center';
  const step = Math.max(1, Math.floor(vis.length / 10));
  for (let i = 0; i < vis.length; i += step) {{
    ctx.fillText(vis[i].date.slice(0, 7), scaleX(i), H - 11);
  }}

  if (showTrend) {{
    ctx.lineWidth = 2.4;
    for (let i = 1; i < vis.length; i++) {{
      ctx.strokeStyle = vis[i].trendColor;
      ctx.beginPath();
      ctx.moveTo(scaleX(i - 1), scaleY(vis[i - 1].c));
      ctx.lineTo(scaleX(i), scaleY(vis[i].c));
      ctx.stroke();
    }}
  }}

  if (showMA) {{
    drawLine(vis, 'ma20', '#f97316', scaleX, scaleY);
    drawLine(vis, 'ma55', '#a855f7', scaleX, scaleY);
    drawLine(vis, 'ma60', '#06b6d4', scaleX, scaleY);
    drawLine(vis, 'ma78', '#22c55e', scaleX, scaleY);
    drawLine(vis, 'ma120', '#ef4444', scaleX, scaleY);
  }}

  vis.forEach((d, i) => {{
    const x = scaleX(i);
    const up = d.c >= d.o;
    const color = up ? '#22c55e' : '#ef4444';
    ctx.strokeStyle = color;
    ctx.fillStyle = color;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(x, scaleY(d.h));
    ctx.lineTo(x, scaleY(d.l));
    ctx.stroke();
    const y1 = scaleY(d.o), y2 = scaleY(d.c);
    ctx.fillRect(x - bodyW / 2, Math.min(y1, y2), bodyW, Math.max(1, Math.abs(y1 - y2)));

    d.buy.forEach(s => {{
      ctx.fillStyle = '#ef4444';
      ctx.beginPath(); ctx.arc(x, scaleY(s.price) + 13, 5, 0, Math.PI * 2); ctx.fill();
      ctx.font = 'bold 10px sans-serif'; ctx.textAlign = 'center';
      ctx.fillText('BUY', x, scaleY(s.price) + 29);
    }});
    d.sell.forEach(s => {{
      ctx.fillStyle = '#22c55e';
      ctx.beginPath(); ctx.arc(x, scaleY(s.price) - 13, 5, 0, Math.PI * 2); ctx.fill();
      ctx.font = 'bold 10px sans-serif'; ctx.textAlign = 'center';
      ctx.fillText('SELL', x, scaleY(s.price) - 19);
    }});
  }});
}}

function setRange(days) {{
  document.querySelectorAll('button').forEach(b => b.classList.remove('active'));
  if (event && event.target) event.target.classList.add('active');
  if (days === 'all') {{ viewStart = 0; viewEnd = DATA.length; }}
  else {{ viewStart = Math.max(0, DATA.length - days); viewEnd = DATA.length; }}
  draw();
}}
function resetZoom() {{ viewStart = 0; viewEnd = DATA.length; draw(); }}
function toggleMA() {{ showMA = !showMA; draw(); }}
function toggleTrend() {{ showTrend = !showTrend; draw(); }}

area.addEventListener('wheel', e => {{
  e.preventDefault();
  const span = viewEnd - viewStart;
  const nextSpan = Math.max(35, Math.min(DATA.length, Math.round(span * (e.deltaY > 0 ? 1.15 : 0.86))));
  const rect = area.getBoundingClientRect();
  const ratio = (e.clientX - rect.left) / Math.max(1, rect.width);
  const center = viewStart + span * ratio;
  viewStart = Math.max(0, Math.round(center - nextSpan * ratio));
  viewEnd = Math.min(DATA.length, viewStart + nextSpan);
  viewStart = Math.max(0, viewEnd - nextSpan);
  draw();
}}, {{ passive: false }});
area.addEventListener('mousedown', e => {{ dragging = true; dragX = e.clientX; dragStart = viewStart; }});
window.addEventListener('mouseup', () => {{ dragging = false; }});
window.addEventListener('mousemove', e => {{
  if (!dragging) return;
  const span = viewEnd - viewStart;
  const dx = e.clientX - dragX;
  const candleW = (canvas._w - PAD.left - PAD.right) / span;
  const shift = Math.round(-dx / candleW);
  viewStart = Math.max(0, Math.min(DATA.length - span, dragStart + shift));
  viewEnd = viewStart + span;
  draw();
}});
window.addEventListener('resize', () => {{ resize(); draw(); }});
resize();
draw();
</script>
</body>
</html>
""",
        encoding="utf-8",
    )


def main() -> int:
    args = parse_args()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    result = run_backtest(args)
    metrics = compute_metrics(result)
    chart_data = build_chart_data(result["d1"], result["trades"])

    report_path = out_dir / "btc_trend_v2_report.html"
    strategy_report_path = out_dir / "strategy_report_v2.html"
    trades_path = out_dir / "btc_trend_v2_trades.csv"
    metrics_path = out_dir / "btc_trend_v2_metrics.json"
    chart_data_path = out_dir / "btc_trend_v2_chart_data.json"

    generate_html(result, metrics, chart_data, report_path)
    generate_html(result, metrics, chart_data, strategy_report_path)
    write_trades_csv(result["trades"], trades_path)
    metrics_path.write_text(json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8")
    chart_data_path.write_text(json.dumps(chart_data, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"Report: {report_path}")
    print(f"Report alias: {strategy_report_path}")
    print(f"Trades: {trades_path}")
    print(f"Metrics: {metrics_path}")
    print(
        "Trades={trades} Return={ret} MaxDD={dd} WinRate={win} PF={pf:.2f}".format(
            trades=metrics["trade_count"],
            ret=pct(metrics["total_return"]),
            dd=pct(metrics["max_drawdown"]),
            win=pct(metrics["win_rate"]),
            pf=metrics["profit_factor"],
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
