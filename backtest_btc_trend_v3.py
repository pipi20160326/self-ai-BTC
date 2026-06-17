#!/usr/bin/env python3
from __future__ import annotations

import argparse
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
    side: str
    entry_time: int
    entry_signal_time: int
    entry_price: float
    qty: float
    original_qty: float
    stop: float
    initial_stop: float
    tp1: float
    tp2: float
    score: float
    range_score: float
    prediction: str
    setup: str
    risk_per_unit: float
    entry_fee: float
    realized_pnl: float = 0.0
    realized_fees: float = 0.0
    tp1_hit: bool = False
    tp1_time: int | None = None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="BTC trend strategy V3 with long/short, range score, and 1h triggers.")
    parser.add_argument("--symbol", default="BTCUSDT")
    parser.add_argument("--data-dir", default=str(DATA_DIR))
    parser.add_argument("--out-dir", default=str(OUT_DIR))
    parser.add_argument("--initial-cash", type=float, default=100_000)
    parser.add_argument("--risk-per-trade", type=float, default=0.02)
    parser.add_argument("--max-notional-multiple", type=float, default=1.0)
    parser.add_argument("--fee-rate", type=float, default=0.0004)
    parser.add_argument("--slippage-rate", type=float, default=0.0002)
    parser.add_argument("--min-score", type=float, default=80)
    parser.add_argument("--max-range-score", type=float, default=45)
    parser.add_argument("--cooldown-hours", type=int, default=168)
    parser.add_argument("--atr-risk-mult", type=float, default=1.8)
    parser.add_argument("--min-risk-pct", type=float, default=0.02)
    parser.add_argument("--tp1-r", type=float, default=1.0)
    parser.add_argument("--tp2-r", type=float, default=3.0)
    parser.add_argument("--tp1-close-fraction", type=float, default=0.0)
    parser.add_argument("--exit-at-tp2", action="store_true")
    return parser.parse_args()


def read_candles(path: Path) -> list[dict]:
    rows_by_time: dict[int, dict] = {}
    with path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            open_time = int(row["open_time_ms"])
            rows_by_time[open_time] = {
                "open_time": open_time,
                "close_time": int(row["close_time_ms"]),
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": float(row["volume"]),
            }
    return [rows_by_time[key] for key in sorted(rows_by_time)]


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%d %H:%M")


def day(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%d")


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def add_sma(rows: list[dict], period: int, target: str, source: str = "close") -> None:
    total = 0.0
    for i, row in enumerate(rows):
        total += row[source]
        if i >= period:
            total -= rows[i - period][source]
        row[target] = total / period if i >= period - 1 else None


def add_ema(rows: list[dict], period: int, target: str, source: str = "close") -> None:
    alpha = 2 / (period + 1)
    ema = None
    seed: list[float] = []
    for row in rows:
        value = row[source]
        if ema is None:
            seed.append(value)
            if len(seed) == period:
                ema = sum(seed) / period
                row[target] = ema
            else:
                row[target] = None
            continue
        ema = value * alpha + ema * (1 - alpha)
        row[target] = ema


def add_atr(rows: list[dict], period: int, target: str) -> None:
    total = 0.0
    trs: list[float] = []
    for i, row in enumerate(rows):
        prev_close = rows[i - 1]["close"] if i else row["close"]
        tr = max(row["high"] - row["low"], abs(row["high"] - prev_close), abs(row["low"] - prev_close))
        trs.append(tr)
        total += tr
        if i >= period:
            total -= trs[i - period]
        row[target] = total / period if i >= period - 1 else None


def add_rsi(rows: list[dict], period: int, target: str) -> None:
    gains: list[float] = []
    losses: list[float] = []
    avg_gain = None
    avg_loss = None
    for i, row in enumerate(rows):
        if i == 0:
            row[target] = None
            continue
        change = row["close"] - rows[i - 1]["close"]
        gain = max(change, 0.0)
        loss = max(-change, 0.0)
        if avg_gain is None:
            gains.append(gain)
            losses.append(loss)
            if len(gains) == period:
                avg_gain = sum(gains) / period
                avg_loss = sum(losses) / period
            else:
                row[target] = None
                continue
        else:
            avg_gain = (avg_gain * (period - 1) + gain) / period
            avg_loss = (avg_loss * (period - 1) + loss) / period
        if avg_loss == 0:
            row[target] = 100.0
        else:
            rs = avg_gain / avg_loss
            row[target] = 100 - 100 / (1 + rs)


def add_prev_rolling(rows: list[dict], source: str, period: int, target: str, mode: str) -> None:
    values: list[float] = []
    for row in rows:
        row[target] = None
        if len(values) >= period:
            window = values[-period:]
            row[target] = max(window) if mode == "max" else min(window)
        values.append(row[source])


def add_adx(rows: list[dict], period: int, target: str) -> None:
    trs: list[float] = []
    plus_dm: list[float] = []
    minus_dm: list[float] = []
    for i, row in enumerate(rows):
        if i == 0:
            trs.append(0.0)
            plus_dm.append(0.0)
            minus_dm.append(0.0)
            row[target] = None
            continue
        prev = rows[i - 1]
        up_move = row["high"] - prev["high"]
        down_move = prev["low"] - row["low"]
        plus_dm.append(up_move if up_move > down_move and up_move > 0 else 0.0)
        minus_dm.append(down_move if down_move > up_move and down_move > 0 else 0.0)
        tr = max(row["high"] - row["low"], abs(row["high"] - prev["close"]), abs(row["low"] - prev["close"]))
        trs.append(tr)
        if i < period:
            row[target] = None
            continue
        tr_sum = sum(trs[i - period + 1 : i + 1])
        if tr_sum == 0:
            row[target] = None
            continue
        pdi = 100 * sum(plus_dm[i - period + 1 : i + 1]) / tr_sum
        mdi = 100 * sum(minus_dm[i - period + 1 : i + 1]) / tr_sum
        dx = 100 * abs(pdi - mdi) / (pdi + mdi) if pdi + mdi else 0
        if i < period * 2:
            row[target] = dx
        else:
            prev_adx = rows[i - 1].get(target) or dx
            row[target] = (prev_adx * (period - 1) + dx) / period


def build_features(d1: list[dict], h4: list[dict], h1: list[dict]) -> None:
    for rows in (d1, h4):
        for period in (20, 55, 60, 78, 120):
            add_sma(rows, period, f"ma{period}")
        add_ema(rows, 21, "ema21")
        add_atr(rows, 14, "atr14")
        add_rsi(rows, 14, "rsi14")
        add_adx(rows, 14, "adx14")

    for period in (20, 60, 120):
        add_sma(h1, period, f"ma{period}")
    add_ema(h1, 7, "ema7")
    add_ema(h1, 25, "ema25")
    add_atr(h1, 14, "atr14")
    add_rsi(h1, 14, "rsi14")
    add_sma(h1, 20, "vol_ma20", "volume")
    add_prev_rolling(h1, "high", 20, "high20_prev", "max")
    add_prev_rolling(h1, "low", 20, "low20_prev", "min")

    for i, row in enumerate(d1):
        has_daily = all(row.get(f"ma{p}") is not None for p in (20, 55, 60, 78, 120))
        ma20_rising = bool(has_daily and i >= 5 and d1[i - 5]["ma20"] is not None and row["ma20"] > d1[i - 5]["ma20"])
        ma20_falling = bool(has_daily and i >= 5 and d1[i - 5]["ma20"] is not None and row["ma20"] < d1[i - 5]["ma20"])
        row["trend_up"] = bool(has_daily and row["ma20"] > row["ma60"] > row["ma120"] and row["close"] > row["ma55"] and row["close"] > row["ma78"] and ma20_rising)
        row["trend_down"] = bool(has_daily and row["ma20"] < row["ma60"] < row["ma120"] and row["close"] < row["ma55"] and row["close"] < row["ma78"] and ma20_falling)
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

    for row in h4:
        row["setup_long"] = bool(
            row.get("ma20") is not None
            and row.get("ma60") is not None
            and row.get("ema21") is not None
            and row.get("rsi14") is not None
            and row["close"] > row["ema21"]
            and row["ma20"] > row["ma60"]
            and row["rsi14"] >= 50
        )
        row["setup_short"] = bool(
            row.get("ma20") is not None
            and row.get("ma60") is not None
            and row.get("ema21") is not None
            and row.get("rsi14") is not None
            and row["close"] < row["ema21"]
            and row["ma20"] < row["ma60"]
            and row["rsi14"] <= 50
        )
        if row["setup_long"]:
            row["trend_state"] = "up"
            row["trend_label"] = "4h准备做多"
            row["trend_color"] = "#ef4444"
        elif row["setup_short"]:
            row["trend_state"] = "down"
            row["trend_label"] = "4h准备做空"
            row["trend_color"] = "#22c55e"
        else:
            row["trend_state"] = "range"
            row["trend_label"] = "4h震荡/等待"
            row["trend_color"] = "#94a3b8"

    add_composite_trend(d1, h4, h1)


def add_composite_trend(d1: list[dict], h4: list[dict], h1: list[dict]) -> None:
    d_idx = 0
    for row in h4:
        d_idx = align_index(d1, d_idx, row["close_time"])
        dbar = d1[d_idx]
        if dbar["trend_up"] and not row["setup_short"]:
            state = "up"
            label = "合成上升趋势"
            score = 2
        elif dbar["trend_down"] and not row["setup_long"]:
            state = "down"
            label = "合成下跌趋势"
            score = -2
        elif row["setup_long"] and not dbar["trend_down"]:
            state = "up"
            label = "4h转强，偏多"
            score = 1
        elif row["setup_short"] and not dbar["trend_up"]:
            state = "down"
            label = "4h转弱，偏空"
            score = -1
        else:
            state = "range"
            label = "震荡/等待"
            score = 0

        row["bias_state"] = state
        row["bias_label"] = label
        row["bias_score"] = score
        row["trend_state"] = state
        row["trend_label"] = label
        row["trend_color"] = "#ef4444" if state == "up" else "#22c55e" if state == "down" else "#94a3b8"

    d_idx = 0
    h4_idx = 0
    for row in h1:
        d_idx = align_index(d1, d_idx, row["close_time"])
        h4_idx = align_index(h4, h4_idx, row["close_time"])
        h4bar = h4[h4_idx]
        row["bias_state"] = h4bar.get("bias_state", "range")
        row["bias_label"] = h4bar.get("bias_label", "震荡/等待")
        row["bias_score"] = h4bar.get("bias_score", 0)
        row["trend_state"] = row["bias_state"]
        row["trend_label"] = row["bias_label"]
        row["trend_color"] = h4bar.get("trend_color", "#94a3b8")


def align_index(rows: list[dict], idx: int, close_time: int) -> int:
    while idx + 1 < len(rows) and rows[idx + 1]["close_time"] <= close_time:
        idx += 1
    return idx


def calc_range_score(dbar: dict, h4bar: dict) -> float:
    score = 0.0
    if dbar["trend_state"] == "range":
        score += 34
    if h4bar.get("adx14") is None or h4bar["adx14"] < 18:
        score += 24
    elif h4bar["adx14"] < 23:
        score += 12
    if dbar.get("adx14") is None or dbar["adx14"] < 18:
        score += 16
    if h4bar.get("ma20") and h4bar.get("ma60"):
        gap = abs(h4bar["ma20"] - h4bar["ma60"]) / h4bar["close"]
        if gap < 0.006:
            score += 18
        elif gap < 0.012:
            score += 9
    if h4bar.get("atr14"):
        atr_pct = h4bar["atr14"] / h4bar["close"]
        if atr_pct < 0.012:
            score += 8
    return clamp(score, 0, 100)


def evaluate_signal(side: str, dbar: dict, h4bar: dict, h1bar: dict, prev_h1: dict, range_score: float) -> dict:
    if side == "long":
        daily_ok = h4bar.get("bias_state") == "up"
        setup_ok = h4bar["setup_long"]
        cross = h1bar.get("ema7") and h1bar.get("ema25") and prev_h1.get("ema7") and prev_h1.get("ema25") and h1bar["ema7"] > h1bar["ema25"] and prev_h1["ema7"] <= prev_h1["ema25"]
        breakout = h1bar.get("high20_prev") is not None and h1bar["close"] > h1bar["high20_prev"]
        momentum = h1bar.get("ema7") and h1bar.get("ema25") and h1bar.get("rsi14") and h1bar["close"] > h1bar["ema7"] > h1bar["ema25"] and h1bar["rsi14"] >= 52
        volume_ok = h1bar.get("vol_ma20") is not None and h1bar["volume"] >= h1bar["vol_ma20"] * 1.05
        trigger_ok = bool((cross or breakout or momentum) and h1bar.get("rsi14") is not None and h1bar["rsi14"] < 78)
        prediction = "看多"
    else:
        daily_ok = h4bar.get("bias_state") == "down"
        setup_ok = h4bar["setup_short"]
        cross = h1bar.get("ema7") and h1bar.get("ema25") and prev_h1.get("ema7") and prev_h1.get("ema25") and h1bar["ema7"] < h1bar["ema25"] and prev_h1["ema7"] >= prev_h1["ema25"]
        breakout = h1bar.get("low20_prev") is not None and h1bar["close"] < h1bar["low20_prev"]
        momentum = h1bar.get("ema7") and h1bar.get("ema25") and h1bar.get("rsi14") and h1bar["close"] < h1bar["ema7"] < h1bar["ema25"] and h1bar["rsi14"] <= 48
        volume_ok = h1bar.get("vol_ma20") is not None and h1bar["volume"] >= h1bar["vol_ma20"] * 1.05
        trigger_ok = bool((cross or breakout or momentum) and h1bar.get("rsi14") is not None and h1bar["rsi14"] > 22)
        prediction = "看空"

    score = 0.0
    score += 30 if daily_ok else 0
    score += 6 if abs(h4bar.get("bias_score", 0)) == 2 else 0
    score += 22 if setup_ok else 0
    score += 16 if trigger_ok else 0
    score += 9 if volume_ok else 0
    if h4bar.get("adx14") is not None and h4bar["adx14"] >= 20:
        score += 9
    if h4bar.get("ma20") and h4bar.get("ma60"):
        gap = abs(h4bar["ma20"] - h4bar["ma60"]) / h4bar["close"]
        score += clamp(gap / 0.02 * 8, 0, 8)
    score -= max(0.0, range_score - 45) * 0.28
    score = clamp(score, 0, 100)
    return {
        "side": side,
        "daily_ok": daily_ok,
        "setup_ok": setup_ok,
        "trigger_ok": trigger_ok,
        "volume_ok": volume_ok,
        "score": score,
        "prediction": prediction,
        "reason": "趋势一致 + 4h准备 + 1h收线触发" if trigger_ok else "等待1h触发",
    }


def calc_plan(
    side: str,
    entry_price: float,
    h4bar: dict,
    fallback_atr: float,
    atr_risk_mult: float,
    min_risk_pct: float,
    tp1_r: float,
    tp2_r: float,
) -> tuple[float, float, float, float]:
    atr = h4bar.get("atr14") or fallback_atr or entry_price * 0.025
    risk = clamp(max(atr * atr_risk_mult, entry_price * min_risk_pct), entry_price * 0.012, entry_price * 0.08)
    if side == "long":
        stop = entry_price - risk
        tp1 = entry_price + risk * tp1_r
        tp2 = entry_price + risk * tp2_r
    else:
        stop = entry_price + risk
        tp1 = entry_price - risk * tp1_r
        tp2 = entry_price - risk * tp2_r
    return stop, tp1, tp2, risk


def unrealized(position: Position | None, price: float) -> float:
    if position is None:
        return 0.0
    if position.side == "long":
        return (price - position.entry_price) * position.qty
    return (position.entry_price - price) * position.qty


def exit_position(
    position: Position,
    exit_time: int,
    exit_price: float,
    reason: str,
    cash: float,
    fee_rate: float,
    trades: list[dict],
) -> float:
    notional = position.qty * exit_price
    fee = notional * fee_rate
    pnl = unrealized(position, exit_price)
    cash += pnl - fee
    total_pnl = position.realized_pnl + pnl - position.entry_fee - position.realized_fees - fee
    risk_cash = position.risk_per_unit * position.original_qty
    original_notional = position.entry_price * position.original_qty
    trades.append(
        {
            "side": position.side,
            "prediction": position.prediction,
            "entry_time": position.entry_time,
            "entry_signal_time": position.entry_signal_time,
            "entry_price": position.entry_price,
            "exit_time": exit_time,
            "exit_price": exit_price,
            "stop": position.initial_stop,
            "final_stop": position.stop,
            "tp1": position.tp1,
            "tp2": position.tp2,
            "tp1_hit": position.tp1_hit,
            "tp1_time": position.tp1_time,
            "score": position.score,
            "range_score": position.range_score,
            "pnl_cash": total_pnl,
            "pnl_pct": total_pnl / original_notional if original_notional else 0,
            "r": total_pnl / risk_cash if risk_cash else 0,
            "days_held": max(0.04, (exit_time - position.entry_time) / 86_400_000),
            "reason": reason,
            "setup": position.setup,
            "fees": position.entry_fee + fee,
        }
    )
    return cash


def open_position(
    side: str,
    signal: dict,
    entry_bar: dict,
    signal_time: int,
    h4bar: dict,
    h1bar: dict,
    equity: float,
    cash: float,
    args: argparse.Namespace,
) -> tuple[Position | None, float]:
    entry_price = entry_bar["open"] * (1 + args.slippage_rate if side == "long" else 1 - args.slippage_rate)
    stop, tp1, tp2, risk = calc_plan(
        side,
        entry_price,
        h4bar,
        h1bar.get("atr14") or entry_price * 0.02,
        args.atr_risk_mult,
        args.min_risk_pct,
        args.tp1_r,
        args.tp2_r,
    )
    risk_cash = equity * args.risk_per_trade
    qty_by_risk = risk_cash / risk if risk > 0 else 0
    qty_by_notional = equity * args.max_notional_multiple / entry_price
    qty = max(0.0, min(qty_by_risk, qty_by_notional))
    if qty <= 0:
        return None, cash
    entry_fee = qty * entry_price * args.fee_rate
    cash -= entry_fee
    setup = (
        f"{signal['prediction']} | 日线趋势={signal['daily_ok']} | "
        f"4h准备={signal['setup_ok']} | 1h触发={signal['trigger_ok']} | "
        f"震荡分={signal['range_score']:.0f}"
    )
    return (
        Position(
            side=side,
            entry_time=entry_bar["open_time"],
            entry_signal_time=signal_time,
            entry_price=entry_price,
            qty=qty,
            original_qty=qty,
            stop=stop,
            initial_stop=stop,
            tp1=tp1,
            tp2=tp2,
            score=signal["score"],
            range_score=signal["range_score"],
            prediction=signal["prediction"],
            setup=setup,
            risk_per_unit=risk,
            entry_fee=entry_fee,
        ),
        cash,
    )


def run_backtest(args: argparse.Namespace) -> dict:
    data_dir = Path(args.data_dir)
    prefix = args.symbol.lower()
    d1 = read_candles(data_dir / f"{prefix}_1d.csv")
    h4 = read_candles(data_dir / f"{prefix}_4h.csv")
    h1 = read_candles(data_dir / f"{prefix}_1h.csv")
    build_features(d1, h4, h1)

    cash = args.initial_cash
    position: Position | None = None
    trades: list[dict] = []
    equity_curve: list[tuple[int, float]] = []
    signal_log: list[dict] = []
    last_exit_time = -10**18
    d_idx = 0
    h4_idx = 0

    for i in range(130, len(h1) - 1):
        bar = h1[i]
        prev = h1[i - 1]
        next_bar = h1[i + 1]
        d_idx = align_index(d1, d_idx, bar["close_time"])
        h4_idx = align_index(h4, h4_idx, bar["close_time"])
        dbar = d1[d_idx]
        h4bar = h4[h4_idx]
        equity = cash + unrealized(position, bar["close"])
        equity_curve.append((bar["close_time"], equity))

        if position is not None:
            exit_price = None
            exit_reason = ""
            if position.side == "long":
                if bar["low"] <= position.stop:
                    exit_price = position.stop * (1 - args.slippage_rate)
                    exit_reason = "止损"
                elif args.exit_at_tp2 and bar["high"] >= position.tp2:
                    exit_price = position.tp2 * (1 - args.slippage_rate)
                    exit_reason = "TP2止盈"
                elif not position.tp1_hit and bar["high"] >= position.tp1:
                    close_qty = position.qty * clamp(args.tp1_close_fraction, 0.0, 1.0)
                    tp1_price = position.tp1 * (1 - args.slippage_rate)
                    pnl = (tp1_price - position.entry_price) * close_qty
                    fee = close_qty * tp1_price * args.fee_rate
                    cash += pnl - fee
                    position.realized_pnl += pnl
                    position.realized_fees += fee
                    position.qty -= close_qty
                    position.tp1_hit = True
                    position.tp1_time = bar["close_time"]
                    position.stop = max(position.stop, position.entry_price)
            else:
                if bar["high"] >= position.stop:
                    exit_price = position.stop * (1 + args.slippage_rate)
                    exit_reason = "止损"
                elif args.exit_at_tp2 and bar["low"] <= position.tp2:
                    exit_price = position.tp2 * (1 + args.slippage_rate)
                    exit_reason = "TP2止盈"
                elif not position.tp1_hit and bar["low"] <= position.tp1:
                    close_qty = position.qty * clamp(args.tp1_close_fraction, 0.0, 1.0)
                    tp1_price = position.tp1 * (1 + args.slippage_rate)
                    pnl = (position.entry_price - tp1_price) * close_qty
                    fee = close_qty * tp1_price * args.fee_rate
                    cash += pnl - fee
                    position.realized_pnl += pnl
                    position.realized_fees += fee
                    position.qty -= close_qty
                    position.tp1_hit = True
                    position.tp1_time = bar["close_time"]
                    position.stop = min(position.stop, position.entry_price)

            if exit_price is None:
                if position.side == "long":
                    trend_exit = (not dbar["trend_up"] and bar.get("ma60") is not None and bar["close"] < bar["ma60"]) or h4bar["setup_short"]
                    if trend_exit:
                        exit_price = next_bar["open"] * (1 - args.slippage_rate)
                        exit_reason = "趋势转弱/反向"
                else:
                    trend_exit = (not dbar["trend_down"] and bar.get("ma60") is not None and bar["close"] > bar["ma60"]) or h4bar["setup_long"]
                    if trend_exit:
                        exit_price = next_bar["open"] * (1 + args.slippage_rate)
                        exit_reason = "趋势转强/反向"

            if exit_price is not None:
                cash = exit_position(position, next_bar["open_time"] if "趋势" in exit_reason else bar["close_time"], exit_price, exit_reason, cash, args.fee_rate, trades)
                last_exit_time = bar["close_time"]
                position = None
                continue

        if position is None and bar["close_time"] - last_exit_time >= args.cooldown_hours * 3_600_000:
            range_score = calc_range_score(dbar, h4bar)
            long_signal = evaluate_signal("long", dbar, h4bar, bar, prev, range_score)
            short_signal = evaluate_signal("short", dbar, h4bar, bar, prev, range_score)
            long_signal["range_score"] = range_score
            short_signal["range_score"] = range_score
            candidates = [
                s
                for s in (long_signal, short_signal)
                if s["daily_ok"] and s["setup_ok"] and s["trigger_ok"] and s["score"] >= args.min_score and range_score <= args.max_range_score
            ]
            if candidates:
                signal = max(candidates, key=lambda item: item["score"])
                position, cash = open_position(signal["side"], signal, next_bar, bar["close_time"], h4bar, bar, equity, cash, args)
                if position:
                    signal_log.append(
                        {
                            "time": bar["close_time"],
                            "entry_time": next_bar["open_time"],
                            "side": position.side,
                            "score": position.score,
                            "range_score": position.range_score,
                            "entry": position.entry_price,
                            "stop": position.stop,
                            "tp1": position.tp1,
                            "tp2": position.tp2,
                            "prediction": position.prediction,
                        }
                    )

    open_position_snapshot = None
    if position is not None:
        last = h1[-1]
        open_position_snapshot = {
            "side": position.side,
            "prediction": position.prediction,
            "entry_time": position.entry_time,
            "entry_price": position.entry_price,
            "stop": position.stop,
            "tp1": position.tp1,
            "tp2": position.tp2,
            "score": position.score,
            "range_score": position.range_score,
            "unrealized": unrealized(position, last["close"]),
        }
        equity_curve.append((last["close_time"], cash + unrealized(position, last["close"])))

    latest_context = latest_setup(d1, h4, h1, args)
    return {
        "args": vars(args),
        "d1": d1,
        "h4": h4,
        "h1": h1,
        "trades": trades,
        "equity_curve": equity_curve,
        "signal_log": signal_log,
        "open_position": open_position_snapshot,
        "latest_context": latest_context,
    }


def latest_setup(d1: list[dict], h4: list[dict], h1: list[dict], args: argparse.Namespace) -> dict:
    d_idx = 0
    h4_idx = 0
    bar = h1[-1]
    prev = h1[-2]
    d_idx = align_index(d1, d_idx, bar["close_time"])
    h4_idx = align_index(h4, h4_idx, bar["close_time"])
    dbar = d1[d_idx]
    h4bar = h4[h4_idx]
    range_score = calc_range_score(dbar, h4bar)
    long_signal = evaluate_signal("long", dbar, h4bar, bar, prev, range_score)
    short_signal = evaluate_signal("short", dbar, h4bar, bar, prev, range_score)
    long_signal["range_score"] = range_score
    short_signal["range_score"] = range_score
    best = max([long_signal, short_signal], key=lambda item: item["score"])
    if not best["daily_ok"] or range_score > args.max_range_score:
        label = "震荡空仓" if range_score > args.max_range_score or dbar["trend_state"] == "range" else "等待触发"
        prediction = "观望"
    elif best["setup_ok"] and best["trigger_ok"] and best["score"] >= args.min_score:
        label = "准备做多" if best["side"] == "long" else "准备做空"
        prediction = best["prediction"]
    else:
        label = "等待1h收线"
        prediction = best["prediction"] if best["daily_ok"] else "观望"
    entry = bar["close"]
    stop, tp1, tp2, risk = calc_plan(
        best["side"],
        entry,
        h4bar,
        bar.get("atr14") or entry * 0.02,
        args.atr_risk_mult,
        args.min_risk_pct,
        args.tp1_r,
        args.tp2_r,
    )
    return {
        "time": bar["close_time"],
        "daily_trend": dbar["trend_label"],
        "h4_long": h4bar["setup_long"],
        "h4_short": h4bar["setup_short"],
        "range_score": range_score,
        "label": label,
        "prediction": prediction,
        "side": best["side"],
        "score": best["score"],
        "entry_reference": entry,
        "stop": stop,
        "tp1": tp1,
        "tp2": tp2,
        "risk_per_unit": risk,
    }


def max_drawdown(curve: list[tuple[int, float]]) -> tuple[float, int | None, int | None]:
    if not curve:
        return 0.0, None, None
    peak = curve[0][1]
    peak_time = curve[0][0]
    worst = 0.0
    worst_peak = peak_time
    worst_time = peak_time
    for t, equity in curve:
        if equity > peak:
            peak = equity
            peak_time = t
        if peak:
            dd = equity / peak - 1
            if dd < worst:
                worst = dd
                worst_peak = peak_time
                worst_time = t
    return worst, worst_peak, worst_time


def compute_metrics(result: dict) -> dict:
    args = result["args"]
    trades = result["trades"]
    curve = result["equity_curve"]
    start = args["initial_cash"]
    end = curve[-1][1] if curve else start
    dd, dd_peak, dd_trough = max_drawdown(curve)
    wins = [t for t in trades if t["pnl_cash"] > 0]
    losses = [t for t in trades if t["pnl_cash"] <= 0]
    gross_win = sum(t["pnl_cash"] for t in wins)
    gross_loss = abs(sum(t["pnl_cash"] for t in losses))
    years = (curve[-1][0] - curve[0][0]) / 1000 / 86_400 / 365.25 if len(curve) > 1 else 0
    longs = [t for t in trades if t["side"] == "long"]
    shorts = [t for t in trades if t["side"] == "short"]
    first_time = curve[0][0] if curve else result["h1"][0]["close_time"]
    hold_rows = [row for row in result["h1"] if row["close_time"] >= first_time]
    buy_hold_return = 0.0
    buy_hold_drawdown = 0.0
    if hold_rows:
        start_price = hold_rows[0]["close"]
        peak = 1.0
        for row in hold_rows:
            hold_equity = row["close"] / start_price
            peak = max(peak, hold_equity)
            buy_hold_drawdown = min(buy_hold_drawdown, hold_equity / peak - 1)
        buy_hold_return = hold_rows[-1]["close"] / start_price - 1
    return {
        "start_equity": start,
        "end_equity": end,
        "total_return": end / start - 1,
        "cagr": (end / start) ** (1 / years) - 1 if years > 0 and end > 0 else 0.0,
        "max_drawdown": dd,
        "drawdown_peak_time": dd_peak,
        "drawdown_trough_time": dd_trough,
        "trade_count": len(trades),
        "long_count": len(longs),
        "short_count": len(shorts),
        "win_rate": len(wins) / len(trades) if trades else 0.0,
        "profit_factor": gross_win / gross_loss if gross_loss else 999.0 if gross_win else 0.0,
        "avg_r": sum(t["r"] for t in trades) / len(trades) if trades else 0.0,
        "avg_score": sum(t["score"] for t in trades) / len(trades) if trades else 0.0,
        "avg_range_score": sum(t["range_score"] for t in trades) / len(trades) if trades else 0.0,
        "best_trade_pct": max((t["pnl_pct"] for t in trades), default=0.0),
        "worst_trade_pct": min((t["pnl_pct"] for t in trades), default=0.0),
        "buy_hold_return": buy_hold_return,
        "buy_hold_max_drawdown": buy_hold_drawdown,
    }


def pct(value: float) -> str:
    return f"{value * 100:.2f}%"


def money(value: float) -> str:
    return f"${value:,.2f}"


def build_candle_data(rows: list[dict], trades: list[dict], timeframe: str) -> dict:
    entries: dict[int, list[dict]] = {}
    exits: dict[int, list[dict]] = {}
    plans: list[dict] = []
    for trade in trades:
        entries.setdefault(bucket_time(trade["entry_time"], rows), []).append(trade)
        exits.setdefault(bucket_time(trade["exit_time"], rows), []).append(trade)
        plans.append(
            {
                "start": trade["entry_time"],
                "end": trade["exit_time"],
                "side": trade["side"],
                "entry": round(trade["entry_price"], 2),
                "stop": round(trade["stop"], 2),
                "tp1": round(trade["tp1"], 2),
                "tp2": round(trade["tp2"], 2),
                "score": round(trade["score"], 1),
            }
        )
    candles = []
    for idx, row in enumerate(rows):
        bt = row["open_time"]
        candles.append(
            {
                "idx": idx,
                "time": row["open_time"],
                "date": iso(row["open_time"]) if timeframe in ("4h", "1h") else day(row["open_time"]),
                "o": round(row["open"], 2),
                "h": round(row["high"], 2),
                "l": round(row["low"], 2),
                "c": round(row["close"], 2),
                "ma20": round(row["ma20"], 2) if row.get("ma20") is not None else None,
                "ma55": round(row["ma55"], 2) if row.get("ma55") is not None else None,
                "ma60": round(row["ma60"], 2) if row.get("ma60") is not None else None,
                "ma78": round(row["ma78"], 2) if row.get("ma78") is not None else None,
                "ma120": round(row["ma120"], 2) if row.get("ma120") is not None else None,
                "ema21": round(row["ema21"], 2) if row.get("ema21") is not None else None,
                "trend": row.get("trend_state", "range"),
                "trendLabel": row.get("trend_label", ""),
                "trendColor": row.get("trend_color", "#94a3b8"),
                "buy": [{"price": round(t["entry_price"], 2), "score": round(t["score"], 1)} for t in entries.get(bt, []) if t["side"] == "long"],
                "short": [{"price": round(t["entry_price"], 2), "score": round(t["score"], 1)} for t in entries.get(bt, []) if t["side"] == "short"],
                "sell": [{"price": round(t["exit_price"], 2)} for t in exits.get(bt, [])],
            }
        )
    return {"candles": candles, "plans": plans}


def bucket_time(event_time: int, rows: list[dict]) -> int:
    lo, hi = 0, len(rows) - 1
    best = rows[0]["open_time"]
    while lo <= hi:
        mid = (lo + hi) // 2
        row = rows[mid]
        if row["open_time"] <= event_time:
            best = row["open_time"]
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def write_trades_csv(trades: list[dict], path: Path) -> None:
    fields = [
        "side",
        "prediction",
        "entry_time_utc",
        "entry_price",
        "stop",
        "final_stop",
        "tp1",
        "tp2",
        "exit_time_utc",
        "exit_price",
        "score",
        "range_score",
        "pnl_cash",
        "pnl_pct",
        "r",
        "reason",
        "setup",
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for trade in trades:
            writer.writerow(
                {
                    "side": trade["side"],
                    "prediction": trade["prediction"],
                    "entry_time_utc": iso(trade["entry_time"]),
                    "entry_price": f"{trade['entry_price']:.8f}",
                    "stop": f"{trade['stop']:.8f}",
                    "final_stop": f"{trade['final_stop']:.8f}",
                    "tp1": f"{trade['tp1']:.8f}",
                    "tp2": f"{trade['tp2']:.8f}",
                    "exit_time_utc": iso(trade["exit_time"]),
                    "exit_price": f"{trade['exit_price']:.8f}",
                    "score": f"{trade['score']:.2f}",
                    "range_score": f"{trade['range_score']:.2f}",
                    "pnl_cash": f"{trade['pnl_cash']:.8f}",
                    "pnl_pct": f"{trade['pnl_pct']:.8f}",
                    "r": f"{trade['r']:.6f}",
                    "reason": trade["reason"],
                    "setup": trade["setup"],
                }
            )


def generate_html(result: dict, metrics: dict, out_path: Path) -> None:
    latest = result["latest_context"]
    action_class = "long" if latest["prediction"] == "看多" else "short" if latest["prediction"] == "看空" else "range"
    chart_payload = {
        "daily": build_candle_data(result["d1"], result["trades"], "1d"),
        "h4": build_candle_data(result["h4"], result["trades"], "4h"),
        "h1": build_candle_data(result["h1"], result["trades"], "1h"),
    }
    rows = []
    for trade in result["trades"][-160:]:
        cls = "win" if trade["pnl_cash"] > 0 else "loss"
        side = "做多" if trade["side"] == "long" else "做空"
        rows.append(
            f"""
            <tr class="{cls}">
              <td>{side}</td>
              <td>{trade['prediction']} / {trade['score']:.0f}</td>
              <td>{iso(trade['entry_time'])}</td>
              <td>${trade['entry_price']:,.2f}</td>
              <td>${trade['stop']:,.2f}</td>
              <td>${trade['tp1']:,.2f}</td>
              <td>${trade['tp2']:,.2f}</td>
              <td>{iso(trade['exit_time'])}</td>
              <td>${trade['exit_price']:,.2f}</td>
              <td>{pct(trade['pnl_pct'])}</td>
              <td>{trade['r']:.2f}</td>
              <td>{trade['reason']}</td>
            </tr>
            """
        )
    chart_json = json.dumps(chart_payload, ensure_ascii=False, separators=(",", ":"))
    out_path.write_text(
        f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>BTC 趋势策略 V3 回测报告</title>
<style>
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
body {{ background:#0b111b; color:#dbeafe; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif; line-height:1.55; }}
.container {{ max-width:1580px; margin:0 auto; padding:16px; }}
h1 {{ text-align:center; color:#93c5fd; font-size:25px; margin:10px 0 6px; letter-spacing:0; }}
.subtitle {{ text-align:center; color:#94a3b8; font-size:13px; margin-bottom:14px; }}
.decision {{ display:grid; grid-template-columns:220px 1fr 320px; gap:12px; background:linear-gradient(135deg,#111827,#182236); border:1px solid #334155; border-radius:8px; padding:14px; margin:14px 0; }}
.badge {{ display:flex; align-items:center; justify-content:center; border-radius:6px; font-size:28px; font-weight:800; min-height:92px; }}
.badge.long {{ color:#fecaca; background:#451a1a; border:1px solid #991b1b; }}
.badge.short {{ color:#bbf7d0; background:#052e1a; border:1px solid #166534; }}
.badge.range {{ color:#fde68a; background:#422006; border:1px solid #92400e; }}
.decision h2 {{ color:#bfdbfe; font-size:17px; margin-bottom:6px; }}
.decision p,.mini {{ color:#cbd5e1; font-size:13px; }}
.mini {{ display:grid; gap:6px; }}
.stats {{ display:grid; grid-template-columns:repeat(8,1fr); gap:10px; margin:14px 0; }}
.stat {{ background:#172033; border:1px solid #334155; border-radius:8px; padding:12px; min-height:78px; }}
.val {{ color:#60a5fa; font-size:20px; font-weight:800; white-space:nowrap; }}
.val.green {{ color:#22c55e; }} .val.red {{ color:#ef4444; }}
.lbl {{ color:#94a3b8; font-size:11px; margin-top:4px; }}
.chart-wrap,.table-wrap,.note {{ background:#172033; border:1px solid #334155; border-radius:10px; padding:14px; margin:14px 0; }}
.chart-header {{ display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap; margin-bottom:10px; }}
.chart-title {{ color:#bfdbfe; font-size:16px; font-weight:700; }}
.controls {{ display:flex; gap:6px; flex-wrap:wrap; }}
button {{ background:#263348; color:#e2e8f0; border:1px solid #475569; border-radius:5px; padding:5px 12px; cursor:pointer; font-size:12px; }}
button:hover,button.active {{ background:#2563eb; border-color:#60a5fa; }}
.legend {{ display:flex; gap:14px; flex-wrap:wrap; color:#cbd5e1; font-size:12px; margin-bottom:10px; }}
.legend span {{ display:inline-flex; align-items:center; gap:5px; }}
.line {{ width:18px; height:3px; border-radius:2px; display:inline-block; }} .dot {{ width:10px; height:10px; border-radius:50%; display:inline-block; }}
.chart-area {{ position:relative; overflow:hidden; border-radius:7px; background:#0f172a; cursor:grab; }}
#chartCanvas {{ display:block; width:100%; }}
.table-wrap {{ max-height:650px; overflow:auto; }}
table {{ width:100%; border-collapse:collapse; font-size:12px; }}
th {{ background:#0f172a; color:#93c5fd; padding:9px 7px; position:sticky; top:0; text-align:left; border-bottom:1px solid #334155; z-index:1; }}
td {{ padding:8px 7px; border-bottom:1px solid #233044; color:#dbeafe; }}
tr.win td:nth-last-child(3), tr.win td:nth-last-child(2) {{ color:#4ade80; font-weight:700; }}
tr.loss td:nth-last-child(3), tr.loss td:nth-last-child(2) {{ color:#f87171; font-weight:700; }}
.note {{ color:#cbd5e1; border-left:4px solid #d97706; font-size:13px; }}
footer {{ text-align:center; color:#64748b; margin:24px 0 10px; font-size:11px; }}
@media(max-width:980px) {{ .stats {{ grid-template-columns:repeat(2,1fr); }} .decision {{ grid-template-columns:1fr; }} h1 {{ font-size:20px; }} table {{ font-size:11px; }} }}
</style>
</head>
<body>
<div class="container">
  <h1>BTC/USDT 趋势策略 V3 回测报告</h1>
  <p class="subtitle">日线定方向，4h 判断准备状态和震荡分，1h 收线触发买卖；支持做多和做空，并记录每笔止损、TP1、TP2。</p>
  <section class="decision">
    <div class="badge {action_class}">{latest['label']}</div>
    <div>
      <h2>当前预测：{latest['prediction']}，评分 {latest['score']:.0f}，震荡分 {latest['range_score']:.0f}</h2>
      <p>日线趋势：{latest['daily_trend']}。4h准备做多：{latest['h4_long']}，4h准备做空：{latest['h4_short']}。</p>
      <p>参考开仓价：${latest['entry_reference']:,.2f}，止损：${latest['stop']:,.2f}，TP1：${latest['tp1']:,.2f}，TP2：${latest['tp2']:,.2f}。</p>
    </div>
    <div class="mini">
      <div>震荡分越高越不适合开仓，默认超过 {result['args']['max_range_score']:.0f} 空仓。</div>
      <div>做多：上升趋势 + 4h准备 + 1h收线向上触发。</div>
      <div>做空：下跌趋势 + 4h准备 + 1h收线向下触发。</div>
    </div>
  </section>
  <section class="stats">
    <div class="stat"><div class="val">{money(metrics['end_equity'])}</div><div class="lbl">最终权益</div></div>
    <div class="stat"><div class="val {'green' if metrics['total_return'] >= 0 else 'red'}">{pct(metrics['total_return'])}</div><div class="lbl">总收益</div></div>
    <div class="stat"><div class="val {'green' if metrics['cagr'] >= 0 else 'red'}">{pct(metrics['cagr'])}</div><div class="lbl">年化</div></div>
    <div class="stat"><div class="val red">{pct(metrics['max_drawdown'])}</div><div class="lbl">最大回撤</div></div>
    <div class="stat"><div class="val">{metrics['trade_count']}</div><div class="lbl">交易次数</div></div>
    <div class="stat"><div class="val">{metrics['long_count']} / {metrics['short_count']}</div><div class="lbl">多 / 空</div></div>
    <div class="stat"><div class="val">{pct(metrics['win_rate'])}</div><div class="lbl">胜率</div></div>
    <div class="stat"><div class="val">{metrics['profit_factor']:.2f}</div><div class="lbl">利润因子</div></div>
  </section>
  <section class="stats">
    <div class="stat"><div class="val green">{pct(metrics['buy_hold_return'])}</div><div class="lbl">同周期现货持有</div></div>
    <div class="stat"><div class="val red">{pct(metrics['buy_hold_max_drawdown'])}</div><div class="lbl">现货最大回撤</div></div>
    <div class="stat"><div class="val">{metrics['avg_r']:.2f}</div><div class="lbl">平均 R</div></div>
    <div class="stat"><div class="val">{metrics['avg_score']:.0f}</div><div class="lbl">平均评分</div></div>
    <div class="stat"><div class="val">{metrics['avg_range_score']:.0f}</div><div class="lbl">平均震荡分</div></div>
    <div class="stat"><div class="val green">{pct(metrics['best_trade_pct'])}</div><div class="lbl">最大单笔盈利</div></div>
    <div class="stat"><div class="val red">{pct(metrics['worst_trade_pct'])}</div><div class="lbl">最大单笔亏损</div></div>
    <div class="stat"><div class="val">{pct(metrics['total_return'] / abs(metrics['buy_hold_return'])) if metrics['buy_hold_return'] else '0.00%'}</div><div class="lbl">策略/现货收益</div></div>
  </section>
  <div class="chart-wrap">
    <div class="chart-header">
      <div class="chart-title">蜡烛图 + 趋势线 + 买卖点 + 止损止盈</div>
      <div class="controls">
        <button onclick="setFrame('daily')" class="active" id="btnDaily">日线</button>
        <button onclick="setFrame('h4')" id="btnH4">4小时</button>
        <button onclick="setFrame('h1')" id="btnH1">1小时</button>
        <button onclick="setRange('all')">全部</button>
        <button onclick="setRange(720)">近720根</button>
        <button onclick="setRange(240)">近240根</button>
        <button onclick="toggleMA()">均线</button>
        <button onclick="togglePlans()">止损止盈</button>
      </div>
    </div>
    <div class="legend">
      <span><i class="line" style="background:#ef4444"></i>上升趋势</span>
      <span><i class="line" style="background:#22c55e"></i>下跌趋势</span>
      <span><i class="line" style="background:#94a3b8"></i>震荡</span>
      <span><i class="dot" style="background:#ef4444"></i>做多</span>
      <span><i class="dot" style="background:#22c55e"></i>做空/平仓</span>
      <span><i class="line" style="background:#f59e0b"></i>止损</span>
      <span><i class="line" style="background:#38bdf8"></i>TP1/TP2</span>
    </div>
    <div class="chart-area" id="chartArea"><canvas id="chartCanvas"></canvas></div>
  </div>
  <div class="note">当前默认是趋势收益优先配置：单笔风险 {result['args']['risk_per_trade']:.1%}，TP1={result['args']['tp1_r']:.1f}R，TP2={result['args']['tp2_r']:.1f}R，TP1平仓比例 {result['args']['tp1_close_fraction']:.0%}。TP1 触发后主要用于把止损推到保本，主仓继续跟随趋势；所以胜率可能不高，但平均 R 和总收益更重要。同周期现货持有收益更高，但它承受了 {pct(metrics['buy_hold_max_drawdown'])} 的最大回撤。</div>
  <div class="table-wrap">
    <table>
      <thead><tr><th>方向</th><th>预测/分数</th><th>入场时间</th><th>入场</th><th>止损</th><th>TP1</th><th>TP2</th><th>出场时间</th><th>出场</th><th>收益</th><th>R</th><th>原因</th></tr></thead>
      <tbody>{''.join(rows)}</tbody>
    </table>
  </div>
  <footer>Generated {datetime.now(tz=UTC).strftime('%Y-%m-%d %H:%M UTC')}</footer>
</div>
<script>
const PAYLOAD = {chart_json};
const canvas = document.getElementById('chartCanvas');
const ctx = canvas.getContext('2d');
const area = document.getElementById('chartArea');
const PAD = {{top:22,right:86,bottom:42,left:68}};
let frame = 'daily';
let viewStart = 0;
let viewEnd = PAYLOAD[frame].candles.length;
let showMA = true;
let showPlans = true;
function resize() {{
  const w = area.clientWidth;
  const h = Math.max(520, Math.min(760, window.innerHeight * 0.6));
  const r = window.devicePixelRatio || 1;
  canvas.width = w * r; canvas.height = h * r; canvas.style.width = w + 'px'; canvas.style.height = h + 'px';
  ctx.setTransform(r,0,0,r,0,0); canvas._w = w; canvas._h = h;
}}
function current() {{ return PAYLOAD[frame]; }}
function visible() {{ return current().candles.slice(viewStart, viewEnd); }}
function scaleFactory(vis) {{
  const W = canvas._w, H = canvas._h, plotW = W-PAD.left-PAD.right, plotH = H-PAD.top-PAD.bottom;
  let minP=Infinity,maxP=-Infinity;
  vis.forEach(d => {{ minP=Math.min(minP,d.l); maxP=Math.max(maxP,d.h); if(showMA) ['ma20','ma55','ma60','ma78','ma120','ema21'].forEach(k=>{{ if(d[k]!=null){{ minP=Math.min(minP,d[k]); maxP=Math.max(maxP,d[k]); }} }}); }});
  current().plans.forEach(p => {{ if(showPlans) ['entry','stop','tp1','tp2'].forEach(k=>{{ minP=Math.min(minP,p[k]); maxP=Math.max(maxP,p[k]); }}); }});
  const extra=(maxP-minP||1)*0.06; minP-=extra; maxP+=extra;
  return {{
    x: i => PAD.left + (i + .5) * (plotW / vis.length),
    y: p => PAD.top + (1 - (p-minP)/(maxP-minP)) * plotH,
    minP, maxP, plotW, plotH
  }};
}}
function drawLine(vis,key,color,s) {{
  ctx.strokeStyle=color; ctx.lineWidth=1.1; ctx.globalAlpha=.85; ctx.beginPath(); let on=false;
  vis.forEach((d,i)=>{{ if(d[key]==null) return; const x=s.x(i), y=s.y(d[key]); if(!on){{ctx.moveTo(x,y); on=true;}} else ctx.lineTo(x,y); }});
  ctx.stroke(); ctx.globalAlpha=1;
}}
function indexAt(time, candles) {{
  let best = 0;
  for(let i=0;i<candles.length;i++){{ if(candles[i].time<=time) best=i; else break; }}
  return best;
}}
function draw() {{
  const W=canvas._w,H=canvas._h, vis=visible(), all=current().candles;
  if(!vis.length) return;
  const s=scaleFactory(vis), candleW=s.plotW/vis.length, bodyW=Math.max(1,Math.min(10,candleW*.65));
  ctx.clearRect(0,0,W,H); ctx.fillStyle='#0f172a'; ctx.fillRect(0,0,W,H);
  ctx.strokeStyle='#223047'; ctx.fillStyle='#94a3b8'; ctx.font='11px sans-serif'; ctx.textAlign='right';
  for(let i=0;i<=6;i++){{ const p=s.maxP-(s.maxP-s.minP)*i/6, y=s.y(p); ctx.beginPath(); ctx.moveTo(PAD.left,y); ctx.lineTo(W-PAD.right,y); ctx.stroke(); ctx.fillText('$'+Math.round(p).toLocaleString(),W-8,y+4); }}
  ctx.textAlign='center'; const step=Math.max(1,Math.floor(vis.length/10)); for(let i=0;i<vis.length;i+=step) ctx.fillText(vis[i].date.slice(0,10),s.x(i),H-12);
  ctx.lineWidth=2.2; for(let i=1;i<vis.length;i++){{ ctx.strokeStyle=vis[i].trendColor||'#94a3b8'; ctx.beginPath(); ctx.moveTo(s.x(i-1),s.y(vis[i-1].c)); ctx.lineTo(s.x(i),s.y(vis[i].c)); ctx.stroke(); }}
  if(showMA) {{ drawLine(vis,'ma20','#f97316',s); drawLine(vis,'ma55','#a855f7',s); drawLine(vis,'ma60','#06b6d4',s); drawLine(vis,'ma78','#22c55e',s); drawLine(vis,'ma120','#ef4444',s); drawLine(vis,'ema21','#facc15',s); }}
  vis.forEach((d,i)=>{{ const x=s.x(i), up=d.c>=d.o, color=up?'#22c55e':'#ef4444'; ctx.strokeStyle=color; ctx.fillStyle=color; ctx.lineWidth=1; ctx.beginPath(); ctx.moveTo(x,s.y(d.h)); ctx.lineTo(x,s.y(d.l)); ctx.stroke(); const y1=s.y(d.o),y2=s.y(d.c); ctx.fillRect(x-bodyW/2,Math.min(y1,y2),bodyW,Math.max(1,Math.abs(y1-y2)));
    d.buy.forEach(m=>{{ ctx.fillStyle='#ef4444'; ctx.beginPath(); ctx.arc(x,s.y(m.price)+13,5,0,Math.PI*2); ctx.fill(); ctx.fillText('L '+m.score,x,s.y(m.price)+30); }});
    d.short.forEach(m=>{{ ctx.fillStyle='#22c55e'; ctx.beginPath(); ctx.arc(x,s.y(m.price)-13,5,0,Math.PI*2); ctx.fill(); ctx.fillText('S '+m.score,x,s.y(m.price)-20); }});
    d.sell.forEach(m=>{{ ctx.fillStyle='#e2e8f0'; ctx.beginPath(); ctx.arc(x,s.y(m.price),4,0,Math.PI*2); ctx.fill(); }});
  }});
  if(showPlans) {{
    current().plans.forEach(p=>{{ const a=indexAt(p.start,all), b=indexAt(p.end,all); if(b<viewStart||a>viewEnd) return; const x1=s.x(Math.max(0,a-viewStart)), x2=s.x(Math.min(vis.length-1,b-viewStart)); [['stop','#f59e0b'],['tp1','#38bdf8'],['tp2','#38bdf8']].forEach(([k,c])=>{{ ctx.strokeStyle=c; ctx.setLineDash(k==='stop'?[6,4]:[3,4]); ctx.beginPath(); ctx.moveTo(x1,s.y(p[k])); ctx.lineTo(x2,s.y(p[k])); ctx.stroke(); }}); ctx.setLineDash([]); }});
  }}
}}
function setFrame(f) {{ frame=f; viewStart=0; viewEnd=current().candles.length; document.getElementById('btnDaily').classList.toggle('active',f==='daily'); document.getElementById('btnH4').classList.toggle('active',f==='h4'); document.getElementById('btnH1').classList.toggle('active',f==='h1'); if(f==='h1') setRange(720); else draw(); }}
function setRange(n) {{ const len=current().candles.length; if(n==='all'){{viewStart=0;viewEnd=len;}} else {{viewStart=Math.max(0,len-n);viewEnd=len;}} draw(); }}
function toggleMA() {{ showMA=!showMA; draw(); }}
function togglePlans() {{ showPlans=!showPlans; draw(); }}
window.addEventListener('resize',()=>{{resize();draw();}});
resize(); draw();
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
    report = out_dir / "btc_trend_v3_report.html"
    alias = out_dir / "strategy_report_v3.html"
    latest_alias = out_dir / "strategy_report_latest.html"
    trades_path = out_dir / "btc_trend_v3_trades.csv"
    metrics_path = out_dir / "btc_trend_v3_metrics.json"
    generate_html(result, metrics, report)
    generate_html(result, metrics, alias)
    generate_html(result, metrics, latest_alias)
    write_trades_csv(result["trades"], trades_path)
    metrics_path.write_text(json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Report: {report}")
    print(f"Report alias: {alias}")
    print(f"Latest report: {latest_alias}")
    print(f"Trades: {trades_path}")
    print(f"Metrics: {metrics_path}")
    print(
        f"Trades={metrics['trade_count']} Long={metrics['long_count']} Short={metrics['short_count']} "
        f"Return={pct(metrics['total_return'])} MaxDD={pct(metrics['max_drawdown'])} "
        f"WinRate={pct(metrics['win_rate'])} PF={metrics['profit_factor']:.2f}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
