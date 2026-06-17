#!/usr/bin/env python3
"""
BTC MA20/60/120 + 维加斯隧道策略回测
====================================
策略规则:
1. 买入条件:
   - MA20 > MA60 > MA120 (多头排列)
   - 收盘价 > MA55 且 收盘价 > MA78 (维加斯隧道之上)
   - 日线收盘买入
2. 卖出条件:
   - 收盘价跌破 MA20 止损
3. 持仓条件:
   - MA20 > MA60 > MA120 继续持有

数据来源: Binance 1d kline
"""

import pandas as pd
import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
from datetime import datetime, timedelta
import os
import sys

DATA_DIR = "/root/.openclaw/workspace/strategy-backtest/data"

# ============================================================
# 1. 加载数据
# ============================================================
print("=" * 80)
print("BTC MA20/60/120 + 维加斯隧道策略回测")
print("=" * 80)

df = pd.read_csv(f"{DATA_DIR}/BTCUSDT_1d.csv")
df['datetime'] = pd.to_datetime(df['datetime'])
df = df.sort_values('datetime').reset_index(drop=True)

print(f"\n数据范围: {df['datetime'].iloc[0].strftime('%Y-%m-%d')} 至 {df['datetime'].iloc[-1].strftime('%Y-%m-%d')}")
print(f"总K线数: {len(df)}")

# ============================================================
# 2. 计算均线
# ============================================================
# 日线级别均线
df['ma20'] = df['close'].rolling(window=20).mean()
df['ma55'] = df['close'].rolling(window=55).mean()  # 维加斯隧道
df['ma60'] = df['close'].rolling(window=60).mean()
df['ma78'] = df['close'].rolling(window=78).mean()  # 维加斯隧道
df['ma120'] = df['close'].rolling(window=120).mean()

# 删除前期NaN
df = df.dropna().reset_index(drop=True)
print(f"有效数据: {len(df)} 根K线 (去除均线预热期)")
print(f"回测起始: {df['datetime'].iloc[0].strftime('%Y-%m-%d')}")
print(f"回测结束: {df['datetime'].iloc[-1].strftime('%Y-%m-%d')}")

# ============================================================
# 3. 策略信号
# ============================================================
# 多头排列: MA20 > MA60 > MA120
df['bullish_arrangement'] = (df['ma20'] > df['ma60']) & (df['ma60'] > df['ma120'])

# 维加斯隧道之上: 收盘价 > MA55 且 收盘价 > MA78
df['above_vegas'] = (df['close'] > df['ma55']) & (df['close'] > df['ma78'])

# 买入信号: 多头排列 AND 维加斯之上 AND 前一天没有持仓
df['buy_signal'] = False
df['sell_signal'] = False

# 持仓状态跟踪
position = False  # True = 持仓中
entry_price = 0
entry_date = None
entry_reason = ''

trades = []
daily_pnl = []
portfolio_value = 100000  # 初始资金 10万

for i in range(len(df)):
    row = df.iloc[i]
    date = row['datetime']
    close = row['close']
    
    if position:
        # 持仓中
        # 检查止损: 收盘价跌破MA20
        if close < row['ma20']:
            # 卖出止损
            pnl = (close - entry_price) / entry_price * 100
            trades.append({
                'entry_date': entry_date,
                'entry_price': entry_price,
                'exit_date': date,
                'exit_price': close,
                'reason': '止损(跌破MA20)',
                'pnl_pct': pnl,
                'days_held': (date - entry_date).days,
                'entry_reason': entry_reason
            })
            portfolio_value += (close - entry_price) / entry_price * portfolio_value
            position = False
        else:
            # 继续持有
            daily_pnl.append({
                'date': date,
                'price': close,
                'unrealized_pnl': (close - entry_price) / entry_price * 100,
                'ma20': row['ma20'],
                'ma60': row['ma60'],
                'ma120': row['ma120'],
                'ma55': row['ma55'],
                'ma78': row['ma78'],
                'position': True
            })
    else:
        # 不在持仓中
        # 检查买入信号
        if row['bullish_arrangement'] and row['above_vegas']:
            # 买入
            position = True
            entry_price = close
            entry_date = date
            entry_reason = '多头排列+维加斯之上'
            portfolio_value -= close  # 扣除买入资金
            daily_pnl.append({
                'date': date,
                'price': close,
                'unrealized_pnl': 0,
                'ma20': row['ma20'],
                'ma60': row['ma60'],
                'ma120': row['ma120'],
                'ma55': row['ma55'],
                'ma78': row['ma78'],
                'position': True,
                'signal': 'BUY'
            })
        else:
            daily_pnl.append({
                'date': date,
                'price': close,
                'unrealized_pnl': 0,
                'ma20': row['ma20'],
                'ma60': row['ma60'],
                'ma120': row['ma120'],
                'ma55': row['ma55'],
                'ma78': row['ma78'],
                'position': False
            })

# 如果最后还在持仓，记录为浮盈
if position:
    final_price = df.iloc[-1]['close']
    pnl = (final_price - entry_price) / entry_price * 100
    trades.append({
        'entry_date': entry_date,
        'entry_price': entry_price,
        'exit_date': df.iloc[-1]['datetime'],
        'exit_price': final_price,
        'reason': '仍在持仓(未触发止损)',
        'pnl_pct': pnl,
        'days_held': (df.iloc[-1]['datetime'] - entry_date).days,
        'entry_reason': entry_reason
    })

print(f"\n{'='*80}")
print(f"交易统计")
print(f"{'='*80}")
print(f"总交易次数: {len(trades)}")

if trades:
    winning = [t for t in trades if t['pnl_pct'] > 0]
    losing = [t for t in trades if t['pnl_pct'] <= 0]
    
    print(f"盈利交易: {len(winning)}")
    print(f"亏损交易: {len(losing)}")
    
    if winning:
        print(f"平均盈利: {np.mean([t['pnl_pct'] for t in winning]):.2f}%")
        print(f"最大盈利: {max(t['pnl_pct'] for t in winning):.2f}%")
    
    if losing:
        print(f"平均亏损: {np.mean([t['pnl_pct'] for t in losing]):.2f}%")
        print(f"最大亏损: {min(t['pnl_pct'] for t in losing):.2f}%")
    
    avg_days = np.mean([t['days_held'] for t in trades])
    print(f"平均持仓天数: {avg_days:.1f}")
    print(f"胜率: {len(winning)/len(trades)*100:.1f}%")

# ============================================================
# 4. 保存交易记录
# ============================================================
if trades:
    trades_df = pd.DataFrame(trades)
    trades_df.to_csv(f"{DATA_DIR}/trades_ma20_60_120_vegas.csv", index=False)
    print(f"\n交易记录已保存: trades_ma20_60_120_vegas.csv")

daily_pnl_df = pd.DataFrame(daily_pnl)
daily_pnl_df.to_csv(f"{DATA_DIR}/daily_pnl_ma20_60_120_vegas.csv", index=False)
print(f"每日净值已保存: daily_pnl_ma20_60_120_vegas.csv")

# ============================================================
# 5. 绘制图表
# ============================================================
fig, axes = plt.subplots(3, 1, figsize=(20, 24), gridspec_kw={'height_ratios': [3, 2, 1]})
fig.suptitle('BTC MA20/60/120 + 维加斯隧道策略回测', fontsize=18, fontweight='bold')

ax1 = axes[0]
ax2 = axes[1]
ax3 = axes[2]

# --- 图表1: 价格和均线 ---
ax1.plot(df['datetime'], df['close'], 'b-', linewidth=1.5, label='收盘价', alpha=0.7)
ax1.plot(df['datetime'], df['ma20'], 'orange', linewidth=1, label='MA20', alpha=0.8)
ax1.plot(df['datetime'], df['ma55'], 'purple', linewidth=1, label='MA55(维加斯)', alpha=0.8)
ax1.plot(df['datetime'], df['ma60'], 'cyan', linewidth=1, label='MA60', alpha=0.8)
ax1.plot(df['datetime'], df['ma78'], 'green', linewidth=1, label='MA78(维加斯)', alpha=0.8)
ax1.plot(df['datetime'], df['ma120'], 'red', linewidth=1, label='MA120', alpha=0.8)

# 标注买入/卖出信号
if trades:
    buy_trades = trades_df[trades_df['reason'].str.contains('多头', na=False)]
    sell_trades = trades_df[trades_df['reason'].str.contains('止损', na=False) | trades_df['reason'].str.contains('仍在', na=False)]
    
    if not buy_trades.empty:
        ax1.scatter(buy_trades['entry_date'], buy_trades['entry_price'], marker='^', color='green', s=150, zorder=5, label='买入信号')
    if not sell_trades.empty:
        ax1.scatter(sell_trades['exit_date'], sell_trades['exit_price'], marker='v', color='red', s=150, zorder=5, label='卖出信号')

ax1.set_title('BTC/USDT 价格走势 + 均线系统', fontsize=14)
ax1.set_ylabel('价格 (USDT)')
ax1.legend(loc='upper left', fontsize=8)
ax1.grid(True, alpha=0.3)
ax1.xaxis.set_major_formatter(mdates.DateFormatter('%Y-%m'))
ax1.xaxis.set_major_locator(mdates.MonthLocator(interval=6))
plt.setp(ax1.xaxis.get_majorticklabels(), rotation=45)

# --- 图表2: 持仓状态 ---
ax2.fill_between(daily_pnl_df['date'], 0, daily_pnl_df['position'].astype(int) * 100, 
                  where=daily_pnl_df['position']==True, alpha=0.3, color='green', label='持仓中')
ax2.fill_between(daily_pnl_df['date'], 0, daily_pnl_df['position'].astype(int) * 100, 
                  where=daily_pnl_df['position']==False, alpha=0.3, color='gray', label='空仓')
ax2.set_title('持仓状态', fontsize=14)
ax2.set_ylabel('仓位 (%)')
ax2.set_ylim(-5, 105)
ax2.legend(loc='upper left', fontsize=9)
ax2.grid(True, alpha=0.3)
ax2.xaxis.set_major_formatter(mdates.DateFormatter('%Y-%m'))
ax2.xaxis.set_major_locator(mdates.MonthLocator(interval=12))
plt.setp(ax2.xaxis.get_majorticklabels(), rotation=45)

# --- 图表3: 未实现盈亏 ---
ax3.plot(daily_pnl_df['date'], daily_pnl_df['unrealized_pnl'], 'r-', linewidth=1, label='未实现盈亏(%)')
ax3.axhline(y=0, color='black', linestyle='--', linewidth=0.5)
ax3.fill_between(daily_pnl_df['date'], daily_pnl_df['unrealized_pnl'], 0, 
                  where=daily_pnl_df['unrealized_pnl']>=0, alpha=0.3, color='green')
ax3.fill_between(daily_pnl_df['date'], daily_pnl_df['unrealized_pnl'], 0, 
                  where=daily_pnl_df['unrealized_pnl']<0, alpha=0.3, color='red')
ax3.set_title('未实现盈亏', fontsize=14)
ax3.set_ylabel('盈亏 (%)')
ax3.legend(loc='upper left', fontsize=9)
ax3.grid(True, alpha=0.3)
ax3.xaxis.set_major_formatter(mdates.DateFormatter('%Y-%m'))
ax3.xaxis.set_major_locator(mdates.MonthLocator(interval=12))
plt.setp(ax3.xaxis.get_majorticklabels(), rotation=45)

plt.tight_layout()
chart_path = f"{DATA_DIR}/ma20_60_120_vegas_strategy.png"
plt.savefig(chart_path, dpi=150, bbox_inches='tight')
print(f"\n策略图表已保存: {chart_path}")
print(f"图表尺寸: {os.path.getsize(chart_path) / 1024 / 1024:.1f} MB")

# ============================================================
# 6. 打印详细交易记录
# ============================================================
print(f"\n{'='*80}")
print(f"详细交易记录")
print(f"{'='*80}")
if trades:
    for i, t in enumerate(trades, 1):
        print(f"\n交易 #{i}:")
        print(f"  入场: {t['entry_date'].strftime('%Y-%m-%d')} @ ${t['entry_price']:,.2f}")
        print(f"  出场: {t['exit_date'].strftime('%Y-%m-%d')} @ ${t['exit_price']:,.2f}")
        print(f"  原因: {t['reason']}")
        print(f"  盈亏: {t['pnl_pct']:+.2f}%")
        print(f"  持仓: {t['days_held']} 天")
        print(f"  入场理由: {t['entry_reason']}")

print(f"\n{'='*80}")
print(f"回测完成!")
print(f"{'='*80}")
