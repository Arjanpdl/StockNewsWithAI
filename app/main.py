import threading
import time
import os
from collections import deque

from app.config import Settings
from app.data_provider import AlpacaDataProvider
from app.execution import ExecutionEngine
from app.indicators import add_indicators
from app.monitoring import setup_logging, start_metrics_server, RUNS, BAR_EVENTS, SIGNALS, LAST_SCORE
from app.notifier import TelegramNotifier
from app.portfolio import compute_position_size
from app.strategy import FinalOptimizedStrategy
from app.state import RuntimeState
from app.journal import TradeJournal
from app.time_utils import now_et, is_regular_market_hours, in_no_trade_zone
from app.news_engine import NewsEngine
from app.ai_gate import AIReviewer, review_allows
from app.adaptive_system import regime_state, performance_mode, ai_mode, choose_mode, adaptive_params, effective_limits
from app.trade_memory import TradeMemory

def main():
    s = Settings()
    s.validate()

    logger = setup_logging(s.log_level)
    start_metrics_server(s.metrics_port)
    RUNS.inc()

    notifier = TelegramNotifier(s.telegram_bot_token, s.telegram_chat_id)
    provider = AlpacaDataProvider(s.alpaca_api_key, s.alpaca_api_secret, feed=s.data_feed)
    executor = ExecutionEngine(s.alpaca_api_key, s.alpaca_api_secret, paper=s.paper, live_trading_enabled=s.live_trading_enabled)
    strategy = FinalOptimizedStrategy(
        s.atr_multiplier, s.min_stop_pct, s.overextension_pct, s.volume_confirm_ratio,
        s.high_conviction_volume_ratio, s.min_dollar_volume, s.max_gap_pct,
        s.require_relative_strength, s.time_stop_bars, s.time_stop_min_r,
    )
    state = RuntimeState(s.state_json)
    journal = TradeJournal(s.trade_journal_csv)
    news = NewsEngine(s.finnhub_api_key, "", s.sec_user_agent, s.news_db_path)
    ai = AIReviewer(s.ai_review_base_url, s.ai_review_model, s.ai_review_timeout_seconds) if s.ai_review_enabled else None
    memory = TradeMemory(s.trade_memory_path, s.trade_memory_max_records) if s.trade_memory_enabled else None

    logger.info(
        "Booting bot | mode=%s | watchlist=%s | ai_review=%s | model=%s | adaptive=%s",
        "paper" if s.paper else "live",
        ",".join(s.watchlist),
        s.ai_review_enabled,
        s.ai_review_model,
        s.adaptive_system_enabled,
    )

    recent_closed_pnls = deque(maxlen=20)
    recent_ai_reviews = deque(maxlen=20)

    account = executor.get_account()
    notifier.send(
        f"🚀 Bot started\n"
        f"Final optimized build + AI reviewer + adaptive system\n"
        f"Mode: {'PAPER' if s.paper else 'LIVE'}\n"
        f"AI review: {'ON' if s.ai_review_enabled else 'OFF'}\n"
        f"AI model: {s.ai_review_model if s.ai_review_enabled else 'n/a'}\n"
        f"Adaptive: {'ON' if s.adaptive_system_enabled else 'OFF'}\n"
        f"Trade memory: {'ON' if s.trade_memory_enabled else 'OFF'}"
    )

    if ai:
        logger.info("AI init | enabled=%s | base_url=%s | model=%s", s.ai_review_enabled, s.ai_review_base_url, s.ai_review_model)
        try:
            test_review = ai.review({
                "symbol": "TEST",
                "proposed_action": "BUY",
                "price": 100.0,
                "score": 10,
                "confidence": 4,
                "volume_ratio": 1.5,
                "dollar_volume": 5000000,
                "gap_pct": 0.01,
                "news_score": 12,
                "sec_findings": [],
                "reasons": ["Startup validation test"],
                "past_trade_memory": {"similar_trades": [], "symbol_stats": {}, "action_stats": {}},
                "risk": {
                    "stop_price": 98.0,
                    "risk_per_trade_pct": 0.005,
                    "max_daily_loss_pct": 0.02,
                    "loss_streak": 0,
                    "open_positions": 0,
                    "max_open_positions": 10,
                    "equity": 100000,
                    "buying_power": 400000,
                },
            })
            recent_ai_reviews.append(test_review)
            logger.info("AI STARTUP TEST OK | %s", test_review)
            notifier.send(
                "🤖 AI SYSTEM CHECK: ✅ ONLINE\n"
                f"Decision: {test_review.get('decision')}\n"
                f"Confidence: {test_review.get('confidence')}\n"
                f"Summary: {test_review.get('summary')}"
            )
        except Exception as e:
            logger.exception("AI STARTUP TEST FAILED")
            notifier.send(f"🤖 AI SYSTEM CHECK: ❌ FAILED\nError: {str(e)}")

    symbols = s.watchlist + [s.benchmark_symbol, s.second_benchmark_symbol]
    frames = {k: add_indicators(v) for k, v in provider.get_recent_bars(symbols, limit=500).items()}
    last_alert = {}
    rt = {"last_bar_epoch": time.time(), "last_bar_ts": None, "last_news_poll": 0, "hb_count": 0, "bars_seen": 0, "closed_sent": False, "stale_sent": False, "recovery_sent": False}
    news_cache = {}

    def can_alert(key, value):
        if last_alert.get(key) == value:
            return False
        last_alert[key] = value
        return True

    def refresh_news(force=False):
        if (not force) and time.time() - rt["last_news_poll"] < s.news_poll_seconds:
            return
        rt["last_news_poll"] = time.time()
        logger.info("Refreshing news/SEC scan")
        for sym in s.watchlist:
            try:
                assess = news.assess_symbol(sym, s.news_lookback_hours)
                news_cache[sym] = assess
                logger.info("News scan | %s | priority=%s | score=%s", sym, assess.priority, assess.bias_score)
            except Exception as e:
                logger.warning("News refresh failed for %s: %s", sym, e)

    def memory_context(sym, action, sig):
        if not memory:
            return {"similar_trades": [], "symbol_stats": {}, "action_stats": {}}
        return {
            "similar_trades": memory.similar_trades(sym, action, min_score=int(sig.score), confidence=int(sig.confidence), limit=6),
            "symbol_stats": memory.symbol_stats(sym, last_n=20),
            "action_stats": memory.action_stats(action, last_n=50),
        }

    def build_trade_payload(sym, action, sig, assessment, equity, buying_power, positions_count, loss_streak):
        reasons = list(sig.reasons[:6])
        return {
            "symbol": sym,
            "proposed_action": action,
            "price": float(sig.close or 0.0),
            "score": int(sig.score),
            "confidence": int(sig.confidence),
            "volume_ratio": float(sig.volume_ratio or 1.0),
            "dollar_volume": float(sig.dollar_volume or 0.0),
            "gap_pct": float(sig.gap_pct or 0.0),
            "trend": "bullish" if any("bullish trend" in r.lower() for r in reasons) else "mixed_or_weak",
            "market_regime": "healthy" if not any("regime failed" in r.lower() for r in reasons) else "weak",
            "relative_strength": "positive" if any("relative strength" in r.lower() and "weak" not in r.lower() for r in reasons) else "unknown",
            "news_score": int(assessment.bias_score if assessment else 0),
            "sec_findings": list(assessment.sec_hits[:3] if (assessment and assessment.sec_hits) else []),
            "reasons": reasons,
            "past_trade_memory": memory_context(sym, action, sig),
            "risk": {
                "stop_price": float(sig.stop_price or 0.0),
                "risk_per_trade_pct": float(s.risk_per_trade),
                "max_daily_loss_pct": float(s.max_daily_loss_pct),
                "loss_streak": int(loss_streak),
                "open_positions": int(positions_count),
                "max_open_positions": int(s.max_open_positions),
                "equity": float(equity),
                "buying_power": float(buying_power),
            },
        }

    def run_ai_review(action, trade_payload):
        if not ai:
            return {"decision": f"APPROVE_{action}", "confidence": 100, "summary": "AI disabled", "reasons": []}
        try:
            review = ai.review(trade_payload)
            recent_ai_reviews.append(review)
            logger.info(
                "AI review | %s | action=%s | decision=%s | conf=%s | summary=%s | learning=%s",
                trade_payload["symbol"],
                action,
                review.get("decision"),
                review.get("confidence"),
                review.get("summary"),
                review.get("learning_note"),
            )
            return review
        except Exception as e:
            logger.warning("AI review failed | %s | %s", trade_payload["symbol"], e)
            failed = {"decision": "HOLD", "confidence": 0, "summary": f"AI review failed: {e}", "reasons": []}
            recent_ai_reviews.append(failed)
            return failed

    async def handle_bar(bar):
        sym = getattr(bar, "symbol", None) or getattr(bar, "S", None)
        if not sym:
            return
        dt = getattr(bar, "timestamp").astimezone(now_et().tzinfo)
        rt["last_bar_epoch"] = time.time()
        rt["last_bar_ts"] = str(getattr(bar, "timestamp"))
        rt["bars_seen"] += 1

        if rt["stale_sent"] and s.smart_heartbeat_alerts and s.send_recovery_alert and not rt["recovery_sent"]:
            try:
                notifier.send(f"✅ Stream recovered\nLast bar: {rt['last_bar_ts']}")
                rt["recovery_sent"] = True
                rt["stale_sent"] = False
            except Exception:
                pass

        if (not s.trade_extended_hours) and (not is_regular_market_hours(dt)):
            return

        frames[sym] = add_indicators(provider.append_bar(frames[sym], bar))
        if sym in {s.benchmark_symbol, s.second_benchmark_symbol}:
            return

        logger.info("Bar | %s | close=%.2f volume=%.0f", sym, float(getattr(bar, "close")), float(getattr(bar, "volume")))
        BAR_EVENTS.labels(symbol=sym).inc()

        acc = executor.get_account()
        equity = float(acc.equity)
        buying_power = float(acc.buying_power)

        state.reset_daily_if_needed(dt.strftime("%Y-%m-%d"), equity)
        start_equity = state.start_equity() or equity
        daily_drawdown_pct = ((equity / start_equity) - 1.0) if start_equity else 0.0
        if equity <= start_equity * (1.0 - s.max_daily_loss_pct):
            if not state.entries_halted():
                logger.warning("Daily loss cutoff reached | start=%.2f current=%.2f", start_equity, equity)
                state.halt_entries()
                state.save()
                notifier.send("🛑 Daily loss cutoff reached")

        if in_no_trade_zone(dt, s.no_trade_first_minutes, s.no_trade_last_minutes):
            logger.info("No-trade time window active")
            return

        refresh_news(False)

        regime_mode = regime_state(frames[s.benchmark_symbol], frames[s.second_benchmark_symbol])
        perf_mode_value = performance_mode(recent_closed_pnls, state.loss_streak(), daily_drawdown_pct)
        ai_mode_value = ai_mode(recent_ai_reviews)
        current_mode = choose_mode(regime_mode, perf_mode_value, ai_mode_value) if s.adaptive_system_enabled else "BALANCED"
        if s.adaptive_force_mode in {"AGGRESSIVE", "BALANCED", "DEFENSIVE"}:
            current_mode = s.adaptive_force_mode
        params = adaptive_params(current_mode)
        effective_max_trades, effective_max_positions = effective_limits(s.max_trades_per_day, s.max_open_positions, params)
        logger.info(
            "Adaptive | symbol=%s | mode=%s | regime=%s | perf=%s | ai=%s | buy_th=%s | size_cap=%.2f",
            sym, current_mode, regime_mode, perf_mode_value, ai_mode_value, params.buy_threshold, params.size_cap
        )

        positions = executor.get_positions_map()
        has_position = sym in positions
        current_close = float(frames[sym].iloc[-1]["close"]) if len(frames[sym]) else None
        state.on_new_bar(sym, has_position, current_close)
        ss = state.get_symbol(sym)
        assessment = news_cache.get(sym)
        news_score = assessment.bias_score if assessment else 0

        sig = strategy.evaluate(
            sym,
            frames[sym],
            frames[s.benchmark_symbol],
            frames[s.second_benchmark_symbol],
            news_score=news_score,
            has_position=has_position,
            held_bars=int(ss.get("held_bars", 0)),
            entry_price=ss.get("last_entry_price"),
            max_close_since_entry=ss.get("max_close_since_entry"),
            partial_taken=bool(ss.get("partial_taken", False)),
            adaptive_mode=current_mode,
            adaptive_buy_threshold=params.buy_threshold,
            adaptive_size_cap=params.size_cap,
            adaptive_volume_confirm_ratio=params.volume_confirm_ratio,
            adaptive_exit_confirm_needed=params.exit_confirm_needed,
        )
        LAST_SCORE.labels(symbol=sym).set(sig.score)
        logger.info("Signal | %s | action=%s | score=%s | conf=%s | size_mult=%.2f", sym, sig.action, sig.score, sig.confidence, sig.size_multiplier)

        news_note = []
        if s.enable_news_filter and assessment and sig.action == "BUY":
            if assessment.bias_score <= s.negative_news_block_score:
                logger.info("Blocked by negative news | %s | score=%s", sym, assessment.bias_score)
                if can_alert(sym + "_BLOCK", assessment.bias_score):
                    notifier.send(f"⛔ BUY BLOCKED BY NEWS — {sym}\nNews score: {assessment.bias_score}")
                return
            if s.require_positive_news_for_buy and assessment.bias_score < s.positive_news_bonus_score:
                logger.info("Buy skipped | %s | positive-news threshold not met", sym)
                return
            if assessment.bias_score >= s.positive_news_bonus_score:
                news_note.append(f"Supportive news/SEC score {assessment.bias_score}")

        if s.enable_news_alpha_alerts and assessment and assessment.bias_score >= s.news_alpha_min_score and (sig.volume_ratio or 1.0) >= params.volume_confirm_ratio and sig.score >= 4:
            fp = f"{assessment.bias_score}:{int((sig.volume_ratio or 1.0) * 100)}:{sig.score}"
            if can_alert(sym + "_ALPHA", fp):
                logger.info("News alpha alert | %s", sym)
                msg = [
                    f"📰 NEWS ALPHA ALERT — {sym}",
                    f"News/SEC score: {assessment.bias_score}",
                    f"Volume ratio: {(sig.volume_ratio or 1.0):.2f}x",
                    f"Technical score: {sig.score}",
                    f"Confidence: {sig.confidence}/5",
                    f"Adaptive mode: {current_mode}",
                ]
                if assessment.sec_hits:
                    msg.append("SEC findings:")
                    for line in assessment.sec_hits[:2]:
                        msg.append(f"- {line}")
                notifier.send("\n".join(msg))

        if sig.action == "BUY":
            if sig.confidence < 2 or sig.size_multiplier <= 0:
                logger.info("Buy skipped | %s | confidence too low", sym)
                return
            if (
                int(ss.get("cooldown_bars_left", 0)) > 0
                or state.daily_trades() >= effective_max_trades
                or state.entries_halted()
                or len(positions) >= effective_max_positions
                or state.loss_streak() >= s.max_loss_streak
            ):
                logger.info("Buy skipped | %s | risk gate active", sym)
                return

        if sig.action == "SELL" and has_position and int(ss.get("held_bars", 0)) < s.min_hold_bars and sig.score > -9:
            logger.info("Sell skipped | %s | min hold bars active", sym)
            return

        if sig.action in {"BUY", "SELL", "TRIM"} and can_alert(sym + "_" + sig.action, f"{sig.score}:{current_mode}"):
            SIGNALS.labels(symbol=sym, action=sig.action).inc()
            close = float(sig.close or 0.0)
            ai_review = None
            hard_stop = any("hard stop breached" in r.lower() for r in sig.reasons)
            require_ai = (
                (sig.action == "BUY" and s.ai_review_buy_required) or
                (sig.action == "SELL" and s.ai_review_sell_required and not hard_stop) or
                (sig.action == "TRIM" and s.ai_review_trim_required)
            )

            if require_ai:
                trade_payload = build_trade_payload(sym, sig.action, sig, assessment, equity, buying_power, len(positions), state.loss_streak())
                ai_review = run_ai_review(sig.action, trade_payload)
                if not review_allows(sig.action, ai_review):
                    if s.ai_review_send_alerts:
                        notifier.send(
                            f"🤖 AI blocked {sig.action} — {sym}\n"
                            f"Decision: {ai_review.get('decision', 'HOLD')}\n"
                            f"AI confidence: {ai_review.get('confidence', 0)}\n"
                            f"Why: {ai_review.get('summary', 'No summary')}\n"
                            f"Adaptive mode: {current_mode}"
                        )
                    return

            msg = [
                f"📡 {sym} {sig.action}",
                f"Price: ${close:,.2f}",
                f"Score: {sig.score}",
                f"Confidence: {sig.confidence}/5",
                f"Size multiplier: {sig.size_multiplier:.2f}x",
                f"Volume ratio: {(sig.volume_ratio or 1.0):.2f}x",
                f"Adaptive mode: {current_mode}",
                f"Adaptive limits: trades={effective_max_trades}, positions={effective_max_positions}",
            ]
            if assessment:
                msg.append(f"News score: {assessment.bias_score}")
            if ai_review:
                msg.append(f"AI: {ai_review.get('decision')} ({ai_review.get('confidence', 0)}%)")
                msg.append(f"AI summary: {ai_review.get('summary', 'No summary')}")
                msg.append(f"Learning: {ai_review.get('learning_note', 'n/a')}")
                for reason in list(ai_review.get("reasons", []))[:s.ai_review_max_reasons]:
                    msg.append(f"- AI: {reason}")

            short_reasons = []
            for r in sig.reasons:
                rl = r.lower()
                if "bullish trend" in rl:
                    short_reasons.append("Trend")
                elif "breakout" in rl:
                    short_reasons.append("Breakout")
                elif "pullback" in rl:
                    short_reasons.append("Pullback")
                elif "volume" in rl:
                    short_reasons.append("Volume")
                elif "macd" in rl:
                    short_reasons.append("MACD")
                elif "rsi" in rl:
                    short_reasons.append("RSI")
                elif "relative strength" in rl:
                    short_reasons.append("RS")
                elif "regime" in rl:
                    short_reasons.append("Regime")
                elif "support broken" in rl:
                    short_reasons.append("SupportBreak")
                elif "hard stop" in rl:
                    short_reasons.append("HardStop")
                elif "time stop" in rl:
                    short_reasons.append("TimeStop")
                elif "trailing stop" in rl:
                    short_reasons.append("TrailStop")
                elif "extended" in rl:
                    short_reasons.append("Extended")
                elif "adaptive mode" in rl:
                    pass
            short_reasons = list(dict.fromkeys(short_reasons))[:4]
            if short_reasons:
                msg.append("✔ " + " + ".join(short_reasons))
            if news_note:
                msg.append(f"📰 {news_note[0]}")

            if sig.action == "BUY":
                base_qty = compute_position_size(equity, s.risk_per_trade, close, sig.stop_price, s.max_position_pct)
                qty = int(base_qty * sig.size_multiplier)
                msg.append(f"Base quantity: {base_qty}")
                msg.append(f"Adjusted quantity: {qty}")
                logger.info("Buy decision | %s | base_qty=%s | adj_qty=%s | stop=%.2f", sym, base_qty, qty, float(sig.stop_price or 0))
                if qty > 0:
                    try:
                        order = executor.market_buy(sym, qty)
                        state.set_entry(sym, close, qty)
                        state.inc_daily_trades()
                        state.save()
                        journal.log_trade(sym, "BUY", qty, close, None, None, None, equity, buying_power, "; ".join((sig.reasons + news_note)[:4]))
                        logger.info("Buy submitted | %s | qty=%s | order_id=%s", sym, qty, getattr(order, "id", "unknown"))
                        msg += [f"Order submitted: BUY {qty} {sym}", f"Order id: {getattr(order, 'id', 'unknown')}"]
                    except Exception as e:
                        logger.exception("Buy failed | %s", sym)
                        msg.append(f"Execution failed: {e}")

            elif sig.action == "TRIM" and has_position and s.allow_partial_profit:
                try:
                    pos = positions[sym]
                    qty = max(1, int(float(pos.qty)) // 2)
                    avg = float(pos.avg_entry_price)
                    pl = (close - avg) * qty
                    plpct = ((close - avg) / avg) * 100 if avg > 0 else 0.0
                    order = executor.market_sell(sym, qty)
                    state.mark_partial(sym)
                    state.inc_daily_trades()
                    state.save()
                    recent_closed_pnls.append(pl)
                    if memory:
                        memory.add_record({"symbol": sym, "action": "TRIM", "score": int(sig.score), "confidence": int(sig.confidence), "news_score": int(assessment.bias_score if assessment else 0), "ai_decision": ai_review.get("decision") if ai_review else None, "ai_confidence": ai_review.get("confidence") if ai_review else None, "mode": current_mode, "pnl_dollar": pl, "pnl_pct": plpct, "outcome": "WIN" if pl > 0 else "LOSS"})
                    journal.log_trade(sym, "TRIM", qty, close, avg, pl, plpct, equity, buying_power, "; ".join(sig.reasons[:4]))
                    logger.info("Trim submitted | %s | qty=%s | pnl=%.2f", sym, qty, pl)
                    msg += [f"Partial sell: {qty} shares", f"Estimated P/L: ${pl:,.2f} ({plpct:.2f}%)", f"Order id: {getattr(order, 'id', 'unknown')}"]
                except Exception as e:
                    logger.exception("Trim failed | %s", sym)
                    msg.append(f"Execution failed: {e}")

            elif sig.action == "SELL" and has_position:
                try:
                    pos = positions[sym]
                    qty = int(float(pos.qty))
                    avg = float(pos.avg_entry_price)
                    pl = (close - avg) * qty
                    plpct = ((close - avg) / avg) * 100 if avg > 0 else 0.0
                    order = executor.market_sell(sym, qty)
                    state.inc_daily_trades()
                    state.record_closed_trade(pl)
                    recent_closed_pnls.append(pl)
                    state.clear_entry(sym)
                    state.start_cooldown(sym, s.cooldown_bars)
                    state.save()
                    if memory:
                        memory.add_record({"symbol": sym, "action": "SELL", "score": int(sig.score), "confidence": int(sig.confidence), "news_score": int(assessment.bias_score if assessment else 0), "ai_decision": ai_review.get("decision") if ai_review else None, "ai_confidence": ai_review.get("confidence") if ai_review else None, "mode": current_mode, "pnl_dollar": pl, "pnl_pct": plpct, "outcome": "WIN" if pl > 0 else "LOSS"})
                    journal.log_trade(sym, "SELL", qty, close, avg, pl, plpct, equity, buying_power, "; ".join(sig.reasons[:4]))
                    logger.info("Sell submitted | %s | qty=%s | pnl=%.2f", sym, qty, pl)
                    msg += [f"Shares: {qty}", f"Estimated P/L: ${pl:,.2f} ({plpct:.2f}%)", f"Order id: {getattr(order, 'id', 'unknown')}"]
                except Exception as e:
                    logger.exception("Sell failed | %s", sym)
                    msg.append(f"Execution failed: {e}")

            notifier.send("\n".join(msg))

    def heartbeat():
        while True:
            time.sleep(s.heartbeat_seconds)
            refresh_news(False)
            age = time.time() - rt["last_bar_epoch"]
            rt["hb_count"] += 1
            logger.info("Heartbeat | last_bar_age=%ss | bars_seen=%s", int(age), rt["bars_seen"])

            market_open = is_regular_market_hours(now_et())

            if not market_open:
                if s.smart_heartbeat_alerts and s.send_market_closed_alert and not rt["closed_sent"]:
                    try:
                        notifier.send("🌙 Market closed\nBot alive, waiting for regular hours.")
                        rt["closed_sent"] = True
                    except Exception:
                        pass
                continue
            rt["closed_sent"] = False

            if age > s.stale_data_seconds:
                if s.smart_heartbeat_alerts and not rt["stale_sent"]:
                    try:
                        notifier.send(f"⚠️ Stream stale\nNo fresh bars for {int(age)}s\nLast bar: {rt['last_bar_ts']}")
                    except Exception:
                        pass
                    rt["stale_sent"] = True
                    rt["recovery_sent"] = False
                logger.warning("Stream stale | exiting for restart")
                os._exit(1)

            if s.smart_heartbeat_alerts and s.heartbeat_summary_every_n > 0 and rt["hb_count"] % s.heartbeat_summary_every_n == 0:
                try:
                    regime_mode = regime_state(frames[s.benchmark_symbol], frames[s.second_benchmark_symbol]) if len(frames[s.benchmark_symbol]) and len(frames[s.second_benchmark_symbol]) else "BALANCED"
                    perf_mode_value = performance_mode(recent_closed_pnls, state.loss_streak(), 0.0)
                    ai_mode_value = ai_mode(recent_ai_reviews)
                    current_mode = choose_mode(regime_mode, perf_mode_value, ai_mode_value) if s.adaptive_system_enabled else "BALANCED"
                    notifier.send(
                        f"💓 Bot alive\n"
                        f"Last bar age: {int(age)}s\n"
                        f"Bars seen: {rt['bars_seen']}\n"
                        f"Open market: yes\n"
                        f"Adaptive mode: {current_mode}\\n"
                        f"Memory records: {len(memory.records) if memory else 0}"
                    )
                except Exception:
                    pass

    refresh_news(True)
    threading.Thread(target=heartbeat, daemon=True).start()
    for sym in symbols:
        provider.stream.subscribe_bars(handle_bar, sym)

    logger.info("Starting Alpaca realtime stream...")
    provider.stream.run()

if __name__ == "__main__":
    main()
