import time
import joblib
from types import SimpleNamespace

import bot_engine as be


def test_breakeven_timing_and_profit_cushion():
    # 0.6x ATR move should NOT trigger BE (threshold is 1.20x ATR)
    atr = 1.5
    vol = 0.20
    profit_at_06_atr = atr * 0.6 * vol * 100.0
    threshold = max(atr, 0.1) * be.BREAKEVEN_ATR_MULT * vol * 100.0
    assert profit_at_06_atr < threshold

    # Once triggered past entry, BE SL includes positive cushion (not 0.00)
    be_buy = be._compute_breakeven_sl(0, 3653.26, atr, 3655.20)
    assert be_buy >= 3653.26 + be.BE_CUSHION_MIN
    be_sell = be._compute_breakeven_sl(1, 3653.26, atr, 3651.20)
    assert be_sell <= 3653.26 - be.BE_CUSHION_MIN


def test_min_sl_floor_on_low_atr():
    # At ATR=1.27 (like 17:02 trade), SL floor 3.20 prevents tight $2.29 sniping
    assert be._compute_sl_distance(1.27) == be.MIN_SL_POINTS
    assert be._compute_sl_distance(2.00) == 2.00 * 2.2


def test_pullback_expiry_and_overextension_guard():
    ustate = {"pullback_seen": False, "pullback_time": None, "pullback_dir": be.TREND_NONE}
    t0 = 1_700_000_000.0

    # 1. Spot valid pullback near EMA (within 1.8x ATR)
    setup = be._update_pullback_state(
        ustate, "Test", price=3653.40, ema=3651.26, atr=1.30,
        h1_trend=be.TREND_BULLISH, h4_trend=be.TREND_BEARISH, require_h4=False, now_ts=t0,
    )
    assert setup == be.TREND_BULLISH
    assert ustate["pullback_seen"] is True

    # 1b. Mid-air gap (> 1.8x ATR, like 18:34 gap=5.21 @ ATR=2.52) must NOT arm pullback
    ustate_midair = {"pullback_seen": False, "pullback_time": None, "pullback_dir": be.TREND_NONE}
    be._update_pullback_state(
        ustate_midair, "Test", price=3666.23, ema=3661.01, atr=2.52,
        h1_trend=be.TREND_BULLISH, h4_trend=be.TREND_BEARISH, require_h4=False, now_ts=t0,
    )
    assert ustate_midair["pullback_seen"] is False

    # 2. Stale 28-min runaway (17:02 bug: gap=12.60) MUST reset pullback_seen
    be._update_pullback_state(
        ustate, "Test", price=3665.94, ema=3653.34, atr=1.27,
        h1_trend=be.TREND_BULLISH, h4_trend=be.TREND_BEARISH, require_h4=False, now_ts=t0 + 1680,
    )
    assert ustate["pullback_seen"] is False

    # 3. Direct overextension guard also rejects chasing top > 2.6x ATR
    ok_ext, reason_ext = be._passes_entry_action_filters(
        "BUY", price=3665.94, ema=3653.34, atr=1.27,
        candle_open=3665.00, prev_close=3665.50, rsi_slope_5=3.0,
    )
    assert ok_ext is False
    assert "overextended" in reason_ext

    # 4. Age expiry (> 900s) even if price didn't cross 3.8x ATR
    ustate2 = {"pullback_seen": True, "pullback_time": t0, "pullback_dir": be.TREND_BULLISH}
    be._update_pullback_state(
        ustate2, "Test", price=3655.50, ema=3651.50, atr=1.30,
        h1_trend=be.TREND_BULLISH, h4_trend=be.TREND_BEARISH, require_h4=False, now_ts=t0 + 950,
    )
    assert ustate2["pullback_seen"] is False


def test_m1_candle_and_rsi_slope_confirmation():
    # Bearish candle rejects BUY
    ok_red, _ = be._passes_entry_action_filters(
        "BUY", price=3654.0, ema=3652.0, atr=1.3,
        candle_open=3654.5, prev_close=3653.5, rsi_slope_5=2.0,
    )
    assert ok_red is False

    # Green higher close with healthy RSI slope passes BUY
    ok_green, _ = be._passes_entry_action_filters(
        "BUY", price=3654.0, ema=3652.0, atr=1.3,
        candle_open=3653.2, prev_close=3653.5, rsi_slope_5=4.0,
    )
    assert ok_green is True

    # Green candle rejects SELL
    ok_sell_bad, _ = be._passes_entry_action_filters(
        "SELL", price=3650.0, ema=3652.0, atr=1.3,
        candle_open=3649.5, prev_close=3650.5, rsi_slope_5=-2.0,
    )
    assert ok_sell_bad is False


def test_rf_feature_scale_alignment_with_saved_model():
    from intelligence.rf_filter import RandomForestMetaFilter
    rf = RandomForestMetaFilter()
    rf.load("rl/models/rf_meta_filter.joblib")
    sample_state = {
        "z_h1": 2.5,
        "z_m5": 1.2,
        "z_m1": 0.9,
        "rsi": 56.0,
        "rsi_slope_5": 6.5,
        "macd_hist": 0.25,
        "atr_normalized": -0.2,
        "realized_vol_20": 0.00015,
        "spread_ratio": (0.20 * 100.0) / 1.5,
        "hour_sin": 0.5,
        "hour_cos": -0.8,
        "z_alignment": 1.2,
    }
    prob = rf.predict_probability(sample_state)
    assert 0.0 <= prob <= 1.0


def test_trail_stop_loss_does_not_shrink_initial_sl_before_arming(monkeypatch):
    pos = SimpleNamespace(ticket=1, type=0, price_open=3658.83, sl=3655.63)
    modified = []
    monkeypatch.setattr(be, "modify_sl", lambda p, s: modified.append(s))

    class MockMT5:
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1

        def __init__(self, bid, ask):
            self._tick = SimpleNamespace(bid=bid, ask=ask)

        def symbol_info_tick(self, _sym):
            return self._tick

    # Before 1.20x ATR gain (e.g. only +$0.30 gain with ATR=1.5), initial SL must NOT shrink
    monkeypatch.setattr(be, "mt5", MockMT5(bid=3659.13, ask=3659.33))
    be.trail_stop_loss(pos, atr=1.5, entry_price=3658.83)
    assert modified == []

    # After >= 2.0x ATR gain (+$3.50), trail engages and tightens SL above BE cushion
    monkeypatch.setattr(be, "mt5", MockMT5(bid=3662.33, ask=3662.53))
    be.trail_stop_loss(pos, atr=1.5, entry_price=3658.83)
    assert len(modified) == 1
    assert modified[0] > 3658.83 + be.BE_CUSHION_MIN


def test_live_tick_reversal_blocks_falling_knife():
    # Reject 18:34-style entry when closed bar=3666.23 but live tick already dumped to 3665.79
    ok, reason = be._passes_entry_action_filters(
        "BUY", price=3666.23, ema=3661.01, atr=2.52,
        candle_open=3665.50, prev_close=3665.80, rsi_slope_5=3.0, live_price=3665.79,
    )
    assert ok is False
    assert "reversing" in reason


