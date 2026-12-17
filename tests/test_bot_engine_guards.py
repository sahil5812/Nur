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

    # 1. Spot valid pullback near EMA (within 1.4x ATR)
    setup = be._update_pullback_state(
        ustate, "Test", price=3652.90, ema=3651.26, atr=1.30,
        h1_trend=be.TREND_BULLISH, h4_trend=be.TREND_BEARISH, require_h4=False, now_ts=t0,
    )
    assert setup == be.TREND_BULLISH
    assert ustate["pullback_seen"] is True

    # 1b. Mid-air gap (> 1.4x ATR, like 18:40 gap=4.63 @ ATR=3.04) must NOT arm pullback
    ustate_midair = {"pullback_seen": False, "pullback_time": None, "pullback_dir": be.TREND_NONE}
    be._update_pullback_state(
        ustate_midair, "Test", price=3665.40, ema=3660.77, atr=3.04,
        h1_trend=be.TREND_BULLISH, h4_trend=be.TREND_BEARISH, require_h4=False, now_ts=t0,
    )
    assert ustate_midair["pullback_seen"] is False

    # 1c. Wrong-side breakdown (18:53 bug: price $5.36 BELOW EMA) must NOT arm Bullish Setup
    ustate_crash = {"pullback_seen": False, "pullback_time": None, "pullback_dir": be.TREND_NONE}
    be._update_pullback_state(
        ustate_crash, "Test", price=3655.09, ema=3660.46, atr=3.03,
        h1_trend=be.TREND_BULLISH, h4_trend=be.TREND_BEARISH, require_h4=False, now_ts=t0,
    )
    assert ustate_crash["pullback_seen"] is False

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


def test_mtf_bias_blocks_lagging_buy_and_catches_bearish_reversal():
    # Even if slow 200h H1 lags BULLISH, when H4=BEARISH and M5=BEARISH (no H1-fast flip yet), block BUY
    assert be._resolve_mtf_bias(
        h1_trend=be.TREND_BULLISH, h4_trend=be.TREND_BEARISH,
        m5_trend=be.TREND_BEARISH, h1_fast_trend=be.TREND_BULLISH,
    ) == be.TREND_NONE

    # When H4, M5, AND H1 EMA50 all turn BEARISH during a crash (like 18:45-19:06), follow BEARISH reversal
    assert be._resolve_mtf_bias(
        h1_trend=be.TREND_BULLISH, h4_trend=be.TREND_BEARISH,
        m5_trend=be.TREND_BEARISH, h1_fast_trend=be.TREND_BEARISH,
    ) == be.TREND_BEARISH

    # Standard aligned BUY passes when both H1 and M5 agree BULLISH
    assert be._resolve_mtf_bias(
        h1_trend=be.TREND_BULLISH, h4_trend=be.TREND_BEARISH,
        m5_trend=be.TREND_BULLISH, h1_fast_trend=be.TREND_BULLISH,
    ) == be.TREND_BULLISH

    # Mixed bounce under H1 EMA50 (M5=BULLISH, H1_EMA50=BEARISH, H1=BEARISH, H4=BEARISH) stays neutral
    assert be._resolve_mtf_bias(
        h1_trend=be.TREND_BEARISH, h4_trend=be.TREND_BEARISH,
        m5_trend=be.TREND_BULLISH, h1_fast_trend=be.TREND_BEARISH,
    ) == be.TREND_NONE

    # Sustained reversal above BOTH M5 EMA200 and H1 EMA50 catches new trend while slow H1/H4 lag
    assert be._resolve_mtf_bias(
        h1_trend=be.TREND_BEARISH, h4_trend=be.TREND_BEARISH,
        m5_trend=be.TREND_BULLISH, h1_fast_trend=be.TREND_BULLISH,
    ) == be.TREND_BULLISH

    # Strict require_h4 mode still blocks counter-H4 direction
    assert be._resolve_mtf_bias(
        h1_trend=be.TREND_BEARISH, h4_trend=be.TREND_BEARISH,
        m5_trend=be.TREND_BULLISH, h1_fast_trend=be.TREND_BULLISH,
        require_h4=True,
    ) == be.TREND_NONE


def test_calculate_lot_caps_risk_inflation(monkeypatch):
    monkeypatch.setattr(be, "mt5", SimpleNamespace(account_info=lambda: SimpleNamespace(balance=5000.0)))
    monkeypatch.setattr(be, "load_stats", lambda user_id=1: {"loss_streak": 0})
    monkeypatch.setattr(be, "RISK_PERCENT", 1.0)
    monkeypatch.setattr(be, "SL_ATR_MULT", 2.2)
    monkeypatch.setattr(be, "MIN_SL_POINTS", 3.20)
    # Previously score=100 + conv=1.5 + rf=1.3 blew base_lot * 2.73; now combined mult is capped <= 1.15
    lot = be.calculate_lot(atr=3.06, score=100, user_id=5, risk_multiplier=1.8, conviction=1.5, rf_prob=0.70)
    base_lot = (5000.0 * 0.01 * 1.8) / ((3.06 * 2.2) * 100.0)
    assert lot <= round(base_lot * 1.15, 2) + 0.01


def test_ema50_continuation_pullback_spots_clean_trend_retracements():
    # In a smooth uptrend (14:07-18:24 style), price pulls back to M1 EMA50 while 6x ATR above M1 EMA200
    ustate = {"pullback_seen": False, "pullback_time": None, "pullback_dir": be.TREND_NONE}
    be._update_pullback_state(
        ustate, "Test", price=3621.05, ema=3617.75, atr=1.22,
        h1_trend=be.TREND_BEARISH, h4_trend=be.TREND_BEARISH,
        m5_trend=be.TREND_BULLISH, h1_fast_trend=be.TREND_BULLISH,
        ema_fast=3623.57, now_ts=1000.0,
    )
    assert ustate["pullback_seen"] is True
    assert ustate["pullback_dir"] == be.TREND_BULLISH

    # Mixed bounce / below M1 EMA200 falls back to slow EMA200 anchor (must NOT use EMA50)
    anchor, name, cap = be._resolve_pullback_anchor(be.TREND_BULLISH, price=3615.0, ema=3617.75, atr=1.22, ema_fast=3620.0)
    assert name == "EMA200"
    assert anchor == 3617.75
    assert cap == be.MAX_PULLBACK_HOLD_ATR


def test_inr_currency_lot_sizing_and_margin_cap(monkeypatch):
    mock_mt5 = SimpleNamespace(
        ORDER_TYPE_BUY=0,
        account_info=lambda: SimpleNamespace(balance=5000.0, margin_free=5000.0),
        symbol_info_tick=lambda _s: SimpleNamespace(ask=3640.0, bid=3639.8),
        order_calc_profit=lambda _t, _s, vol, p1, p2: 10268.0 * vol * (p2 - p1),
        order_calc_margin=lambda _t, _s, vol, _p: 38312.0 * vol,  # ~383.12 INR per 0.01 lot at 1:1000
    )
    monkeypatch.setattr(be, "mt5", mock_mt5)
    monkeypatch.setattr(be, "config", SimpleNamespace(PAPER_TRADING=False))
    monkeypatch.setattr(be, "SYMBOL", "XAUUSDm")
    monkeypatch.setattr(be, "RISK_PERCENT", 1.0)
    monkeypatch.setattr(be, "SL_ATR_MULT", 2.2)
    monkeypatch.setattr(be, "MIN_SL_POINTS", 3.20)
    monkeypatch.setattr(be, "load_stats", lambda user_id=1: {"loss_streak": 0})

    # On 5000 INR, 1.0 lot * $1 = 10,268 INR -> calculate_lot must pick safe 0.01 lot, NOT 0.20 lots
    assert be._get_point_value_per_lot("XAUUSDm") == 10268.0
    lot = be.calculate_lot(atr=2.0, score=95, user_id=5, risk_multiplier=2.8, conviction=1.2, rf_prob=0.60)
    assert lot == 0.01

    # With 1:1000 leverage (383 INR / 0.01 lot), 0.05 lots (1915 INR <= 65% of 5000) fits; 0.15 lots gets capped down
    assert be._cap_lot_for_margin(0, "XAUUSDm", 0.01, 3640.0) == 0.01
    capped = be._cap_lot_for_margin(0, "XAUUSDm", 0.15, 3640.0)
    assert 0.05 <= capped <= 0.09

    # When paper mode is True, point_val remains standard 100.0
    monkeypatch.setattr(be, "config", SimpleNamespace(PAPER_TRADING=True))
    assert be._get_point_value_per_lot("XAUUSDm") == 100.0


def test_partial_tp_requires_splittable_volume(monkeypatch):
    sent_orders = []
    sl_updates = []

    mock_mt5 = SimpleNamespace(
        ORDER_TYPE_BUY=0,
        ORDER_TYPE_SELL=1,
        TRADE_ACTION_DEAL=1,
        ORDER_TIME_GTC=0,
        ORDER_FILLING_IOC=1,
        TRADE_RETCODE_DONE=10009,
        symbol_info_tick=lambda _s: SimpleNamespace(bid=3732.92, ask=3733.12),
        order_calc_profit=lambda _t, _s, vol, p1, p2: 10271.0 * vol * (p2 - p1),
        order_send=lambda req: sent_orders.append(req) or SimpleNamespace(retcode=10009),
    )
    monkeypatch.setattr(be, "mt5", mock_mt5)
    monkeypatch.setattr(be, "config", SimpleNamespace(PAPER_TRADING=False))
    monkeypatch.setattr(be, "SYMBOL", "XAUUSDm")
    monkeypatch.setattr(be, "DEVIATION", 20)
    monkeypatch.setattr(be, "SCALE_OUT_ATR_MULT", 1.0)
    monkeypatch.setattr(be, "BREAKEVEN_ATR_MULT", 0.5)
    monkeypatch.setattr(be, "PEAK_LOCK_ARM_ATR", 5.0)
    monkeypatch.setattr(be, "modify_sl", lambda _pos, new_sl: sl_updates.append(new_sl) or True)
    monkeypatch.setattr(be, "trail_stop_loss", lambda *a, **k: None)
    monkeypatch.setattr(be, "_handle_trade_closed", lambda *a, **k: None)
    monkeypatch.setattr(be, "logger", SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None))

    user = {"user_id": 5, "name": "Abusahil"}

    # 1. 0.01 min-lot must NOT execute partial close (would close 100% and double-log), moves SL to breakeven instead
    ustate_001 = {"entry_price": 3726.51, "peak_profit": 0.0, "partial_tp_done": False, "breakeven_done": False}
    pos_001 = SimpleNamespace(ticket=111, type=0, volume=0.01, profit=658.4, price_open=3726.51, sl=3716.32, magic=123456)
    be._manage_open_position(user, ustate_001, pos_001, price=3732.92, atr=4.0, rsi=58.0)
    assert sent_orders == []
    assert ustate_001["partial_tp_done"] is False
    assert ustate_001["breakeven_done"] is True
    assert len(sl_updates) == 1

    # 2. 0.02 lot MUST split 50% (closes 0.01, leaves 0.01 running at breakeven)
    ustate_002 = {"entry_price": 3726.51, "peak_profit": 0.0, "partial_tp_done": False, "breakeven_done": False}
    pos_002 = SimpleNamespace(ticket=222, type=0, volume=0.02, profit=1316.8, price_open=3726.51, sl=3716.32, magic=123456)
    be._manage_open_position(user, ustate_002, pos_002, price=3732.92, atr=4.0, rsi=58.0)
    assert len(sent_orders) == 1
    assert sent_orders[0]["volume"] == 0.01
    assert ustate_002["partial_tp_done"] is True
    assert ustate_002["breakeven_done"] is True


def test_opposite_rl_veto_guard():
    # 10:27 trap case: BUY candidate while PPO is 94.2% confident in SELL -> MUST veto
    vetoed, opp_dir, opp_conf = be._is_opposite_rl_veto(
        "BUY",
        "SELL",
        {"HOLD": 0.058, "BUY": 0.00013, "SELL": 0.9419},
        rl_degenerate=False,
    )
    assert vetoed is True
    assert opp_dir == "SELL"
    assert opp_conf == 0.9419

    # Winning case (20:21): PPO is HOLD (79.6%), BUY is 20.4% -> MUST NOT veto
    vetoed_hold, _, _ = be._is_opposite_rl_veto(
        "BUY",
        "HOLD",
        {"HOLD": 0.796, "BUY": 0.204, "SELL": 0.00003},
        rl_degenerate=False,
    )
    assert vetoed_hold is False

    # Weak opposite conviction (< 85%) or degenerate policy -> MUST NOT veto
    vetoed_weak, _, _ = be._is_opposite_rl_veto(
        "SELL",
        "BUY",
        {"HOLD": 0.25, "BUY": 0.72, "SELL": 0.03},
        rl_degenerate=False,
    )
    assert vetoed_weak is False
    vetoed_deg, _, _ = be._is_opposite_rl_veto(
        "BUY",
        "SELL",
        {"HOLD": 0.01, "BUY": 0.01, "SELL": 0.98},
        rl_degenerate=True,
    )
    assert vetoed_deg is False


def test_inr_pnl_threshold_and_sl_risk_budget_cap(monkeypatch):
    from agent import calculate_score

    # 1. Overbought 11:26 top (RSI=70.9 > 67.5) and overextended gap (> 2.6 * 2.68 = 6.97) blocked
    assert 70.9 > be.RSI_OVERBOUGHT_BLOCK
    ok_ext, reason_ext = be._passes_entry_action_filters(
        "BUY", price=3786.50, ema=3779.23, atr=2.68,
        candle_open=3784.00, prev_close=3784.50, rsi_slope_5=3.0,
    )
    assert ok_ext is False
    assert "overextended" in reason_ext

    # 2. On INR account (daily_profit_target=500), 211 INR must NOT award +10 Strong daily PnL
    base_stats = {"loss_streak": 0, "win_streak": 0, "today_pnl": 211.16}
    score_211, reasons_211 = calculate_score(
        True, True, 2.68, 3781.0, 3779.0, True,
        rsi=70.9, macd_line=2.3, macd_signal=1.9, direction="BUY",
        stats=base_stats, daily_loss_limit=-450.0, daily_profit_target=500.0,
    )
    assert "+10 Strong daily PnL" not in reasons_211
    assert score_211 == 75

    # 3. Live SL distance capped to <= 85% of DAILY_LOSS_LIMIT on 0.01 lot INR account
    mock_mt5 = SimpleNamespace(
        ORDER_TYPE_BUY=0,
        symbol_info_tick=lambda _s: SimpleNamespace(ask=3785.45, bid=3785.25),
        order_calc_profit=lambda _t, _s, vol, p1, p2: 10900.0 * vol * (p2 - p1),
    )
    monkeypatch.setattr(be, "mt5", mock_mt5)
    monkeypatch.setattr(be, "config", SimpleNamespace(PAPER_TRADING=False))
    monkeypatch.setattr(be, "DAILY_LOSS_LIMIT", -450.0)
    monkeypatch.setattr(be, "MIN_SL_POINTS", 3.20)
    capped_sl = be._cap_sl_for_risk_budget(5.91, lot=0.01, symbol="XAUUSDm", ref_price=3785.45)
    assert capped_sl == 3.51


def test_cooldown_countdown_and_peak_lock_tuning(monkeypatch):
    # 1. Cooldown remaining uses ceil so active cooldown never renders 0s while waiting to expire
    ustate = {"state": be.STATE_COOLDOWN, "last_trade_time": 1000.0, "custom_cooldown": 30, "ticket": None}
    assert be._compute_cooldown_remaining(ustate, now_ts=1029.2) == 1
    assert be._resolve_live_engine_state(ustate, cd_left=1) == be.STATE_COOLDOWN

    # Once elapsed >= 30s (cd_left == 0), state clears immediately from COOLDOWN to WAITING (no Cooldown 0s stuck bug)
    assert be._compute_cooldown_remaining(ustate, now_ts=1030.0) == 0
    assert be._resolve_live_engine_state(ustate, cd_left=0) == be.STATE_WAITING
    assert ustate["state"] == be.STATE_WAITING

    # 2. Peak Profit Lock arms at 1.50x ATR (~+400 INR on 0.01 lot) and locks >=75% of peak (avoids +451 -> +196 bleed)
    closed_calls = []
    monkeypatch.setattr(be, "mt5", SimpleNamespace(ORDER_TYPE_BUY=0, ORDER_TYPE_SELL=1))
    monkeypatch.setattr(be, "config", SimpleNamespace(PAPER_TRADING=False))
    monkeypatch.setattr(be, "SYMBOL", "XAUUSDm")
    monkeypatch.setattr(be, "_get_point_value_per_lot", lambda _s, ref_price=None: 10600.0)
    monkeypatch.setattr(be, "close_single_position", lambda pos, px, reason, uid: closed_calls.append((pos.ticket, reason, pos.profit)) or True)
    monkeypatch.setattr(be, "logger", SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None))

    ustate_trade = {"entry_price": 3785.69, "peak_profit": 451.87, "partial_tp_done": False, "breakeven_done": True}
    pos = SimpleNamespace(ticket=801832727, type=0, volume=0.01, profit=330.0, price_open=3785.69, sl=3786.14, magic=123456)
    be._manage_open_position({"user_id": 5, "name": "Abusahil"}, ustate_trade, pos, price=3788.80, atr=2.50, rsi=68.0)
    assert len(closed_calls) == 1
    assert closed_calls[0][1] == "Peak Profit Lock"
    assert closed_calls[0][2] == 330.0


def test_ema50_deep_retracement_does_not_reset_and_respot_same_tick():
    # Regression for 10:35-10:48 loop: when gap from EMA50 exceeds MAX_PULLBACK_HOLD_ATR,
    # reset must NOT immediately re-spot pullback_seen on the same bar
    ustate = {"pullback_seen": True, "pullback_time": 1000.0, "pullback_dir": be.TREND_BULLISH}
    be._update_pullback_state(
        ustate, "Abusahil", price=3775.80, ema=3769.55, atr=1.37,
        h1_trend=be.TREND_BULLISH, h4_trend=be.TREND_BEARISH,
        m5_trend=be.TREND_BULLISH, h1_fast_trend=be.TREND_BULLISH,
        ema_fast=3781.22, now_ts=1060.0,
    )
    assert ustate["pullback_seen"] is False


def test_counter_h4_rf_cutoff_and_spike_candle_guard():
    # 1. True exhaustion spike (> 1.60x ATR, e.g. +$4.50 jump in 1 minute @ ATR=2.5) must be blocked
    ok_spike, reason_spike = be._passes_entry_action_filters(
        "BUY", price=3780.70, ema=3776.64, atr=2.50,
        candle_open=3776.20, prev_close=3776.20, rsi_slope_5=16.0,
    )
    assert ok_spike is False
    assert "spike" in reason_spike

    # Normal breakdown candle (~0.95x ATR @ 2.23x ATR gap with prior 5-bar pullback RSI bounce +8.4) MUST PASS (20:55 regression)
    ok_pullback_sell, _ = be._passes_entry_action_filters(
        "SELL", price=3629.69, ema=3637.47, atr=3.49,
        candle_open=3633.00, prev_close=3633.00, rsi_slope_5=8.4,
    )
    assert ok_pullback_sell is True

    # Calm post-pullback bounce (+$0.80 move @ ATR=2.5) passes
    ok_calm, _ = be._passes_entry_action_filters(
        "BUY", price=3777.80, ema=3776.64, atr=2.50,
        candle_open=3777.00, prev_close=3777.10, rsi_slope_5=3.0,
    )
    assert ok_calm is True

    # 2. Counter-H4 setups reject <50.8% coin flips (like 49.9% on 19:01) while keeping >=50.8% and aligned H4 >=48%
    th_c_sust = be._compute_rf_threshold(counter_h4=True, score=95, mtf_sustained=True, rl_strong=False)
    th_c_weak = be._compute_rf_threshold(counter_h4=True, score=78, mtf_sustained=False, rl_strong=False)
    th_with_h4 = be._compute_rf_threshold(counter_h4=False, score=78, mtf_sustained=True, rl_strong=False)
    assert th_c_sust == 0.508
    assert th_c_weak == 0.520
    assert th_with_h4 == 0.480


def test_efficiency_ratio_directional_index_and_atr_zscore():
    import numpy as np
    from indicators.trend_strength import (
        calculate_efficiency_ratio,
        calculate_directional_index,
        has_directional_edge,
        compute_rolling_atr_zscore,
    )

    # Choppy alternating closes -> very low ER60 (< 0.08)
    choppy = [3750.0 + (2.0 if i % 2 == 0 else -2.0) for i in range(65)]
    er_chop = calculate_efficiency_ratio(choppy, period=60)
    assert er_chop < 0.08

    # Clean directional downtrend -> high ER60 and -DI > +DI
    closes_dn = [3760.0 - 0.5 * i for i in range(65)]
    highs_dn = [c + 0.4 for c in closes_dn]
    lows_dn = [c - 0.4 for c in closes_dn]
    er_trend = calculate_efficiency_ratio(closes_dn, period=60)
    adx, pdi, mdi = calculate_directional_index(highs_dn, lows_dn, closes_dn, period=14)
    assert er_trend > 0.90
    assert mdi > pdi
    assert adx > 25.0

    # Chop filter blocks low-ER and wrong-DI setups in _passes_entry_action_filters
    ok_chop, reason_chop = be._passes_entry_action_filters(
        "SELL", price=3740.0, ema=3742.0, atr=2.5,
        candle_open=3741.0, prev_close=3741.0, rsi_slope_5=-2.0,
        er60=er_chop, plus_di=18.0, minus_di=28.0,
    )
    assert ok_chop is False
    assert "choppy" in reason_chop

    ok_di, reason_di = be._passes_entry_action_filters(
        "SELL", price=3740.0, ema=3742.0, atr=2.5,
        candle_open=3741.0, prev_close=3741.0, rsi_slope_5=-2.0,
        er60=0.20, plus_di=30.0, minus_di=18.0,
    )
    assert ok_di is False
    assert "DI" in reason_di

    ok_weak_di, reason_weak_di = be._passes_entry_action_filters(
        "SELL", price=3740.0, ema=3742.0, atr=2.5,
        candle_open=3741.0, prev_close=3741.0, rsi_slope_5=-2.0,
        er60=0.20, plus_di=20.0, minus_di=21.0,
    )
    assert ok_weak_di is False
    assert "DI" in reason_weak_di

    ok_edge, _ = has_directional_edge("SELL", er60=er_trend, plus_di=pdi, minus_di=mdi, min_di_diff=be.MIN_DI_DIFF)
    assert ok_edge is True

    # EMA50 continuation must be rejected beyond 4.5x ATR from slow EMA200 (blocks late snapback chases)
    ustate_far = {"pullback_seen": False, "pullback_time": None, "pullback_dir": be.TREND_NONE}
    be._update_pullback_state(
        ustate_far, "Test", price=3625.0, ema=3617.0, atr=1.22,
        h1_trend=be.TREND_BULLISH, h4_trend=be.TREND_BULLISH,
        m5_trend=be.TREND_BULLISH, h1_fast_trend=be.TREND_BULLISH,
        ema_fast=3624.5, now_ts=1000.0,
    )
    assert ustate_far["pullback_seen"] is False

    # Rolling ATR Z-score on ~$3780 Gold (ATR ~$4.0) remains centered near 0, not pegged at +3.0
    z_atr = compute_rolling_atr_zscore(highs_dn, lows_dn, closes_dn, atr_period=14, lookback=60)
    assert -1.5 <= z_atr <= 1.5
    assert np.isfinite(z_atr)


def test_rl_agent_macd_atr_normalization_and_windfall_peak_lock(monkeypatch):
    import numpy as np
    from rl.agent import RLAgent

    obs_with_atr = RLAgent._build_observation({
        "rsi": 55.0,
        "macd_hist": 2.0,
        "atr": 4.0,
        "ema_distance_pct": 0.1,
        "atr_normalized": 0.2,
        "hour": 14,
        "session": 2,
        "position": 0,
    })
    assert np.isclose(obs_with_atr[1], np.tanh(2.0 / 4.0), atol=1e-6)

    # Min-lot windfall (peak ₹735.84 >= 1.25x DAILY_PROFIT_TARGET ₹500) locks >=88% (~₹647) instead of 75% (₹551)
    closed_calls = []
    monkeypatch.setattr(be, "mt5", SimpleNamespace(ORDER_TYPE_BUY=0, ORDER_TYPE_SELL=1))
    monkeypatch.setattr(be, "config", SimpleNamespace(PAPER_TRADING=False, DAILY_PROFIT_TARGET=500.0))
    monkeypatch.setattr(be, "DAILY_PROFIT_TARGET", 500.0)
    monkeypatch.setattr(be, "SYMBOL", "XAUUSDm")
    monkeypatch.setattr(be, "_get_point_value_per_lot", lambda _s, ref_price=None: 10600.0)
    monkeypatch.setattr(be, "close_single_position", lambda pos, px, reason, uid: closed_calls.append((pos.ticket, reason, pos.profit)) or True)
    monkeypatch.setattr(be, "logger", SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None))

    ustate_windfall = {"entry_price": 3741.79, "peak_profit": 735.84, "partial_tp_done": False, "breakeven_done": True}
    pos_windfall = SimpleNamespace(ticket=999001, type=1, volume=0.01, profit=645.0, price_open=3741.79, sl=3739.0, magic=123456)
    be._manage_open_position({"user_id": 5, "name": "Abusahil"}, ustate_windfall, pos_windfall, price=3735.70, atr=2.50, rsi=25.0)
    assert len(closed_calls) == 1
    assert closed_calls[0][1] == "Peak Profit Lock"
    assert closed_calls[0][2] == 645.0

    # High-ATR min-lot daily-target hit (20:51 case: ATR=4.22 -> ATR arm=671 > 500 target, peak=523.96):
    # Arm cap (80% of 500 = 400) arms lock, and 80% target keep ratio (419.17) leaves room past 500 while blocking bleed to 199.80
    assert be._compute_peak_lock_arm_threshold(4.22, 0.01, 10600.0, daily_profit_target=500.0) == 400.0
    assert be._compute_peak_lock_keep_ratio(523.96, 4.22, 0.01, 10600.0, daily_profit_target=500.0) == 0.80
    ustate_high_atr = {"entry_price": 3678.64, "peak_profit": 523.96, "partial_tp_done": False, "breakeven_done": True}
    pos_high_atr = SimpleNamespace(ticket=999002, type=1, volume=0.01, profit=415.0, price_open=3678.64, sl=3676.69, magic=123456)
    be._manage_open_position({"user_id": 5, "name": "Abusahil"}, ustate_high_atr, pos_high_atr, price=3674.30, atr=4.22, rsi=38.0)
    assert len(closed_calls) == 2
    assert closed_calls[1][1] == "Peak Profit Lock"
    assert closed_calls[1][2] == 415.0


def test_single_loss_score_recovery_and_anti_chop_ttl():
    from agent import calculate_score

    # 20:30 regression: single normal SL (-410.17 on -450 limit, loss_streak=1) + MACD bearish (+10)
    # must NOT be double-penalized -30 down to 65/75; should score 75 and allow recovery setup
    stats_1loss = {"loss_streak": 1, "win_streak": 0, "today_pnl": -410.17}
    score_1l, reasons_1l = calculate_score(
        True, True, 3.0, 3668.65, 3671.50, True,
        rsi=38.4, macd_line=-0.326, macd_signal=0.315, direction="SELL",
        stats=stats_1loss, daily_loss_limit=-450.0, daily_profit_target=500.0,
    )
    assert score_1l == 75
    assert "-10 Daily PnL weak" in reasons_1l

    # Two-loss streak retains full -20 Daily PnL weak + -20 streak penalty to stop revenge chop
    stats_2loss = {"loss_streak": 2, "win_streak": 0, "today_pnl": -410.17}
    score_2l, reasons_2l = calculate_score(
        True, True, 3.0, 3668.65, 3671.50, True,
        rsi=38.4, macd_line=-0.326, macd_signal=0.315, direction="SELL",
        stats=stats_2loss, daily_loss_limit=-450.0, daily_profit_target=500.0,
    )
    assert score_2l == 55
    assert "-20 Daily PnL weak" in reasons_2l

    # anti-chop price blocks within 10 minutes (< 600s), expires cleanly after 10 minutes
    t0 = 1_700_000_000.0
    ok_recent, reason_recent = be._passes_entry_action_filters(
        "SELL", price=3670.59, ema=3673.50, atr=3.0,
        candle_open=3672.00, prev_close=3671.80, rsi_slope_5=-1.0,
        last_loss_price=3670.16, last_loss_time=t0, now_ts=t0 + 300.0,
        er60=0.076, plus_di=14.2, minus_di=24.1,
    )
    assert ok_recent is False
    assert "anti-chop" in reason_recent

    ok_expired, _ = be._passes_entry_action_filters(
        "SELL", price=3670.59, ema=3673.50, atr=3.0,
        candle_open=3672.00, prev_close=3671.80, rsi_slope_5=-1.0,
        last_loss_price=3670.16, last_loss_time=t0, now_ts=t0 + 650.0,
        er60=0.076, plus_di=14.2, minus_di=24.1,
    )
    assert ok_expired is True









