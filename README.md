# self-ai-BTC

BTC/crypto multi-timeframe strategy research and local backtest platform.

## What is included

- Binance spot K-line download/update scripts.
- Multi-timeframe trend strategy backtests.
- Local MySQL-backed strategy platform at `strategy_platform/`.
- Browser UI for K-line review, backtest trades, trend state, prediction plans, and DingTalk/email alerts.

## Local setup

1. Install Python dependencies used by the platform, including `pymysql`.
2. Configure MySQL credentials with environment variables:

```powershell
$env:MYSQL_HOST="127.0.0.1"
$env:MYSQL_PORT="3306"
$env:MYSQL_USER="root"
$env:MYSQL_PASSWORD="your_password"
```

You can also create `strategy_platform/local_config.json` using `strategy_platform/local_config.example.json` as a template. The real local config file is intentionally ignored by Git.

3. Initialize database tables:

```powershell
python strategy_platform/setup_platform.py
```

4. Start the local web platform:

```powershell
python strategy_platform/app_server.py
```

Then open `http://127.0.0.1:8765/`.

## Notes

- Generated market data and reports are not committed.
- DingTalk/email secrets are stored in the local MySQL notification settings table, not in Git.
- Current strategy status is experimental research tooling, not financial advice.
