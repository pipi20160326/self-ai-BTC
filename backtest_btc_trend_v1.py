#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import html
import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from statistics import mean


DATA_DIR = Path("binance_btc_data")
OUT_DIR = Path("backtest_reports")


@dataclass
class Position:
    entry_time: int
    entry_price: float
    qty: float
    stop: float
    initial_risk: float
    entry_reason: str
    fee_paid: float
    tp1_done: bool = False
    partial_pnl: float = 0.0
    funding_cost: float = 0.0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="BTC multi-timeframe trend V1 backtest")
    parser.add_argument("--data-dir", default=str(DATA_DIR))
    parser.add_argument("--out-dir", default=str(OUT_DIR))
    parser.add_argument("--initial-cash", type=float, default=100_000)
    parser.add_argument("--risk-per-trade", type=float, default=0.01)
    parser.add_argument("--fee-rate", type=float, default=0.0004)
    parser.add_argument("--slippage-rate", type=float, default=0.0002)
    parser.add_argument("--funding-file", default="")
    parser.add_argument("--funding-hot", type=float, default=0.0003)
    parser.add_argument("--max-chart-points", type=int, default=1800)
    return parser.parse_args()


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%d %H:%M")


def iso_date(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%d")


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


def add_ma(rows: list[dict], source: str, period: int, target: str) -> None:
    total = 0.0
    for i, row in enumerate(rows):
        total += row[source]
        if i >= period:
            total -= rows[i - period][source]
        row[target] = total / period if i >= period - 1 else None


def add_prev_rolling(rows: list[dict], source: str, period: int, target: str, mode: str) -> None:
    window: list[float] = []
    for row in rows:
        row[target] = None
        if len(window) >= period:
            recent = window[-period:]
            row[target] = max(recent) if mode == "max" else min(recent)
        window.append(row[source])


def add_atr(rows: list[dict], period: int, target: str) -> None:
    trs: list[float] = []
    total = 0.0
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


def build_features(d1: list[dict], h4: list[dict], h1: list[dict], m15: list[dict]) -> None:
    add_ma(d1, "close", 50, "ma50")
    add_ma(d1, "close", 200, "ma200")
    for i, row in enumerate(d1):
        slope_ok = i >= 20 and row["ma50"] is not None and d1[i - 20]["ma50"] is not None
        if row["ma200"] is None or row["ma50"] is None or not slope_ok:
            row["regime"] = "unknown"
            row["d1_up"] = False
            continue
        ma50_rising = row["ma50"] > d1[i - 20]["ma50"]
        ma50_falling = row["ma50"] < d1[i - 20]["ma50"]
        if row["close"] > row["ma200"] and row["ma50"] > row["ma200"] and ma50_rising:
            row["regime"] = "bull"
            row["d1_up"] = True
        elif row["close"] < row["ma200"] and row["ma50"] < row["ma200"] and ma50_falling:
            row["regime"] = "bear"
            row["d1_up"] = False
        else:
            row["regime"] = "range"
            row["d1_up"] = False

    add_ma(h4, "close", 20, "ma20")
    add_ma(h4, "close", 60, "ma60")
    add_atr(h4, 14, "atr14")
    for i, row in enumerate(h4):
        prev = h4[i - 1] if i else row
        has_ma = row["ma20"] is not None and row["ma60"] is not None
        row["h4_up"] = bool(has_ma and row["close"] > row["ma20"] > row["ma60"] and row["ma20"] >= prev.get("ma20", row["ma20"]))
        row["h4_weak"] = bool(has_ma and (row["close"] < row["ma60"] or row["ma20"] < row["ma60"]))

    add_ma(h1, "close", 20, "ma20")
    add_ma(h1, "volume", 20, "vol_ma20")
    add_prev_rolling(h1, "high", 20, "high20_prev", "max")
    for row in h1:
        has_base = row["ma20"] is not None and row["vol_ma20"] is not None and row["high20_prev"] is not None
        breakout = has_base and row["close"] > row["high20_prev"] and row["volume"] > row["vol_ma20"] * 1.15
        pullback_hold = has_base and row["low"] <= row["ma20"] and row["close"] > row["ma20"] and row["close"] > row["open"]
        quiet_reversal = has_base and row["close"] > row["open"] and row["volume"] < row["vol_ma20"] * 0.85 and row["close"] > row["ma20"]
        row["h1_confirm"] = bool(breakout or pullback_hold or quiet_reversal)

    add_ma(m15, "close", 20, "ma20")
    add_prev_rolling(m15, "high", 20, "high20_prev", "max")
    add_prev_rolling(m15, "low", 10, "low10_prev", "min")


def load_funding(path: str) -> list[tuple[int, float]]:
    if not path:
        return []
    p = Path(path)
    if not p.exists():
        return []
    points: list[tuple[int, float]] = []
    with p.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        fields = {name.lower(): name for name in reader.fieldnames or []}
        time_key = fields.get("time_ms") or fields.get("timestamp_ms") or fields.get("open_time_ms")
        rate_key = fields.get("funding_rate") or fields.get("rate")
        if not time_key or not rate_key:
            return []
        for row in reader:
            points.append((int(float(row[time_key])), float(row[rate_key])))
    points.sort()
    return points


def align_index(rows: list[dict], current_idx: int, close_time: int) -> int:
    while current_idx + 1 < len(rows) and rows[current_idx + 1]["close_time"] <= close_time:
        current_idx += 1
    return current_idx


def mark_to_market(cash: float, pos: Position | None, price: float) -> float:
    if pos is None:
        return cash
    return cash + pos.qty * price


def close_position(
    pos: Position,
    exit_time: int,
    exit_price: float,
    reason: str,
    cash: float,
    fee_rate: float,
    trades: list[dict],
) -> float:
    fee = pos.qty * exit_price * fee_rate
    cash += pos.qty * exit_price - fee
    pnl = (exit_price - pos.entry_price) * pos.qty + pos.partial_pnl - pos.fee_paid - fee - pos.funding_cost
    risk_cash = pos.initial_risk * (pos.qty if not pos.tp1_done else pos.qty * 2)
    trades.append(
        {
            "entry_time": pos.entry_time,
            "exit_time": exit_time,
            "entry_price": pos.entry_price,
            "exit_price": exit_price,
            "pnl": pnl,
            "r": pnl / risk_cash if risk_cash > 0 else 0,
            "reason": reason,
            "entry_reason": pos.entry_reason,
            "funding_cost": pos.funding_cost,
        }
    )
    return cash


def run_backtest(args: argparse.Namespace) -> dict:
    data_dir = Path(args.data_dir)
    d1 = read_candles(data_dir / "btcusdt_1d.csv")
    h4 = read_candles(data_dir / "btcusdt_4h.csv")
    h1 = read_candles(data_dir / "btcusdt_1h.csv")
    m15 = read_candles(data_dir / "btcusdt_15m.csv")
    funding_points = load_funding(args.funding_file)
    build_features(d1, h4, h1, m15)

    cash = args.initial_cash
    pos: Position | None = None
    trades: list[dict] = []
    entries: list[dict] = []
    exits: list[dict] = []
    equity_curve: list[tuple[int, float]] = []
    trend_samples: list[tuple[int, str]] = []
    d_idx = h4_idx = h1_idx = funding_idx = 0

    for i in range(220, len(m15) - 1):
        bar = m15[i]
        next_bar = m15[i + 1]
        d_idx = align_index(d1, d_idx, bar["close_time"])
        h4_idx = align_index(h4, h4_idx, bar["close_time"])
        h1_idx = align_index(h1, h1_idx, bar["close_time"])
        dbar = d1[d_idx]
        h4bar = h4[h4_idx]
        h1bar = h1[h1_idx]

        while funding_idx + 1 < len(funding_points) and funding_points[funding_idx + 1][0] <= bar["close_time"]:
            funding_idx += 1
        funding_rate = funding_points[funding_idx][1] if funding_points else 0.0

        if pos is not None and funding_points and bar["open_time"] % (8 * 60 * 60 * 1000) == 0:
            pos.funding_cost += pos.qty * bar["close"] * funding_rate
            cash -= pos.qty * bar["close"] * funding_rate

        equity_curve.append((bar["close_time"], mark_to_market(cash, pos, bar["close"])))
        if i % 96 == 0:
            trend_samples.append((bar["close_time"], dbar["regime"]))

        if pos is not None:
            stop_hit = bar["low"] <= pos.stop
            target_price = pos.entry_price + 2 * pos.initial_risk
            target_hit = (not pos.tp1_done) and bar["high"] >= target_price

            if stop_hit:
                exit_price = min(pos.stop, bar["open"]) * (1 - args.slippage_rate)
                cash = close_position(pos, bar["close_time"], exit_price, "ATR/structure stop", cash, args.fee_rate, trades)
                exits.append({"time": bar["close_time"], "price": exit_price, "reason": "stop"})
                pos = None
                continue

            if target_hit:
                sell_qty = pos.qty * 0.5
                fee = sell_qty * target_price * args.fee_rate
                cash += sell_qty * target_price * (1 - args.slippage_rate) - fee
                pos.partial_pnl += (target_price - pos.entry_price) * sell_qty - fee
                pos.qty -= sell_qty
                pos.stop = max(pos.stop, pos.entry_price)
                pos.tp1_done = True

            structure_break = bar["low10_prev"] is not None and bar["close"] < bar["low10_prev"]
            if h4bar["h4_weak"] or structure_break:
                exit_price = next_bar["open"] * (1 - args.slippage_rate)
                reason = "4h weak" if h4bar["h4_weak"] else "15m structure break"
                cash = close_position(pos, next_bar["open_time"], exit_price, reason, cash, args.fee_rate, trades)
                exits.append({"time": next_bar["open_time"], "price": exit_price, "reason": reason})
                pos = None
                continue

        if pos is None:
            has_15m = bar["ma20"] is not None and bar["high20_prev"] is not None
            broke_high = has_15m and bar["close"] > bar["high20_prev"] and bar["close"] > bar["ma20"]
            prev_high = m15[i - 1]["high20_prev"]
            fresh_break = prev_high is None or m15[i - 1]["close"] <= prev_high
            funding_ok = funding_rate <= args.funding_hot
            can_enter = dbar["d1_up"] and h4bar["h4_up"] and h1bar["h1_confirm"] and broke_high and fresh_break and funding_ok

            if can_enter:
                entry_price = next_bar["open"] * (1 + args.slippage_rate)
                atr_stop = h4bar["atr14"] * 1.5 if h4bar["atr14"] else entry_price * 0.02
                stop_distance = max(atr_stop, entry_price * 0.015)
                stop = entry_price - stop_distance
                risk_cash = mark_to_market(cash, pos, bar["close"]) * args.risk_per_trade
                qty_by_risk = risk_cash / stop_distance
                qty_by_cash = cash / (entry_price * (1 + args.fee_rate))
                qty = max(0.0, min(qty_by_risk, qty_by_cash))
                if qty > 0:
                    fee = qty * entry_price * args.fee_rate
                    cash -= qty * entry_price + fee
                    reason = f"1d bull, 4h up, 1h confirm, 15m breakout, funding {funding_rate:.5f}"
                    pos = Position(
                        entry_time=next_bar["open_time"],
                        entry_price=entry_price,
                        qty=qty,
                        stop=stop,
                        initial_risk=stop_distance,
                        entry_reason=reason,
                        fee_paid=fee,
                    )
                    entries.append({"time": next_bar["open_time"], "price": entry_price, "reason": reason})

    if pos is not None:
        last = m15[-1]
        exit_price = last["close"] * (1 - args.slippage_rate)
        cash = close_position(pos, last["close_time"], exit_price, "end of data", cash, args.fee_rate, trades)
        exits.append({"time": last["close_time"], "price": exit_price, "reason": "end of data"})
        equity_curve.append((last["close_time"], cash))

    return {
        "args": vars(args),
        "candles": {"1d": len(d1), "4h": len(h4), "1h": len(h1), "15m": len(m15)},
        "m15": m15,
        "d1": d1,
        "trades": trades,
        "entries": entries,
        "exits": exits,
        "equity_curve": equity_curve,
        "trend_samples": trend_samples,
        "funding_loaded": bool(funding_points),
    }


def max_drawdown(equity_curve: list[tuple[int, float]]) -> tuple[float, int | None, int | None]:
    peak = -math.inf
    peak_time = None
    worst_peak_time = None
    worst = 0.0
    worst_time = None
    for t, eq in equity_curve:
        if eq > peak:
            peak = eq
            peak_time = t
        if peak > 0:
            dd = eq / peak - 1
            if dd < worst:
                worst = dd
                worst_peak_time = peak_time
                worst_time = t
    return worst, worst_peak_time, worst_time


def sample_points(points: list[tuple[int, float]], max_points: int) -> list[tuple[int, float]]:
    if len(points) <= max_points:
        return points
    step = math.ceil(len(points) / max_points)
    return points[::step]


def svg_line_chart(
    points: list[tuple[int, float]],
    markers: list[dict],
    width: int,
    height: int,
    log_scale: bool,
    color: str,
) -> str:
    if not points:
        return ""
    plot = sample_points(points, 1800)
    xs = [p[0] for p in plot]
    ys = [math.log(p[1]) if log_scale else p[1] for p in plot if p[1] > 0]
    if not ys:
        return ""
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    pad = 36

    def x_pos(t: int) -> float:
        if max_x == min_x:
            return pad
        return pad + (t - min_x) / (max_x - min_x) * (width - pad * 2)

    def y_pos(v: float) -> float:
        value = math.log(v) if log_scale else v
        if max_y == min_y:
            return height / 2
        return height - pad - (value - min_y) / (max_y - min_y) * (height - pad * 2)

    d = " ".join(f"{'M' if idx == 0 else 'L'} {x_pos(t):.2f} {y_pos(v):.2f}" for idx, (t, v) in enumerate(plot))
    marker_svg = []
    for marker in markers:
        t = marker["time"]
        price = marker["price"]
        if t < min_x or t > max_x or price <= 0:
            continue
        x = x_pos(t)
        y = y_pos(price)
        fill = "#12b886" if marker.get("kind") == "entry" else "#f03e3e"
        shape = f'<circle cx="{x:.2f}" cy="{y:.2f}" r="4.5" fill="{fill}" stroke="#fff" stroke-width="1" />'
        marker_svg.append(shape)

    return f"""
    <svg viewBox="0 0 {width} {height}" role="img">
      <rect width="{width}" height="{height}" fill="#fbfaf7" />
      <path d="{d}" fill="none" stroke="{color}" stroke-width="1.8" />
      {''.join(marker_svg)}
      <text x="{pad}" y="{height - 10}" class="axis">{iso_date(min_x)}</text>
      <text x="{width - pad - 80}" y="{height - 10}" class="axis">{iso_date(max_x)}</text>
    </svg>
    """


def compute_metrics(result: dict) -> dict:
    args = result["args"]
    equity = result["equity_curve"]
    trades = result["trades"]
    start_eq = args["initial_cash"]
    end_eq = equity[-1][1] if equity else start_eq
    start_time = equity[0][0] if equity else None
    end_time = equity[-1][0] if equity else None
    years = ((end_time - start_time) / 1000 / 86400 / 365.25) if start_time and end_time else 0
    total_return = end_eq / start_eq - 1
    cagr = (end_eq / start_eq) ** (1 / years) - 1 if years > 0 and end_eq > 0 else 0
    dd, dd_peak, dd_trough = max_drawdown(equity)
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    gross_win = sum(t["pnl"] for t in wins)
    gross_loss = abs(sum(t["pnl"] for t in losses))
    return {
        "start_equity": start_eq,
        "end_equity": end_eq,
        "total_return": total_return,
        "cagr": cagr,
        "max_drawdown": dd,
        "dd_peak": dd_peak,
        "dd_trough": dd_trough,
        "trade_count": len(trades),
        "win_rate": len(wins) / len(trades) if trades else 0,
        "profit_factor": gross_win / gross_loss if gross_loss > 0 else float("inf") if gross_win > 0 else 0,
        "avg_r": mean([t["r"] for t in trades]) if trades else 0,
        "best_trade": max([t["pnl"] for t in trades], default=0),
        "worst_trade": min([t["pnl"] for t in trades], default=0),
        "return_drawdown": total_return / abs(dd) if dd else 0,
    }


def pct(v: float) -> str:
    return f"{v * 100:.2f}%"


def money(v: float) -> str:
    return f"${v:,.2f}"


def generate_html(result: dict, metrics: dict, out_file: Path) -> None:
    m15 = result["m15"]
    entries = [{**x, "kind": "entry"} for x in result["entries"]]
    exits = [{**x, "kind": "exit"} for x in result["exits"]]
    price_points = [(row["close_time"], row["close"]) for row in m15]
    equity_points = result["equity_curve"]
    price_svg = svg_line_chart(price_points, entries + exits, 1120, 440, True, "#1f4e5f")
    equity_svg = svg_line_chart(equity_points, [], 1120, 300, False, "#8a5a18")
    latest_day = result["d1"][-1]
    latest_regime = latest_day.get("regime", "unknown")
    latest_close = latest_day["close"]
    funding_text = "已接入" if result["funding_loaded"] else "未提供资金费率文件，本次按 0 成本"

    rows = []
    for trade in result["trades"][-60:]:
        cls = "win" if trade["pnl"] > 0 else "loss"
        rows.append(
            f"""
            <tr>
              <td>{iso(trade['entry_time'])}</td>
              <td>{iso(trade['exit_time'])}</td>
              <td>{trade['entry_price']:.2f}</td>
              <td>{trade['exit_price']:.2f}</td>
              <td class="{cls}">{money(trade['pnl'])}</td>
              <td>{trade['r']:.2f}</td>
              <td>{html.escape(trade['reason'])}</td>
            </tr>
            """
        )

    payload = {
        "metrics": metrics,
        "candles": result["candles"],
        "args": result["args"],
        "funding_loaded": result["funding_loaded"],
    }
    out_file.write_text(
        f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>BTC 多周期趋势 V1 回测</title>
  <style>
    :root {{
      --ink: #17212b;
      --muted: #62717f;
      --paper: #fbfaf7;
      --line: #d8d0c4;
      --green: #0b8f68;
      --red: #c92a2a;
      --amber: #946200;
      --blue: #1f4e5f;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      background: var(--paper);
      color: var(--ink);
      font-family: Georgia, "Noto Serif SC", "Microsoft YaHei", serif;
    }}
    main {{ max-width: 1180px; margin: 0 auto; padding: 28px 24px 60px; }}
    h1 {{ margin: 0 0 8px; font-size: 34px; letter-spacing: 0; }}
    h2 {{ margin: 34px 0 14px; font-size: 20px; }}
    .sub {{ color: var(--muted); margin: 0 0 22px; line-height: 1.7; }}
    .grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; }}
    .metric {{
      border: 1px solid var(--line);
      border-radius: 6px;
      padding: 14px;
      background: #fffefa;
      min-height: 86px;
    }}
    .label {{ color: var(--muted); font-size: 13px; }}
    .value {{ font: 700 24px/1.4 Georgia, serif; margin-top: 4px; }}
    .win {{ color: var(--green); }}
    .loss {{ color: var(--red); }}
    .chart {{ border: 1px solid var(--line); background: #fffefa; border-radius: 6px; overflow: hidden; }}
    svg {{ display: block; width: 100%; height: auto; }}
    .axis {{ fill: var(--muted); font-size: 12px; font-family: "Microsoft YaHei", sans-serif; }}
    table {{ width: 100%; border-collapse: collapse; font-family: "Microsoft YaHei", sans-serif; font-size: 13px; }}
    th, td {{ border-bottom: 1px solid var(--line); padding: 9px 8px; text-align: left; vertical-align: top; }}
    th {{ color: var(--muted); font-weight: 600; }}
    .note {{ padding: 14px 16px; border-left: 4px solid var(--amber); background: #fff7df; line-height: 1.7; }}
    .legend {{ display: flex; gap: 18px; color: var(--muted); font-family: "Microsoft YaHei", sans-serif; font-size: 13px; margin: 8px 0 12px; }}
    .dot {{ display: inline-block; width: 10px; height: 10px; border-radius: 50%; margin-right: 6px; }}
    @media (max-width: 820px) {{
      main {{ padding: 20px 14px 42px; }}
      .grid {{ grid-template-columns: repeat(2, 1fr); }}
      h1 {{ font-size: 28px; }}
      .value {{ font-size: 20px; }}
      table {{ font-size: 12px; }}
    }}
  </style>
</head>
<body>
  <main>
    <h1>BTC 多周期趋势 V1 回测</h1>
    <p class="sub">只做多头：1d 过滤大环境，4h 确认主趋势，1h 过滤突破质量，15m 执行入场。当前日线状态：<strong>{html.escape(latest_regime)}</strong>，最新日线收盘：<strong>{latest_close:,.2f}</strong>。</p>

    <section class="grid">
      <div class="metric"><div class="label">最终权益</div><div class="value">{money(metrics['end_equity'])}</div></div>
      <div class="metric"><div class="label">总收益</div><div class="value {'win' if metrics['total_return'] >= 0 else 'loss'}">{pct(metrics['total_return'])}</div></div>
      <div class="metric"><div class="label">最大回撤</div><div class="value loss">{pct(metrics['max_drawdown'])}</div></div>
      <div class="metric"><div class="label">交易次数 / 胜率</div><div class="value">{metrics['trade_count']} / {pct(metrics['win_rate'])}</div></div>
      <div class="metric"><div class="label">年化收益</div><div class="value {'win' if metrics['cagr'] >= 0 else 'loss'}">{pct(metrics['cagr'])}</div></div>
      <div class="metric"><div class="label">Profit Factor</div><div class="value">{metrics['profit_factor']:.2f}</div></div>
      <div class="metric"><div class="label">平均 R</div><div class="value">{metrics['avg_r']:.2f}</div></div>
      <div class="metric"><div class="label">收益回撤比</div><div class="value">{metrics['return_drawdown']:.2f}</div></div>
    </section>

    <h2>价格与买卖点</h2>
    <div class="legend"><span><i class="dot" style="background:#12b886"></i>买入</span><span><i class="dot" style="background:#f03e3e"></i>卖出</span><span>价格使用 log 坐标，方便看完整周期。</span></div>
    <div class="chart">{price_svg}</div>

    <h2>权益曲线</h2>
    <div class="chart">{equity_svg}</div>

    <h2>风控说明</h2>
    <div class="note">手续费 {result['args']['fee_rate']:.4%}，滑点 {result['args']['slippage_rate']:.4%}，单笔最大风险 {result['args']['risk_per_trade']:.2%}。资金费率：{funding_text}。本版本是固定参数基线，适合先验证逻辑，不代表已优化参数。</div>

    <h2>最近 60 笔交易</h2>
    <table>
      <thead><tr><th>入场时间</th><th>出场时间</th><th>入场价</th><th>出场价</th><th>盈亏</th><th>R</th><th>出场原因</th></tr></thead>
      <tbody>{''.join(rows)}</tbody>
    </table>

    <script type="application/json" id="backtest-data">{html.escape(json.dumps(payload, ensure_ascii=False))}</script>
  </main>
</body>
</html>
""",
        encoding="utf-8",
    )


def write_trades_csv(trades: list[dict], path: Path) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=[
                "entry_time_utc",
                "exit_time_utc",
                "entry_price",
                "exit_price",
                "pnl",
                "r",
                "reason",
                "entry_reason",
                "funding_cost",
            ],
        )
        writer.writeheader()
        for trade in trades:
            writer.writerow(
                {
                    "entry_time_utc": iso(trade["entry_time"]),
                    "exit_time_utc": iso(trade["exit_time"]),
                    "entry_price": f"{trade['entry_price']:.8f}",
                    "exit_price": f"{trade['exit_price']:.8f}",
                    "pnl": f"{trade['pnl']:.8f}",
                    "r": f"{trade['r']:.6f}",
                    "reason": trade["reason"],
                    "entry_reason": trade["entry_reason"],
                    "funding_cost": f"{trade['funding_cost']:.8f}",
                }
            )


def main() -> int:
    args = parse_args()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    result = run_backtest(args)
    metrics = compute_metrics(result)
    html_path = out_dir / "btc_trend_v1_report.html"
    trades_path = out_dir / "btc_trend_v1_trades.csv"
    metrics_path = out_dir / "btc_trend_v1_metrics.json"
    generate_html(result, metrics, html_path)
    write_trades_csv(result["trades"], trades_path)
    metrics_path.write_text(json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Report: {html_path}")
    print(f"Trades: {trades_path}")
    print(f"Metrics: {metrics_path}")
    print(f"Trades={metrics['trade_count']} Return={pct(metrics['total_return'])} MaxDD={pct(metrics['max_drawdown'])} WinRate={pct(metrics['win_rate'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
