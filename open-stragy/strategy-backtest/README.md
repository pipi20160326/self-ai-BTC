# BTC 多周期趋势跟踪回测系统

从 Binance API 获取 BTC/USDT 的 1小时/4小时/日线 K线数据，使用多周期共振策略进行回测。

## 架构

```
┌─────────────┐     ┌─────────────┐     ┌─────────────┐
│  downloader  │ ──► │  strategy   │ ──► │  report     │
│  (数据采集)   │     │  (策略引擎)   │     │  (回测报告)   │
└─────────────┘     └─────────────┘     └─────────────┘
        │                    │                    │
        ▼                    ▼                    ▼
   BTCUSDT_1h.csv     交易信号+入场出场     trades.csv
   BTCUSDT_4h.csv     多周期共振逻辑         metrics
   BTCUSDT_1d.csv
```

## 安装

```bash
pip install pandas requests numpy
```

## 使用

```bash
python backtest.py
```

## API 接口说明

| 接口 | 路径 | 权重 | 说明 |
|------|------|------|------|
| K线数据 | `GET /api/v3/klines` | 2 | 主力接口，支持1s~1M，每次最多1000条 |
| 当前均价 | `GET /api/v3/avgPrice` | 2 | 5分钟均价 |
| 24h行情 | `GET /api/v3/ticker/24hr` | 2 | 24小时统计 |
| 最新价 | `GET /api/v3/ticker/price` | 2 | 最新价格 |
| 最优挂单 | `GET /api/v3/ticker/bookTicker` | 2 | 买卖一档最优价 |

**K线字段顺序：**
`[open_time, open, high, low, close, volume, close_time, quote_volume, trades, taker_buy_base, taker_buy_quote, ignore]`

## 策略：多周期趋势共振

### 核心逻辑
1. **日线**：价格在 EMA99 之上 → 只做多
2. **4小时**：EMA7 > EMA25 + RSI < 70（趋势向上且未过热）
3. **1小时**：EMA7 上穿 EMA25 + 30 < RSI < 70（精确入场）

### 风控
- 止损：入场价 - ATR × 2
- 止盈：入场价 + ATR × 3（盈亏比 1.5:1）
- 技术止损：EMA快线下穿慢线即出场
- 手续费：0.1% × 2（进出）
- 滑点：0.05% × 2（进出）

### 为什么这个策略成功率高？

| 设计 | 目的 |
|------|------|
| 日线过滤 | 只在上升趋势中做多，避免逆势亏损 |
| RSI过滤 | 不在超买区追高，不在超卖区恐慌 |
| 多周期共振 | 1h/4h/1d都指向同一方向 → 信号质量更高 |
| ATR动态止损 | 自适应波动率，暴涨不提前止损，震荡不轻易被洗出 |

## 文件结构

```
strategy-backtest/
├── config.py        # 配置参数
├── downloader.py    # Binance API 数据采集
├── strategy.py      # 策略引擎 + 回测指标
├── backtest.py      # 主入口
├── data/            # 数据存储
│   ├── BTCUSDT_1h.csv
│   ├── BTCUSDT_4h.csv
│   ├── BTCUSDT_1d.csv
│   └── trades.csv   # 交易记录
└── README.md
```
