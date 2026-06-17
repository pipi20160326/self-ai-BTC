from __future__ import annotations

import json
import smtplib
import sys
import tempfile
import urllib.parse
import urllib.request
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from datetime import datetime

import db


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import backtest_btc_trend_v3 as strategy_v3  # noqa: E402


APP_DIR = Path(__file__).resolve().parent
INDEX_PATH = APP_DIR / "index.html"


DEFAULT_PARAMS = {
    "initial_cash": 100000,
    "risk_per_trade": 0.02,
    "max_notional_multiple": 1.0,
    "fee_rate": 0.0004,
    "slippage_rate": 0.0002,
    "min_score": 80,
    "max_range_score": 45,
    "cooldown_hours": 168,
    "atr_risk_mult": 1.8,
    "min_risk_pct": 0.02,
    "tp1_r": 1.0,
    "tp2_r": 3.0,
    "tp1_close_fraction": 0.0,
    "exit_at_tp2": False,
}


def avg_range(rows: list[dict], window: int) -> float:
    sample = rows[-window:] if rows else []
    if not sample:
        return 0.0
    return sum(float(row["high"]) - float(row["low"]) for row in sample) / len(sample)


def enrich_latest_plan(symbol: str, latest: dict) -> dict:
    enriched = dict(latest)
    entry = float(enriched.get("entry_reference") or 0)
    stop = float(enriched.get("stop") or 0)
    side = enriched.get("side")
    risk = abs(entry - stop)
    if not entry or not stop or not risk or side not in ("long", "short"):
        return enriched

    k15 = db.read_klines(symbol, "15m", 160)
    h4 = db.read_klines(symbol, "4h", 120)
    current_price = float((k15[-1] if k15 else {}).get("close") or entry)
    atr15 = avg_range(k15, 32) or risk * 0.35
    atr4 = avg_range(h4, 24) or risk
    recent15 = k15[-96:] if k15 else []
    recent4h = h4[-42:] if h4 else []
    near_high = max((float(row["high"]) for row in recent15), default=entry)
    near_low = min((float(row["low"]) for row in recent15), default=entry)
    swing_high = max((float(row["high"]) for row in recent4h), default=entry)
    swing_low = min((float(row["low"]) for row in recent4h), default=entry)

    if side == "long":
        tp1 = max(entry + risk * 1.05, near_high + atr15 * 0.25, entry + atr15 * 1.8)
        tp2 = max(tp1 + risk * 0.65, swing_high + atr4 * 0.45, entry + atr4 * 2.4)
        zone_low = max(stop, entry - risk * 0.18)
        zone_high = entry + risk * 0.28
        if current_price <= stop:
            plan_status = "信号失效"
            plan_note = "最新价格已经跌破这次计划止损，等待下一根1h重新给信号。"
            actionable = False
        elif current_price >= tp1:
            plan_status = "已错过买点"
            plan_note = "价格已经到达或越过TP1，当前不追多，等待回踩或下一次收线信号。"
            actionable = False
        elif current_price > zone_high:
            plan_status = "偏离买点"
            plan_note = "价格已经明显高于计划开仓区，追高性价比变差，优先等回踩。"
            actionable = False
        elif current_price < zone_low:
            plan_status = "等待重新确认"
            plan_note = "价格回落到计划区下沿以外但未破止损，需要新的1h收线确认。"
            actionable = False
        else:
            plan_status = "可观察开多"
            plan_note = "价格仍在计划开仓区内，可以按计划观察执行。"
            actionable = enriched.get("prediction") == "看多" and str(enriched.get("label", "")).startswith("准备")
        tp1_basis = "15m近端高点 + ATR缓冲，且至少覆盖本次结构风险。"
        tp2_basis = "4h波段高点 + 趋势ATR扩展，用来评估主趋势空间。"
    else:
        tp1 = min(entry - risk * 1.05, near_low - atr15 * 0.25, entry - atr15 * 1.8)
        tp2 = min(tp1 - risk * 0.65, swing_low - atr4 * 0.45, entry - atr4 * 2.4)
        zone_low = entry - risk * 0.28
        zone_high = min(stop, entry + risk * 0.18)
        if current_price >= stop:
            plan_status = "信号失效"
            plan_note = "最新价格已经上破这次计划止损，等待下一根1h重新给信号。"
            actionable = False
        elif current_price <= tp1:
            plan_status = "已错过做空点"
            plan_note = "价格已经到达或越过TP1，当前不追空，等待反抽或下一次收线信号。"
            actionable = False
        elif current_price < zone_low:
            plan_status = "偏离做空点"
            plan_note = "价格已经明显低于计划开仓区，追空性价比变差，优先等反抽。"
            actionable = False
        elif current_price > zone_high:
            plan_status = "等待重新确认"
            plan_note = "价格反抽到计划区上沿以外但未破止损，需要新的1h收线确认。"
            actionable = False
        else:
            plan_status = "可观察开空"
            plan_note = "价格仍在计划开仓区内，可以按计划观察执行。"
            actionable = enriched.get("prediction") == "看空" and str(enriched.get("label", "")).startswith("准备")
        tp1_basis = "15m近端低点 - ATR缓冲，且至少覆盖本次结构风险。"
        tp2_basis = "4h波段低点 - 趋势ATR扩展，用来评估主趋势空间。"

    if not str(enriched.get("label", "")).startswith("准备"):
        actionable = False
        if plan_status.startswith("可观察"):
            plan_status = "尚未触发"
            plan_note = "方向有倾向，但1h收线触发条件还不完整，先观察不追单。"

    enriched.update(
        {
            "current_price": current_price,
            "entry_zone_low": min(zone_low, zone_high),
            "entry_zone_high": max(zone_low, zone_high),
            "tp1": tp1,
            "tp2": tp2,
            "rr1": abs(tp1 - entry) / risk if risk else 0,
            "rr2": abs(tp2 - entry) / risk if risk else 0,
            "tp1_basis": tp1_basis,
            "tp2_basis": tp2_basis,
            "plan_status": plan_status,
            "plan_note": plan_note,
            "actionable": bool(actionable),
        }
    )
    return enriched


def to_json_bytes(payload: object) -> bytes:
    return json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")


def trade_for_api(trade: dict) -> dict:
    return {
        "side": trade["side"],
        "prediction": trade["prediction"],
        "entry_time": trade["entry_time"],
        "entry_time_text": strategy_v3.iso(trade["entry_time"]),
        "entry_price": trade["entry_price"],
        "stop": trade["stop"],
        "final_stop": trade["final_stop"],
        "tp1": trade["tp1"],
        "tp2": trade["tp2"],
        "exit_time": trade["exit_time"],
        "exit_time_text": strategy_v3.iso(trade["exit_time"]),
        "exit_price": trade["exit_price"],
        "score": trade["score"],
        "range_score": trade["range_score"],
        "pnl_cash": trade["pnl_cash"],
        "pnl_pct": trade["pnl_pct"],
        "r": trade["r"],
        "reason": trade["reason"],
        "setup": trade["setup"],
    }


TREND_STATE_TEXT = {
    "up": "上升趋势，做多/持有为主",
    "down": "下跌趋势，做空或卖出等待为主",
    "range": "震荡/过渡，空仓降低磨损",
}


def detect_trend_transition(result: dict) -> dict:
    rows = result.get("h1") or []
    if len(rows) < 2:
        return {"changed": False, "reason": "1h数据不足，无法判断趋势转换"}

    prev = rows[-2]
    last = rows[-1]
    from_state = prev.get("trend_state") or "range"
    to_state = last.get("trend_state") or "range"
    changed = to_state in ("up", "down") and from_state != to_state
    if from_state == "range":
        change_kind = "range_breakout"
    elif {from_state, to_state} == {"up", "down"}:
        change_kind = "reversal"
    else:
        change_kind = "none"
    return {
        "changed": changed,
        "change_kind": change_kind,
        "time": last.get("close_time"),
        "time_text": strategy_v3.iso(last.get("close_time")) if last.get("close_time") else "-",
        "from_state": from_state,
        "to_state": to_state,
        "from_label": prev.get("trend_label") or TREND_STATE_TEXT.get(from_state, from_state),
        "to_label": last.get("trend_label") or TREND_STATE_TEXT.get(to_state, to_state),
        "state_text": TREND_STATE_TEXT.get(to_state, "未知趋势"),
        "basis": "日线 MA20/MA60/MA120 方向过滤 + 4h EMA21/MA20/MA60/RSI 准备状态合成；只在 1h 收线确认后切换。",
        "reason": "上一根1h合成趋势为震荡，最新1h收线转为多头/空头" if changed else "最新1h没有从震荡切到多头/空头",
    }


def run_backtest(symbol: str, params: dict, persist: bool = True) -> dict:
    runtime_dir = ROOT / "backtest_reports" / "db_runtime" / symbol.lower()
    db.export_csvs(symbol, runtime_dir)
    full_params = dict(DEFAULT_PARAMS)
    full_params.update(params or {})
    args = SimpleNamespace(symbol=symbol.upper(), data_dir=str(runtime_dir), out_dir=str(ROOT / "backtest_reports"), **full_params)
    result = strategy_v3.run_backtest(args)
    metrics = strategy_v3.compute_metrics(result)
    latest = enrich_latest_plan(symbol, result["latest_context"])
    trend_transition = detect_trend_transition(result)
    run_id = db.save_backtest(symbol, vars(args), metrics, latest, result["trades"]) if persist else None
    return {
        "run_id": run_id,
        "params": result.get("args", vars(args)),
        "metrics": metrics,
        "latest": latest,
        "trend_transition": trend_transition,
        "open_position": result["open_position"],
        "trades": [trade_for_api(t) for t in result["trades"]],
    }


def send_email(config: dict, subject: str, body: str) -> None:
    email_cfg = config.get("email") or {}
    if not email_cfg.get("enabled"):
        return
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = email_cfg.get("from") or email_cfg.get("username")
    msg["To"] = email_cfg.get("to")
    msg.set_content(body)
    with smtplib.SMTP(email_cfg["smtp_host"], int(email_cfg.get("smtp_port", 587)), timeout=20) as smtp:
        if email_cfg.get("starttls", True):
            smtp.starttls()
        if email_cfg.get("username"):
            smtp.login(email_cfg["username"], email_cfg.get("password", ""))
        smtp.send_message(msg)


def send_dingtalk(config: dict, text: str) -> None:
    ding = config.get("dingtalk") or {}
    webhook = ding.get("webhook")
    if not ding.get("enabled") or not webhook:
        return
    payload = json.dumps({"msgtype": "text", "text": {"content": text}}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(webhook, data=payload, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=20) as response:
        raw = response.read().decode("utf-8", errors="replace")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = {}
    if data.get("errcode") not in (None, 0):
        raise RuntimeError(data.get("errmsg") or raw)


def send_test_notification(symbol: str) -> dict:
    config = db.load_notification_settings()
    now_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    message = (
        f"time test | {symbol.upper()} 策略平台钉钉测试\n"
        f"time: {now_text}\n"
        "如果你能看到这条消息，说明 webhook、关键词 time、网络都已通过。"
    )
    sent_channels: list[str] = []
    errors: dict[str, str] = {}
    try:
        if (config.get("email") or {}).get("enabled"):
            send_email(config, f"{symbol.upper()} 策略平台测试 time", message)
            sent_channels.append("email")
    except Exception as exc:
        errors["email"] = str(exc)
    try:
        if (config.get("dingtalk") or {}).get("enabled"):
            send_dingtalk(config, message)
            sent_channels.append("dingtalk")
    except Exception as exc:
        errors["dingtalk"] = str(exc)
    if not sent_channels and not errors:
        errors["config"] = "未启用邮箱或钉钉通知"
    return {"sent": bool(sent_channels), "channels": sent_channels, "errors": errors, "message": message}


def is_quiet_hours() -> bool:
    hour = datetime.now().hour
    return hour >= 23 or hour < 7


def maybe_send_alert(symbol: str, latest: dict) -> dict:
    if latest.get("prediction") not in ("看多", "看空"):
        return {"sent": False, "reason": "当前不是明确做多/做空信号"}
    if is_quiet_hours():
        return {"sent": False, "reason": "夜间静默 23:00-07:00，只同步数据不推送"}
    if not latest.get("actionable"):
        return {"sent": False, "reason": latest.get("plan_note") or "当前信号不在可执行开仓区"}
    config = db.load_notification_settings()
    if not any((config.get(channel) or {}).get("enabled") for channel in ("email", "dingtalk")):
        return {"sent": False, "reason": "未启用邮箱或钉钉通知"}
    side = "long" if latest["prediction"] == "看多" else "short"
    signal_time = int(latest["time"])
    message = (
        f"time signal | {symbol} 1h收线信号: {latest['prediction']} / {latest['label']} / "
        f"评分 {latest['score']:.0f} / 参考价 {latest['entry_reference']:.2f} / "
        f"止损 {latest['stop']:.2f} / TP1 {latest['tp1']:.2f} / TP2 {latest['tp2']:.2f}"
    )
    sent_channels: list[str] = []
    with db.connect() as conn, conn.cursor() as cur:
        for channel in ("email", "dingtalk"):
            if not (config.get(channel) or {}).get("enabled"):
                continue
            try:
                cur.execute(
                    """
                    INSERT INTO sent_alerts (symbol, signal_time_ms, channel, side, score, message)
                    VALUES (%s,%s,%s,%s,%s,%s)
                    """,
                    (symbol.upper(), signal_time, channel, side, latest["score"], message),
                )
                if channel == "email":
                    send_email(config, f"{symbol} 策略信号 {latest['prediction']}", message)
                else:
                    send_dingtalk(config, message)
                sent_channels.append(channel)
            except Exception:
                conn.rollback()
                continue
        conn.commit()
    if not sent_channels:
        return {"sent": False, "channels": [], "reason": "通知发送失败，请检查邮箱或钉钉配置", "message": message}
    return {"sent": True, "channels": sent_channels, "message": message}


def maybe_send_trend_transition(symbol: str, transition: dict) -> dict:
    if not transition.get("changed"):
        return {"sent": False, "reason": transition.get("reason") or "没有趋势转换"}
    if is_quiet_hours():
        return {"sent": False, "reason": "夜间静默 23:00-07:00，只同步数据不推送"}
    config = db.load_notification_settings()
    ding = config.get("dingtalk") or {}
    if not ding.get("enabled"):
        return {"sent": False, "reason": "未启用钉钉通知"}

    signal_time = int(transition["time"])
    to_state = transition.get("to_state") or "range"
    side = "trend_up" if to_state == "up" else "trend_down" if to_state == "down" else "trend"
    message = (
        f"time trend | {symbol} 趋势转换: {transition.get('from_label')} -> {transition.get('to_label')}\n"
        f"time: {transition.get('time_text')}\n"
        f"状态: {transition.get('state_text')}\n"
        f"判断: {transition.get('basis')}"
    )
    with db.connect() as conn, conn.cursor() as cur:
        try:
            cur.execute(
                """
                INSERT INTO sent_alerts (symbol, signal_time_ms, channel, side, score, message)
                VALUES (%s,%s,%s,%s,%s,%s)
                """,
                (symbol.upper(), signal_time, "dingtalk_trend", side, 0, message),
            )
            send_dingtalk(config, message)
            conn.commit()
        except Exception:
            conn.rollback()
            return {"sent": False, "channels": [], "reason": "趋势转换通知已发送过或发送失败", "message": message}
    return {"sent": True, "channels": ["dingtalk"], "message": message}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        print("[web]", fmt % args)

    def send_json(self, payload: object, status: int = 200) -> None:
        data = to_json_bytes(payload)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if not length:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        try:
            if parsed.path == "/":
                data = INDEX_PATH.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif parsed.path == "/api/symbols":
                self.send_json({"symbols": db.list_symbols()})
            elif parsed.path == "/api/symbol-status":
                symbol = query.get("symbol", ["BTCUSDT"])[0].upper()
                self.send_json(db.symbol_status(symbol))
            elif parsed.path == "/api/klines":
                symbol = query.get("symbol", ["BTCUSDT"])[0].upper()
                interval = query.get("interval", ["1h"])[0]
                limit = int(query.get("limit", ["1000"])[0])
                before_raw = query.get("before", [None])[0]
                before = int(before_raw) if before_raw else None
                self.send_json({"symbol": symbol, "interval": interval, "klines": db.read_klines(symbol, interval, limit, before)})
            elif parsed.path == "/api/klines-window":
                symbol = query.get("symbol", ["BTCUSDT"])[0].upper()
                interval = query.get("interval", ["1h"])[0]
                center = int(query.get("center", ["0"])[0])
                limit = int(query.get("limit", ["520"])[0])
                self.send_json({"symbol": symbol, "interval": interval, "klines": db.read_klines_window(symbol, interval, center, limit)})
            elif parsed.path == "/api/notifications":
                self.send_json({"config": db.load_notification_settings()})
            else:
                self.send_json({"error": "not found"}, 404)
        except Exception as exc:
            self.send_json({"error": str(exc)}, 500)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        try:
            payload = self.read_json()
            if parsed.path == "/api/symbols":
                symbol = payload.get("symbol", "").upper().strip()
                if not symbol:
                    self.send_json({"error": "symbol required"}, 400)
                    return
                db.upsert_symbol(symbol)
                self.send_json({"ok": True, "symbol": symbol})
            elif parsed.path == "/api/update":
                symbol = payload.get("symbol", "BTCUSDT").upper()
                intervals = payload.get("intervals") or list(db.INTERVALS)
                summaries = db.update_from_rest(symbol, intervals)
                self.send_json({"ok": True, "symbol": symbol, "summaries": summaries})
            elif parsed.path == "/api/backtest":
                symbol = payload.get("symbol", "BTCUSDT").upper()
                result = run_backtest(symbol, payload.get("params") or {})
                self.send_json(result)
            elif parsed.path == "/api/predict":
                symbol = payload.get("symbol", "BTCUSDT").upper()
                update_first = bool(payload.get("update_first"))
                if update_first:
                    db.update_from_rest(symbol, payload.get("intervals") or ["1h", "4h", "1d"])
                result = run_backtest(symbol, payload.get("params") or {}, persist=False)
                self.send_json(
                    {
                        "ok": True,
                        "symbol": symbol,
                        "latest": result["latest"],
                        "trend_transition": result["trend_transition"],
                        "open_position": result["open_position"],
                        "metrics": result["metrics"],
                    }
                )
            elif parsed.path == "/api/notifications":
                db.save_notification_settings(payload)
                self.send_json({"ok": True})
            elif parsed.path == "/api/test-notification":
                symbol = payload.get("symbol", "BTCUSDT").upper()
                self.send_json({"ok": True, "result": send_test_notification(symbol)})
            elif parsed.path == "/api/check-alert":
                symbol = payload.get("symbol", "BTCUSDT").upper()
                if payload.get("update_first"):
                    db.update_from_rest(symbol, payload.get("intervals") or list(db.INTERVALS))
                result = run_backtest(symbol, payload.get("params") or {}, persist=False)
                alert = maybe_send_alert(symbol, result["latest"])
                trend_alert = maybe_send_trend_transition(symbol, result["trend_transition"])
                self.send_json(
                    {
                        "ok": True,
                        "latest": result["latest"],
                        "trend_transition": result["trend_transition"],
                        "alert": alert,
                        "trend_alert": trend_alert,
                    }
                )
            else:
                self.send_json({"error": "not found"}, 404)
        except Exception as exc:
            self.send_json({"error": str(exc)}, 500)


def main() -> int:
    db.init_db()
    host = "127.0.0.1"
    port = 8765
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"Strategy platform: http://{host}:{port}")
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
