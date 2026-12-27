"""引擎随附的策略源码和默认参数。只读取应用包内已知文件，不加载用户代码。"""

from functools import lru_cache
from pathlib import Path

from models.strategy import StrategyTypeEnum

TEMPLATES = {
    StrategyTypeEnum.TREND: "TrendEmaRsiV1",
    StrategyTypeEnum.MEAN_REVERSION: "MeanReversionBB",
    StrategyTypeEnum.BREAKOUT: "DonchianBreakout",
    StrategyTypeEnum.RISK_GUARD: "RiskGuardOverlay",
}
PARAMS = {
    "TrendEmaRsiV1": [["EMA Fast", "21"], ["EMA Slow", "55"], ["RSI Period", "14"], ["RSI Threshold", "52"]],
    "MeanReversionBB": [["BB Period", "20"], ["BB Std", "2.0"], ["RSI Period", "14"]],
    "DonchianBreakout": [["Channel", "20"], ["ATR Period", "14"], ["ATR Mult", "1.5"]],
    "RiskGuardOverlay": [["Max DD", "10%"], ["Stoploss Guard", "4"], ["Cooldown", "2"]],
}


@lru_cache(maxsize=4)
def template_source(name: str) -> str:
    if name not in PARAMS:
        return ""
    directory = Path(__file__).resolve().parents[2] / "engines/freqtrade/user_data/strategies"
    try:
        return (directory / f"{name}.py").read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""
