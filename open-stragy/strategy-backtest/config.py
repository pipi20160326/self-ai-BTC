"""
配置：BTC/USDT K线回测系统
"""

# Binance API
BASE_URL = "https://data-api.binance.vision/api/v3"
SYMBOL = "BTCUSDT"

# 需要采集的K线周期
INTERVALS = ["1h", "4h", "1d"]

# 回测时间范围：从BTC上线到最近（用近端时间戳做截止）
BACKTEST_START = "2017-08-17"
BACKTEST_END = "2026-06-07"

# 数据本地存储
DATA_DIR = "data"

# 回测默认参数
INITIAL_CAPITAL = 100000  # 初始资金 10万USDT
COMMISSION_RATE = 0.001   # 手续费 0.1%
SLIPPAGE = 0.0005         # 滑点 0.05%

# 策略默认参数（EMA策略）
EMA_FAST = 7
EMA_SLOW = 25
EMA_TREND = 99
RSI_PERIOD = 14
RSI_OVERSOLD = 30
RSI_OVERBOUGHT = 70
ATR_PERIOD = 14
ATR_MULTIPLIER = 2.0  # 止损倍数
