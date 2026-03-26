from dataclasses import dataclass
from collections import deque

@dataclass
class AdaptiveParams:
    mode: str
    buy_threshold: int
    size_cap: float
    max_trades_per_day: int
    max_open_positions: int
    volume_confirm_ratio: float
    exit_confirm_needed: int

def regime_state(spy_df, qqq_df) -> str:
    if len(spy_df) < 80 or len(qqq_df) < 80:
        return "BALANCED"

    def healthy(df):
        x = df.iloc[-1]
        return bool(
            x["close"] > x["ema50"] > x["ema200"]
            and x["ema20"] > x["ema50"]
            and x["ema20_slope"] > 0
        )

    spy_ok = healthy(spy_df)
    qqq_ok = healthy(qqq_df)

    if spy_ok and qqq_ok:
        return "AGGRESSIVE"
    if spy_ok or qqq_ok:
        return "BALANCED"
    return "DEFENSIVE"

def performance_mode(recent_closed_pnls: deque, loss_streak: int, daily_drawdown_pct: float = 0.0) -> str:
    if loss_streak >= 3 or daily_drawdown_pct <= -0.006:
        return "DEFENSIVE"
    recent = list(recent_closed_pnls)[-5:]
    if len(recent) >= 5:
        wins = sum(1 for x in recent if x > 0)
        if wins >= 4:
            return "AGGRESSIVE"
        if wins <= 1:
            return "DEFENSIVE"
    return "BALANCED"

def ai_mode(ai_reviews: deque) -> str:
    recent = list(ai_reviews)[-10:]
    if not recent:
        return "BALANCED"

    approvals = sum(
        1 for r in recent
        if str(r.get("decision", "")).startswith("APPROVE")
    )
    avg_conf = sum(int(r.get("confidence", 0)) for r in recent) / max(len(recent), 1)

    if approvals >= 7 and avg_conf >= 75:
        return "AGGRESSIVE"
    if approvals <= 2 or avg_conf < 45:
        return "DEFENSIVE"
    return "BALANCED"

def choose_mode(regime_mode: str, perf_mode_value: str, ai_mode_value: str) -> str:
    modes = [regime_mode, perf_mode_value, ai_mode_value]
    if modes.count("DEFENSIVE") >= 1:
        return "DEFENSIVE"
    if modes.count("AGGRESSIVE") >= 2:
        return "AGGRESSIVE"
    return "BALANCED"

def adaptive_params(mode: str) -> AdaptiveParams:
    if mode == "AGGRESSIVE":
        return AdaptiveParams(
            mode="AGGRESSIVE",
            buy_threshold=5,
            size_cap=1.40,
            max_trades_per_day=8,
            max_open_positions=5,
            volume_confirm_ratio=1.05,
            exit_confirm_needed=6,
        )
    if mode == "DEFENSIVE":
        return AdaptiveParams(
            mode="DEFENSIVE",
            buy_threshold=8,
            size_cap=0.60,
            max_trades_per_day=2,
            max_open_positions=1,
            volume_confirm_ratio=1.40,
            exit_confirm_needed=4,
        )
    return AdaptiveParams(
        mode="BALANCED",
        buy_threshold=6,
        size_cap=1.00,
        max_trades_per_day=4,
        max_open_positions=3,
        volume_confirm_ratio=1.20,
        exit_confirm_needed=5,
    )

def effective_limits(user_max_trades: int, user_max_open_positions: int, params: AdaptiveParams) -> tuple[int, int]:
    return min(user_max_trades, params.max_trades_per_day), min(user_max_open_positions, params.max_open_positions)
