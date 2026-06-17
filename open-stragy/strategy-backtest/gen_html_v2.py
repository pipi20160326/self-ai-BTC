#!/usr/bin/env python3
"""生成交互式HTML回测报告 - 蜡烛图+趋势线+买卖信号"""
import pandas as pd
import numpy as np
import json

# ===== 1. 加载数据 =====
df = pd.read_csv('data/BTCUSDT_1d.csv')
df['datetime'] = pd.to_datetime(df['datetime'])
df = df.sort_values('datetime').reset_index(drop=True)

# 均线
df['ma20'] = df['close'].rolling(window=20).mean()
df['ma55'] = df['close'].rolling(window=55).mean()
df['ma60'] = df['close'].rolling(window=60).mean()
df['ma78'] = df['close'].rolling(window=78).mean()
df['ma120'] = df['close'].rolling(window=120).mean()

# 趋势线: SMA20 vs SMA60
df['trend'] = 0
df.loc[df['ma20'] > df['ma60'], 'trend'] = 1   # 偏多
df.loc[df['ma20'] < df['ma60'], 'trend'] = -1  # 偏空

# 确认趋势: 连续3根一致
confirmed = np.zeros(len(df), dtype=int)
for i in range(2, len(df)):
    if df['trend'].iloc[i] == df['trend'].iloc[i-1] == df['trend'].iloc[i-2]:
        confirmed[i] = df['trend'].iloc[i]
    else:
        confirmed[i] = confirmed[i-1] if i > 0 else 0
df['confirmed_trend'] = confirmed

# 趋势颜色: 上升=红色(涨), 下降=绿色(跌) - 符合中国市场习惯
df['trend_color'] = 'gray'
df.loc[df['confirmed_trend'] == 1, 'trend_color'] = '#ef4444'   # 红色=上升
df.loc[df['confirmed_trend'] == -1, 'trend_color'] = '#22c55e'  # 绿色=下降

# 加载交易记录
trades_df = pd.read_csv('data/trades_ma20_60_120_vegas.csv')
trades_df['entry_date'] = pd.to_datetime(trades_df['entry_date'])
trades_df['exit_date'] = pd.to_datetime(trades_df['exit_date'])

# 标记买卖点
df['signal'] = ''
for _, t in trades_df.iterrows():
    mask_b = df['datetime'].dt.date == t['entry_date'].date()
    if mask_b.any():
        df.loc[mask_b, 'signal'] = 'BUY'
    mask_s = df['datetime'].dt.date == t['exit_date'].date()
    if mask_s.any():
        df.loc[mask_s, 'signal'] = 'SELL'

# ===== 2. 准备JSON数据 =====
candle_data = []
for i in range(len(df)):
    r = df.iloc[i]
    candle_data.append({
        'idx': i,
        'date': r['datetime'].strftime('%Y-%m-%d'),
        'o': round(float(r['open']), 2),
        'h': round(float(r['high']), 2),
        'l': round(float(r['low']), 2),
        'c': round(float(r['close']), 2),
        'signal': r['signal'],
        'trend_color': r['trend_color'],
        'ma20': round(float(r['ma20']), 2) if not np.isnan(r['ma20']) else None,
        'ma55': round(float(r['ma55']), 2) if not np.isnan(r['ma55']) else None,
        'ma60': round(float(r['ma60']), 2) if not np.isnan(r['ma60']) else None,
        'ma78': round(float(r['ma78']), 2) if not np.isnan(r['ma78']) else None,
        'ma120': round(float(r['ma120']), 2) if not np.isnan(r['ma120']) else None,
    })

# 统计
winning = trades_df[trades_df['pnl_pct'] > 0]
losing = trades_df[trades_df['pnl_pct'] <= 0]
total_pnl = trades_df['pnl_pct'].sum()
avg_win = winning['pnl_pct'].mean() if len(winning) > 0 else 0
avg_loss = abs(losing['pnl_pct'].mean()) if len(losing) > 0 else 0
avg_hold = trades_df['days_held'].mean()
max_dd = trades_df['pnl_pct'].min()

with open('data/chart_data_v2.json', 'w') as f:
    json.dump(candle_data, f)

# 交易表格
trades_rows = ''
for _, t in trades_df.iterrows():
    cls = 'win' if t['pnl_pct'] > 0 else 'loss'
    trades_rows += f'<tr class="{cls}">'
    trades_rows += f'<td>{t.entry_date.strftime("%Y-%m-%d")}</td>'
    trades_rows += f'<td>${t.entry_price:,.2f}</td>'
    trades_rows += f'<td>{t.exit_date.strftime("%Y-%m-%d")}</td>'
    trades_rows += f'<td>${t.exit_price:,.2f}</td>'
    trades_rows += f'<td>{t.reason}</td>'
    trades_rows += f'<td>{t.days_held}天</td>'
    trades_rows += f'<td>{t.pnl_pct:+.2f}%</td>'
    trades_rows += '</tr>\n'

# 信号列表
signals_html = ''
for c in candle_data:
    if c['signal'] == 'BUY':
        signals_html += f'<span style="color:#ef4444;font-weight:bold;">🔴 BUY ${c["c"]:,.0f} ({c["date"]})</span> '
    elif c['signal'] == 'SELL':
        signals_html += f'<span style="color:#22c55e;font-weight:bold;">🟢 SELL ${c["c"]:,.0f} ({c["date"]})</span> '

# ===== 3. 生成HTML =====
html = f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>BTC MA20/60/120 + 维加斯隧道 策略回测</title>
<style>
* {{ margin:0;padding:0;box-sizing:border-box; }}
body {{ font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;background:#0a0e17;color:#e2e8f0;line-height:1.6; }}
.container {{ max-width:1500px;margin:0 auto;padding:15px; }}
h1 {{ text-align:center;color:#60a5fa;font-size:24px;margin:15px 0; }}
.subtitle {{ text-align:center;color:#64748b;margin-bottom:15px;font-size:13px; }}

/* 统计卡片 */
.stats {{ display:flex;gap:10px;justify-content:center;flex-wrap:wrap;margin:15px 0; }}
.stat {{ background:#1e293b;border:1px solid #334155;border-radius:8px;padding:12px 18px;text-align:center;min-width:120px;flex:1;max-width:180px; }}
.stat .val {{ font-size:22px;font-weight:bold;color:#60a5fa; }}
.stat .val.green {{ color:#22c55e; }}
.stat .val.red {{ color:#ef4444; }}
.stat .lbl {{ font-size:11px;color:#94a3b8;margin-top:2px; }}

/* 图表容器 */
.chart-wrap {{ background:#1e293b;border:1px solid #334155;border-radius:10px;padding:15px;margin:15px 0;position:relative;overflow:hidden; }}
.chart-header {{ display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;flex-wrap:wrap;gap:8px; }}
.chart-title {{ font-size:16px;color:#93c5fd;font-weight:600; }}
.chart-controls button {{ background:#334155;border:1px solid #475569;color:#e2e8f0;padding:5px 14px;border-radius:5px;cursor:pointer;font-size:12px;transition:all .2s; }}
.chart-controls button:hover {{ background:#475569; }}
.chart-controls button.active {{ background:#2563eb;border-color:#3b82f6; }}

/* 图表区域 - 可缩放 */
.chart-area {{ position:relative;overflow:hidden;cursor:grab;border-radius:6px;background:#0f172a; }}
.chart-area:active {{ cursor:grabbing; }}
#chartCanvas {{ display:block; }}

/* 图例 */
.legend {{ display:flex;gap:15px;flex-wrap:wrap;margin:10px 0;font-size:12px; }}
.legend-item {{ display:flex;align-items:center;gap:5px; }}
.legend-dot {{ width:16px;height:3px;border-radius:2px; }}
.legend-dot.circle {{ width:10px;height:10px;border-radius:50%; }}

/* 信号列表 */
.signals-list {{ background:#1e293b;border:1px solid #334155;border-radius:10px;padding:12px;margin:15px 0;max-height:200px;overflow-y:auto;font-size:13px;line-height:2.2;word-break:break-all; }}

/* 表格 */
.table-wrap {{ background:#1e293b;border:1px solid #334155;border-radius:10px;padding:15px;margin:15px 0;max-height:600px;overflow-y:auto; }}
table {{ width:100%;border-collapse:collapse;font-size:12px; }}
th {{ background:#0f172a;color:#60a5fa;padding:10px 8px;text-align:left;position:sticky;top:0;z-index:1;border-bottom:2px solid #334155; }}
td {{ padding:8px;border-bottom:1px solid #1e293b; }}
tr:hover {{ background:#1e293b; }}
tr.win td:last-child {{ color:#22c55e;font-weight:bold; }}
tr.loss td:last-child {{ color:#ef4444;font-weight:bold; }}

footer {{ text-align:center;color:#475569;margin:30px 0 15px;font-size:11px; }}

/* 响应式 */
@media(max-width:768px) {{
    h1 {{ font-size:18px; }}
    .stat .val {{ font-size:16px; }}
    .stat {{ min-width:80px;padding:8px 10px; }}
    table {{ font-size:10px; }}
    th,td {{ padding:5px 3px; }}
}}
</style>
</head>
<body>
<div class="container">
<h1>BTC/USDT MA20/60/120 + 维加斯隧道 策略回测</h1>
<p class="subtitle">数据范围: {df['datetime'].iloc[0].strftime("%Y-%m-%d")} ~ {df['datetime'].iloc[-1].strftime("%Y-%m-%d")} | 共 {len(df)} 根日线</p>

<!-- 统计卡片 -->
<div class="stats">
<div class="stat"><div class="val">{len(trades_df)}</div><div class="lbl">总交易</div></div>
<div class="stat"><div class="val green">{len(winning)}</div><div class="lbl">盈利</div></div>
<div class="stat"><div class="val red">{len(losing)}</div><div class="lbl">亏损</div></div>
<div class="stat"><div class="val">{len(winning)/len(trades_df)*100:.1f}%</div><div class="lbl">胜率</div></div>
<div class="stat"><div class="val green">{total_pnl:+.1f}%</div><div class="lbl">总盈亏</div></div>
<div class="stat"><div class="val">{avg_hold:.0f}天</div><div class="lbl">平均持仓</div></div>
<div class="stat"><div class="val red">{max_dd:+.1f}%</div><div class="lbl">最大单笔亏损</div></div>
</div>

<!-- 图表 -->
<div class="chart-wrap">
<div class="chart-header">
<span class="chart-title">📈 日线蜡烛图 + 趋势线 + 均线</span>
<div class="chart-controls">
<button onclick="resetZoom()">重置</button>
<button onclick="setRange('all')">全部</button>
<button onclick="setRange(365)">1年</button>
<button onclick="setRange(180)">半年</button>
<button onclick="setRange(90)">3月</button>
<button onclick="toggleMA()">均线开关</button>
<button onclick="toggleTrend()">趋势线开关</button>
</div>
</div>
<div class="legend">
<div class="legend-item"><div class="legend-dot" style="background:#ffd700"></div>收盘价</div>
<div class="legend-item"><div class="legend-dot" style="background:#ef4444"></div>趋势线(红=上升)</div>
<div class="legend-item"><div class="legend-dot" style="background:#22c55e"></div>趋势线(绿=下降)</div>
<div class="legend-item"><div class="legend-dot circle" style="background:#ef4444"></div>买入</div>
<div class="legend-item"><div class="legend-dot circle" style="background:#22c55e"></div>卖出</div>
<div class="legend-item"><div class="legend-dot" style="background:#ffa500"></div>MA20</div>
<div class="legend-item"><div class="legend-dot" style="background:#9b59b6"></div>MA55</div>
<div class="legend-item"><div class="legend-dot" style="background:#00bcd4"></div>MA60</div>
<div class="legend-item"><div class="legend-dot" style="background:#2ecc71"></div>MA78</div>
<div class="legend-item"><div class="legend-dot" style="background:#e74c3c"></div>MA120</div>
</div>
<div class="chart-area" id="chartArea">
<canvas id="chartCanvas"></canvas>
</div>
</div>

<!-- 信号列表 -->
<div class="signals-list">
{signals_html}
</div>

<!-- 交易明细 -->
<div class="table-wrap">
<div style="margin-bottom:10px;font-size:14px;color:#93c5fd;font-weight:600;">📊 交易明细 ({len(trades_df)}笔)</div>
<table>
<thead><tr><th>入场日期</th><th>入场价</th><th>出场日期</th><th>出场价</th><th>原因</th><th>持仓</th><th>盈亏</th></tr></thead>
<tbody>{trades_rows}</tbody>
</table>
</div>

<footer>MA20/60/120 + 维加斯隧道策略 | 买入: 多头排列+维加斯上方 | 卖出: 跌破MA20止损 | 生成: 2026-06-16</footer>
</div>

<script>
const DATA = {json.dumps(candle_data)};
const canvas = document.getElementById('chartCanvas');
const ctx = canvas.getContext('2d');
const area = document.getElementById('chartArea');

// 视图状态
let viewStart = 0, viewEnd = DATA.length;
let showMA = true, showTrend = true;
let isDragging = false, dragStartX = 0, dragStartView = 0;

const PADDING = {{top:20, right:80, bottom:40, left:70}};
const MIN_CANDLE = 3;

function init() {{
    resize();
    draw();
    window.addEventListener('resize', () => {{ resize(); draw(); }});
}}

function resize() {{
    const w = area.clientWidth;
    const h = Math.max(500, Math.min(700, window.innerHeight * 0.55));
    canvas.width = w * devicePixelRatio;
    canvas.height = h * devicePixelRatio;
    canvas.style.width = w + 'px';
    canvas.style.height = h + 'px';
    ctx.scale(devicePixelRatio, devicePixelRatio);
    canvas._W = w;
    canvas._H = h;
}}

function getVisible() {{ return DATA.slice(viewStart, viewEnd); }}

function draw() {{
    const W = canvas._W, H = canvas._H;
    const vis = getVisible();
    if (!vis.length) return;
    
    const n = vis.length;
    const cW = W - PADDING.left - PADDING.right;
    const cH = H - PADDING.top - PADDING.bottom;
    const candleW = cW / n;
    const bodyW = Math.max(1, Math.min(12, candleW * 0.65));
    
    // 价格范围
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
    const pRange = maxP - minP || 1;
    minP -= pRange * 0.05;
    maxP += pRange * 0.05;
    
    const scaleP = p => PADDING.top + (1 - (p - minP) / (maxP - minP)) * cH;
    const scaleX = i => PADDING.left + (i + 0.5) * candleW;
    
    // 清空
    ctx.clearRect(0, 0, W, H);
    
    // 背景网格
    ctx.strokeStyle = '#1e293b';
    ctx.lineWidth = 0.5;
    const gridLines = 6;
    for (let i = 0; i <= gridLines; i++) {{
        const p = maxP - (maxP - minP) * (i / gridLines);
        const y = scaleP(p);
        ctx.beginPath(); ctx.moveTo(PADDING.left, y); ctx.lineTo(W - PADDING.right, y); ctx.stroke();
        ctx.fillStyle = '#64748b'; ctx.font = '11px sans-serif'; ctx.textAlign = 'right';
        ctx.fillText('$' + Math.round(p).toLocaleString(), W - 5, y + 4);
    }}
    
    // X轴日期
    ctx.textAlign = 'center';
    const months = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
    const step = Math.max(1, Math.floor(n / 12));
    for (let i = 0; i < n; i += step) {{
        const d = new Date(vis[i].date);
        ctx.fillText(d.getFullYear() + '-' + months[d.getMonth()], scaleX(i), H - 8);
    }}
    
    // 趋势线
    if (showTrend) {{
        ctx.strokeStyle = '#ef4444';
        ctx.lineWidth = 2;
        ctx.beginPath();
        let started = false;
        vis.forEach((d, i) => {{
            if (d.trend_color === '#ef4444' || d.trend_color === '#22c55e') {{
                const y = scaleP((d.h + d.l) / 2);
                if (!started) {{ ctx.moveTo(scaleX(i), y); started = true; }}
                else ctx.lineTo(scaleX(i), y);
            }}
        }});
        ctx.stroke();
        
        ctx.strokeStyle = '#22c55e';
        ctx.lineWidth = 2;
        ctx.beginPath();
        started = false;
        vis.forEach((d, i) => {{
            if (d.trend_color === '#22c55e') {{
                const y = scaleP((d.h + d.l) / 2);
                if (!started) {{ ctx.moveTo(scaleX(i), y); started = true; }}
                else ctx.lineTo(scaleX(i), y);
            }}
        }});
        ctx.stroke();
    }}
    
    // 均线
    if (showMA) {{
        const maKeys = [
            ['ma20', '#ffa500'], ['ma55', '#9b59b6'], ['ma60', '#00bcd4'],
            ['ma78', '#2ecc71'], ['ma120', '#e74c3c']
        ];
        maKeys.forEach(([key, color]) => {{
            ctx.strokeStyle = color;
            ctx.lineWidth = 1;
            ctx.globalAlpha = 0.7;
            ctx.beginPath();
            let started = false;
            vis.forEach((d, i) => {{
                if (d[key] !== null) {{
                    const y = scaleP(d[key]);
                    if (!started) {{ ctx.moveTo(scaleX(i), y); started = true; }}
                    else ctx.lineTo(scaleX(i), y);
                }}
            }});
            ctx.stroke();
            ctx.globalAlpha = 1;
        }});
    }}
    
    // K线
    vis.forEach((d, i) => {{
        const x = scaleX(i);
        const bullish = d.c >= d.o;
        const color = bullish ? '#22c55e' : '#ef4444';
        
        // 影线
        ctx.strokeStyle = color;
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(x, scaleP(d.h));
        ctx.lineTo(x, scaleP(d.l));
        ctx.stroke();
        
        // 实体
        const oY = scaleP(d.o), cY = scaleP(d.c);
        const top = Math.min(oY, cY);
        const bodyH = Math.max(Math.abs(oY - cY), 1);
        ctx.fillStyle = color;
        ctx.fillRect(x - bodyW/2, top, bodyW, bodyH);
    }});
    
    // 买卖信号
    vis.forEach((d, i) => {{
        const x = scaleX(i);
        if (d.signal === 'BUY') {{
            ctx.fillStyle = '#ef4444';
            ctx.beginPath();
            ctx.arc(x, scaleP(d.l) + 12, 5, 0, Math.PI * 2);
            ctx.fill();
            ctx.fillStyle = '#ef4444';
            ctx.font = 'bold 10px sans-serif';
            ctx.textAlign = 'center';
            ctx.fillText('BUY', x, scaleP(d.l) + 26);
        }}
        if (d.signal === 'SELL') {{
            ctx.fillStyle = '#22c55e';
            ctx.beginPath();
            ctx.arc(x, scaleP(d.h) - 12, 5, 0, Math.PI * 2);
            ctx.fill();
            ctx.fillStyle = '#22c55e';
            ctx.font = 'bold 10px sans-serif';
            ctx.textAlign = 'center';
            ctx.fillText('SELL', x, scaleP(d.h) - 18);
        }}
    }});
}}

// 交互
area.addEventListener('wheel', e => {{
    e.preventDefault();
    const zoomFactor = e.deltaY > 0 ? 1.15 : 0.87;
    const mid = (viewStart + viewEnd) / 2;
    const span = (viewEnd - viewStart) * zoomFactor;
    viewStart = Math.max(0, Math.round(mid - span/2));
    viewEnd = Math.min(DATA.length, Math.round(mid + span/2));
    if (viewEnd - viewStart < 10) {{ viewEnd = viewStart + 10; }}
    draw();
}}, {{ passive: false }});

area.addEventListener('mousedown', e => {{
    isDragging = true;
    dragStartX = e.offsetX || e.clientX - area.getBoundingClientRect().left;
    dragStartView = viewStart;
}});

area.addEventListener('mousemove', e => {{
    if (!isDragging) return;
    const dx = (e.offsetX || e.clientX - area.getBoundingClientRect().left) - dragStartX;
    const n = viewEnd - viewStart;
    const candleW = (canvas._W - PADDING.left - PADDING.right) / n;
    const shift = Math.round(-dx / candleW);
    const ns = Math.max(0, Math.min(DATA.length - n, dragStartView + shift));
    viewStart = ns;
    viewEnd = ns + n;
    draw();
}});

area.addEventListener('mouseup', () => {{ isDragging = false; }});
area.addEventListener('mouseleave', () => {{ isDragging = false; }});

// 触摸支持
let touchStartX = 0, touchSpan = 0;
area.addEventListener('touchstart', e => {{
    if (e.touches.length === 1) {{
        touchStartX = e.touches[0].clientX;
        touchSpan = viewEnd - viewStart;
    }}
}});
area.addEventListener('touchmove', e => {{
    if (e.touches.length === 1) {{
        e.preventDefault();
        const dx = e.touches[0].clientX - touchStartX;
        const n = canvas._W - PADDING.left - PADDING.right;
        const candleW = n / touchSpan;
        const shift = Math.round(-dx / candleW);
        const ns = Math.max(0, Math.min(DATA.length - touchSpan, touchSpan/2 + shift));
        viewStart = ns;
        viewEnd = ns + touchSpan;
        draw();
    }}
}}, {{ passive: false }});

// 缩放按钮
function resetZoom() {{ viewStart = 0; viewEnd = DATA.length; draw(); }}
function setRange(days) {{
    viewStart = Math.max(0, DATA.length - days);
    viewEnd = DATA.length;
    draw();
}}
function toggleMA() {{ showMA = !showMA; draw(); }}
function toggleTrend() {{ showTrend = !showTrend; draw(); }}

init();
</script>
</body>
</html>'''

with open('data/strategy_report_v2.html', 'w') as f:
    f.write(html)

import os
print(f'HTML报告已生成: data/strategy_report_v2.html ({os.path.getsize("data/strategy_report_v2.html")/1024:.1f} KB)')
print(f'总K线: {len(df)}, 买入信号: {sum(1 for c in candle_data if c["signal"]=="BUY")}, 卖出信号: {sum(1 for c in candle_data if c["signal"]=="SELL")}')
