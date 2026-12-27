"""在单次、无交易凭据的 Freqtrade 容器中下载行情并执行随镜像提供的策略。"""

import json
import subprocess
import sys
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zipfile import ZipFile


def execute(arguments: list[str]) -> None:
    subprocess.run(["freqtrade", *arguments], check=True, stdout=subprocess.DEVNULL, timeout=100)


def main() -> None:
    request = json.loads(sys.argv[1])
    root = Path("/tmp/user_data")
    output = root / "backtest_results"
    output.mkdir(parents=True)
    start = date.fromisoformat(request["start"])
    end = date.fromisoformat(request["end"]) + timedelta(days=1)
    timeframe = request["timeframe"]
    warmup = {"5m": 1, "15m": 2, "1h": 5, "4h": 20, "1d": 120}[timeframe]
    history = start - timedelta(days=warmup)
    # Freqtrade 的 stopdt 包含端点，避免多计下一日第一根 K 线。
    stop = int(datetime.combine(end, time.min, UTC).timestamp()) - 1
    shared = ["--config", "/freqtrade/seed/config.json", "--userdir", str(root), "--pairs", request["symbol"]]
    execute(
        [
            "download-data",
            *shared,
            "--timeframes",
            timeframe,
            "--timerange",
            f"{history:%Y%m%d}-{end:%Y%m%d}",
        ]
    )
    execute(
        [
            "backtesting",
            *shared,
            "--timeframe",
            timeframe,
            "--strategy",
            request["strategy"],
            "--strategy-path",
            "/freqtrade/seed/strategies",
            "--timerange",
            f"{int(datetime.combine(start, time.min, UTC).timestamp())}-{stop}",
            "--dry-run-wallet",
            str(request["balance"]),
            "--stake-amount",
            "unlimited",
            "--max-open-trades",
            "1",
            "--fee",
            str(request["cost"]),
            "--cache",
            "none",
            "--export",
            "trades",
            "--export-directory",
            str(output),
            "--enable-protections",
        ]
    )
    (archive,) = output.glob("*.zip")
    with ZipFile(archive) as bundle:
        raw = json.loads(bundle.read(archive.stem + ".json"))["strategy"][request["strategy"]]
    fields = ("pair", "profit_abs", "close_timestamp", "trade_duration")
    trades = [{k: trade[k] for k in fields} for trade in raw["trades"]]
    data = {
        k: raw[k]
        for k in (
            "strategy_name",
            "timeframe",
            "starting_balance",
            "final_balance",
            "total_trades",
            "profit_factor",
            "cagr",
            "sharpe",
            "max_drawdown_account",
            "backtest_start_ts",
            "backtest_end_ts",
        )
    }
    print(json.dumps(data | {"trades": trades}, allow_nan=False))


if __name__ == "__main__":
    main()
