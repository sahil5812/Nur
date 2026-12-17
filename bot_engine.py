"""
bot_engine.py — Nur Trading Bot Core Engine (Phase 2 — Intelligence Layer)

Phase 2 additions over Phase 1:
  - H4 timeframe bias (3-TF: H4 bias → H1 confirm → M1 entry)
  - RSI(14) filter fed into calculate_score()
  - MACD(12,26,9) confirmation fed into calculate_score()
  - Market regime detection (TRENDING/RANGING/BREAKOUT/HIGH_VOLATILITY)
  - Regime-adaptive score thresholds
  - News filter (NFP/CPI/FOMC blackout windows)
  - Session name tagging on every trade log
  - EMA history buffer for regime detection
"""

import time
import math
from datetime import datetime, timezone, timedelta

# ─── Lazy-loaded module references (populated by _lazy_init) ──
# These are set to None at module level and populated once main() runs.
# This prevents heavy imports (MT5 DLLs, torch, numpy, stable_baselines3)
# from blocking the application's startup sequence.
mt5 = None
config = None
shared_state = None

update_stats = load_stats = check_daily_lock = check_profit_lock = log_trade = None
_raw_conn = None
_current_atr = 2.0
_current_ema = None
calculate_score = None
trading_session_open = None
spread_ok = None
write_status = None
connect_mt5 = ensure_connected = None
calculate_rsi = None
calculate_macd = None
calculate_efficiency_ratio = calculate_directional_index = has_directional_edge = compute_rolling_atr_zscore = None
detect_regime = get_threshold = None
REGIME_LABELS = None
is_news_window = None

logger = None
trade_log = None

# ─── State machine ────────────────────────────────────────────
STATE_WAITING       = "WAITING"
STATE_IN_TRADE      = "IN_TRADE"
STATE_COOLDOWN      = "COOLDOWN"
STATE_LIMIT_REACHED = "LIMIT_REACHED"
STATE_DAILY_LOCKED  = "DAILY_LOSS_LOCKED"
STATE_PROFIT_LOCKED = "PROFIT_LOCKED"
TREND_NONE     = "NONE"
TREND_BULLISH  = "BULLISH"
TREND_BEARISH  = "BEARISH"

# Global fallback placeholders for backward compatibility
state             = STATE_WAITING
trend             = TREND_NONE
pullback_seen     = False
last_trade_time   = None
last_candle_time  = None
last_known_profit = 0.0

# Dynamic isolated user states map (multi-tenant SaaS)
_user_states = {}

# Trade metadata (for logging)
_current_score       = 0
_current_entry_price = 0.0
_current_sl          = 0.0
_current_lot         = 0.0
_entry_time: str | None = None
_current_regime      = "TRENDING"

# EMA history for regime detection
_ema_history: list[float] = []
_atr_history: list[float] = []

# Paper trader & RL agent (lazy-initialized)
_paper = None
_rl_agent = None
_rf_filter = None

# ─── Constants (set after config loads) ───────────────────────
SYMBOL = SLEEP_TIME = COOLDOWN_SECONDS = DEVIATION = None
EMA_MIN_BUFFER = ATR_MULTIPLIER = TRAIL_ATR_MULT = PULLBACK_ATR_MULT = None
SL_ATR_MULT = 2.2
MIN_SL_POINTS = 3.20
RISK_PERCENT = DAILY_LOSS_LIMIT = DAILY_PROFIT_TARGET = None
MAX_TRADES_PER_DAY = MIN_SCORE = EMA_PERIOD = ATR_PERIOD = None
M1_TF = M5_TF = H1_TF = H4_TF = None
REQUIRE_H4_ALIGNMENT = None

# Loss protection, Scale-Out, TP, Peak Lock, Pullback & RSI/RL guards
LOSS_LOCK_EXPIRE_HOURS = 24
RSI_OVERSOLD_BLOCK   = 32.5   # Block SELL entries when RSI is below this (market already exhausted)
RSI_OVERBOUGHT_BLOCK = 67.5   # Block BUY entries when RSI is above this (do not buy overbought tops like RSI 70.9)
BREAKEVEN_ATR_MULT   = 1.20   # Wait past Partial TP (1.0x ATR) before BE so M1 noise doesn't choke winners
BE_CUSHION_MIN       = 0.25   # Lock at least $0.25 past entry when BE arms to prevent spread/slippage loss
SCALE_OUT_ATR_MULT   = 1.0    # Bank 50% partial profit once gain reaches this × ATR
TP_ATR_MULT          = 8.0    # Safety hard Take-Profit target (8× ATR windfall cap)
PEAK_LOCK_ARM_ATR    = 1.50   # Arm peak-profit protection once gain reaches 1.50× ATR (~₹400 on 0.01 INR)
PEAK_LOCK_KEEP_RATIO = 0.75   # Book 100% profit if floating profit retraces >25% from peak
PEAK_LOCK_WINDFALL_ATR  = 2.80  # Tighten peak lock once trade reaches 2.80× ATR windfall zone
PEAK_LOCK_TARGET_KEEP   = 0.80  # Keep >=80% once min-lot crosses daily target (room to run past ₹500 to ₹700+)
PEAK_LOCK_WINDFALL_KEEP = 0.88  # Keep >=88% of peak on big windfalls (>=2.80× ATR or >=1.40× daily target / ₹700+)
MIN_EFFICIENCY_RATIO    = 0.07  # Kaufman ER60 anti-chop threshold (captures clean 0.076 breakdowns while blocking <0.07 chop)
MIN_DI_DIFF             = 1.50  # Require meaningful +DI/-DI directional dominance (validated OOS +189% VAL net)
ANTI_CHOP_TTL_SECS      = 600   # Expire anti-chop price lock 10 minutes after a losing trade
MAX_PULLBACK_AGE_SECS = 900   # Expire stale pullback flags after 15 minutes
MAX_PULLBACK_HOLD_ATR = 3.8   # Reset pullback_seen if price moves >3.8× ATR away from anchor EMA
MAX_CONTINUATION_EMA200_ATR = 4.5   # Cap EMA50 trend continuations to <=4.5× ATR of EMA200 (blocks late snapbacks)
MAX_ENTRY_EMA_ATR     = 2.6   # Allow pullback confirmation closes up to 2.6× ATR while blocking chasing tops
MAX_SPIKE_CANDLE_ATR  = 1.60  # Only block true exhaustion spikes >1.60× ATR (lets 0.95-1.5x breakout bars pass)
MIN_RL_EDGE_CONF      = 0.55  # Ignore near-uniform PPO coin-flips (~0.37) when boosting conviction/RF
OPPOSITE_RL_VETO_CONF = 0.85  # Block entries when PPO strongly predicts the opposite direction


def _is_opposite_rl_veto(
    cand_dir: str,
    rl_action: str,
    rl_conf: dict[str, float] | None,
    rl_degenerate: bool = False,
) -> tuple[bool, str, float]:
    """Return (vetoed, opposite_direction, opposite_confidence) when PPO strongly opposes cand_dir."""
    if rl_degenerate or cand_dir not in ("BUY", "SELL"):
        return False, "", 0.0
    opp_dir = "SELL" if cand_dir == "BUY" else "BUY"
    opp_conf = float((rl_conf or {}).get(opp_dir, 0.0) or 0.0)
    return (rl_action == opp_dir and opp_conf >= OPPOSITE_RL_VETO_CONF), opp_dir, opp_conf


def _compute_rf_threshold(
    counter_h4: bool,
    score: int,
    mtf_sustained: bool,
    rl_strong: bool,
) -> float:
    """Require strict >50% RF probability when trading against H4 macro trend, gentler when H4 aligns."""
    if counter_h4:
        return 0.508 if (score >= 85 and (mtf_sustained or rl_strong)) else 0.520
    return 0.460 if (score >= 85 and rl_strong) else 0.480

_last_rt_manage_ts = 0.0

_initialized = False


def _lazy_init():
    """
    Import all heavy modules and set up constants.
    Called ONCE at the start of main() — never at module import time.
    This keeps 'from bot_engine import main' extremely fast.
    """
    global mt5, config, shared_state, _initialized
    global update_stats, load_stats, check_daily_lock, check_profit_lock, log_trade
    global calculate_score, trading_session_open, spread_ok, write_status
    global connect_mt5, ensure_connected
    global calculate_rsi, calculate_macd
    global calculate_efficiency_ratio, calculate_directional_index, has_directional_edge, compute_rolling_atr_zscore
    global detect_regime, get_threshold, REGIME_LABELS, is_news_window
    global logger, trade_log
    global _paper, _rl_agent, _rf_filter
    global SYMBOL, M1_TF, M5_TF, H1_TF, H4_TF, EMA_PERIOD, ATR_PERIOD
    global SLEEP_TIME, COOLDOWN_SECONDS, DEVIATION
    global EMA_MIN_BUFFER, ATR_MULTIPLIER, TRAIL_ATR_MULT, SL_ATR_MULT, MIN_SL_POINTS, PULLBACK_ATR_MULT
    global RISK_PERCENT, DAILY_LOSS_LIMIT, DAILY_PROFIT_TARGET
    global MAX_TRADES_PER_DAY, MIN_SCORE

    if _initialized:
        return

    import MetaTrader5 as _mt5
    mt5 = _mt5

    import config as _config
    config = _config

    import shared_state as _shared_state
    shared_state = _shared_state

    # Initialize Storage and Broker objects for Telegram Bot compatibility
    from data.storage import Storage
    from core.execution import Broker
    storage_inst = Storage()
    broker_inst = Broker(storage_inst)
    shared_state.storage = storage_inst
    shared_state.broker = broker_inst

    from database.stats_db import (
        update_stats as _us, load_stats as _ls,
        check_daily_lock as _cdl, check_profit_lock as _cpl, log_trade as _lt,
    )
    update_stats = _us; load_stats = _ls
    check_daily_lock = _cdl; check_profit_lock = _cpl; log_trade = _lt
    from database.db import _raw_conn as _rc
    globals()["_raw_conn"] = _rc

    from agent import calculate_score as _cs
    calculate_score = _cs
    from sessions import trading_session_open as _tso
    trading_session_open = _tso
    from filters import spread_ok as _sok
    spread_ok = _sok
    from utils.status_writer import write_status as _ws
    write_status = _ws
    from utils.logger import get_logger, get_trade_logger
    logger = get_logger(__name__)
    trade_log = get_trade_logger()
    from utils.mt5_connector import ensure_connected as _ec, connect_mt5 as _cmt5
    ensure_connected = _ec; connect_mt5 = _cmt5

    # Phase 2
    from indicators.rsi import calculate_rsi as _crsi
    calculate_rsi = _crsi
    from indicators.macd import calculate_macd as _cmacd
    calculate_macd = _cmacd
    from indicators.trend_strength import (
        calculate_efficiency_ratio as _cer,
        calculate_directional_index as _cdi,
        has_directional_edge as _hde,
        compute_rolling_atr_zscore as _catrz,
    )
    calculate_efficiency_ratio = _cer
    calculate_directional_index = _cdi
    has_directional_edge = _hde
    compute_rolling_atr_zscore = _catrz
    from intelligence.regime import detect_regime as _dr, get_threshold as _gt, LABELS as _rl
    detect_regime = _dr; get_threshold = _gt; REGIME_LABELS = _rl
    from intelligence.news_filter import is_news_window as _inw
    is_news_window = _inw

    from paper.paper_trader import PaperTrader
    _paper_inst = PaperTrader() if config.PAPER_TRADING else None
    _paper = _paper_inst

    # Phase 4: RL agent
    from rl.agent import RLAgent
    _rl_agent_inst = RLAgent()

    # Phase 5: Random Forest Meta-Filter (Pruning & Trade Filter)
    try:
        from intelligence.rf_filter import RandomForestMetaFilter
        _rf_filter_inst = RandomForestMetaFilter()
        _rf_filter_inst.load()
    except Exception as exc:
        _rf_filter_inst = None

    # Assign to globals used by rest of module
    globals()['_paper'] = _paper_inst
    globals()['_rl_agent'] = _rl_agent_inst
    globals()['_rf_filter'] = _rf_filter_inst

    # ─── Constants ────────────────────────────────────────────
    SYMBOL       = config.SYMBOL
    try:
        s_info = mt5.symbol_info(SYMBOL)
        if s_info is None:
            alt = SYMBOL[:-1] if SYMBOL.endswith("m") else f"{SYMBOL}m"
            if mt5.symbol_info(alt) is not None:
                SYMBOL = alt
        mt5.symbol_select(SYMBOL, True)
    except Exception:
        pass
    M1_TF        = mt5.TIMEFRAME_M1
    M5_TF        = mt5.TIMEFRAME_M5
    H1_TF        = mt5.TIMEFRAME_H1
    H4_TF        = mt5.TIMEFRAME_H4
    EMA_PERIOD   = config.EMA_PERIOD
    ATR_PERIOD   = config.ATR_PERIOD
    SLEEP_TIME   = 0.2
    COOLDOWN_SECONDS    = config.COOLDOWN_SECONDS
    DEVIATION           = 20
    EMA_MIN_BUFFER      = 1.0       # legacy, kept for backward compat
    PULLBACK_ATR_MULT   = 1.4       # require genuine pullback close to EMA (< 1.4x ATR) instead of mid-air entries
    ATR_MULTIPLIER      = 0.20      # relaxed from 0.5 to allow bounce execution near EMA
    TRAIL_ATR_MULT      = 1.2
    SL_ATR_MULT         = 2.2       # Upgraded from 1.8 to 2.2 for breathing room against M1 Gold noise
    MIN_SL_POINTS       = 3.20      # Minimum $3.20 SL floor so low-ATR M1 wicks do not snipe entries
    RISK_PERCENT        = config.RISK_PERCENT
    DAILY_LOSS_LIMIT    = config.DAILY_LOSS_LIMIT
    DAILY_PROFIT_TARGET = config.DAILY_PROFIT_TARGET
    MAX_TRADES_PER_DAY  = config.MAX_TRADES_PER_DAY
    MIN_SCORE           = config.MIN_SCORE_TO_TRADE
    REQUIRE_H4_ALIGNMENT = getattr(config, "REQUIRE_H4_ALIGNMENT", False)


    _initialized = True
    logger.info("Bot engine modules loaded (lazy init complete)")



# ─── Helpers ──────────────────────────────────────────────────

def _get_user_state(user_id: int) -> dict:
    """Helper to lazily fetch or initialize isolated state parameters per tenant user."""
    if user_id not in _user_states:
        _user_states[user_id] = {
            "state": STATE_WAITING,
            "trend": TREND_NONE,
            "pullback_seen": False,
            "pullback_time": None,
            "pullback_dir": TREND_NONE,
            "last_trade_time": None,
            "last_known_profit": 0.0,
            "entry_price": 0.0,
            "sl": 0.0,
            "lot": 0.0,
            "score": 0,
            "entry_time": None,
            "ticket": None,
            "breakeven_done": False,
            "partial_tp_done": False,
            "peak_profit": 0.0,
            "tp": 0.0,
            "custom_cooldown": 30,
            "last_loss_price": 0.0,
            "last_loss_time": 0.0,
            "last_trade_pnl": 0.0,
        }
    return _user_states[user_id]


def _compute_sl_distance(atr: float) -> float:
    """Return initial SL distance in price points, respecting MIN_SL_POINTS floor."""
    sl_mult = SL_ATR_MULT if SL_ATR_MULT is not None else 2.2
    return max(float(atr) * float(sl_mult), float(MIN_SL_POINTS))


def _cap_sl_for_risk_budget(sl_dist: float, lot: float, symbol: str, ref_price: float | None = None) -> float:
    """Cap live initial SL so a single min-lot trade cannot lose more than 85% of DAILY_LOSS_LIMIT."""
    if getattr(config, "PAPER_TRADING", True) or lot <= 0:
        return sl_dist
    raw_limit = DAILY_LOSS_LIMIT if DAILY_LOSS_LIMIT is not None else getattr(config, "DAILY_LOSS_LIMIT", None)
    if raw_limit is None or abs(float(raw_limit)) <= 0:
        return sl_dist
    point_val = _get_point_value_per_lot(symbol, ref_price=ref_price)
    if point_val <= 0:
        return sl_dist
    budget = abs(float(raw_limit)) * 0.85
    if sl_dist * lot * point_val <= budget:
        return sl_dist
    floor = float(MIN_SL_POINTS or 3.20)
    capped = max(floor, round(budget / (lot * point_val), 2))
    return min(sl_dist, capped)


def _compute_breakeven_sl(order_type: int, entry_price: float, safe_atr: float, current_price: float) -> float:
    """Return cushioned breakeven SL slightly in profit so spread/slippage cannot turn BE into a loss."""
    cushion = max(BE_CUSHION_MIN, safe_atr * 0.12)
    if order_type == 0:  # BUY (mt5.ORDER_TYPE_BUY == 0)
        cushioned = round(entry_price + cushion, 2)
        return cushioned if current_price > cushioned + 0.10 else round(entry_price, 2)
    cushioned = round(entry_price - cushion, 2)
    return cushioned if current_price < cushioned - 0.10 else round(entry_price, 2)


def _resolve_mtf_bias(
    h1_trend: str,
    h4_trend: str,
    m5_trend: str | None = None,
    h1_fast_trend: str | None = None,
    require_h4: bool = False,
) -> str:
    """Resolve active directional bias from H1, M5, and H4 without getting trapped by 8-day H1 EMA200 lag."""
    bias = TREND_NONE
    if m5_trend is None:
        bias = h1_trend
    elif h1_trend == m5_trend and h1_trend != TREND_NONE:
        bias = h1_trend
    elif (
        h4_trend != TREND_NONE
        and m5_trend == h4_trend
        and h1_fast_trend == h4_trend
    ):
        # Active reversal: H4 macro + 2-day H1 EMA50 + M5 EMA200 all agree while slow 200h H1 EMA lags
        bias = h4_trend
    elif (
        m5_trend != TREND_NONE
        and h1_fast_trend is not None
        and m5_trend == h1_fast_trend
    ):
        # Sustained 2-day reversal: both M5 EMA200 (16h) and H1 EMA50 (50h) agree while slow 200h H1/H4 lag
        bias = m5_trend

    if require_h4:
        if bias == TREND_BULLISH and h4_trend == TREND_BEARISH:
            return TREND_NONE
        if bias == TREND_BEARISH and h4_trend == TREND_BULLISH:
            return TREND_NONE
    return bias


def _resolve_pullback_anchor(
    setup_dir: str,
    price: float,
    ema: float,
    atr: float,
    ema_fast: float | None = None,
) -> tuple[float, str, float]:
    """Use M1 EMA50 for established trend continuations so calm trends aren't starved waiting for M1 EMA200."""
    use_fast = (
        ema_fast is not None
        and (
            (setup_dir == TREND_BULLISH and ema_fast > ema and price > ema)
            or (setup_dir == TREND_BEARISH and ema_fast < ema and price < ema)
        )
    )
    if use_fast:
        return float(ema_fast), "EMA50", MAX_CONTINUATION_EMA200_ATR
    return float(ema), "EMA200", MAX_PULLBACK_HOLD_ATR


def _update_pullback_state(
    ustate: dict,
    user_name: str,
    price: float,
    ema: float,
    atr: float,
    h1_trend: str,
    h4_trend: str,
    require_h4: bool = False,
    now_ts: float | None = None,
    m5_trend: str | None = None,
    h1_fast_trend: str | None = None,
    ema_fast: float | None = None,
) -> str:
    """Refresh, spot, or expire pullback_seen so stale setups never chase tops or arm on wrong-side breakdowns."""
    ts = time.time() if now_ts is None else now_ts
    safe_atr = max(float(atr), 0.1)
    pb_mult = PULLBACK_ATR_MULT if PULLBACK_ATR_MULT is not None else 1.4
    pb_buffer = safe_atr * pb_mult

    setup_dir = _resolve_mtf_bias(
        h1_trend, h4_trend, m5_trend=m5_trend, h1_fast_trend=h1_fast_trend, require_h4=require_h4
    )
    anchor_ema, anchor_name, slow_cap_atr = _resolve_pullback_anchor(
        setup_dir, price, ema, safe_atr, ema_fast=ema_fast
    )
    signed_diff = price - anchor_ema
    gap = abs(signed_diff)
    slow_gap = abs(price - ema)

    if ustate.get("pullback_seen"):
        pb_dir = ustate.get("pullback_dir")
        pb_ts = ustate.get("pullback_time")
        reset_reason = None
        if setup_dir == TREND_NONE or pb_dir not in (None, TREND_NONE, setup_dir):
            reset_reason = "trends misaligned"
        elif gap > safe_atr * MAX_PULLBACK_HOLD_ATR or slow_gap > safe_atr * slow_cap_atr:
            reset_reason = f"price ran away from {anchor_name} (gap={gap:.2f})"
        elif pb_ts is not None and (ts - pb_ts) > MAX_PULLBACK_AGE_SECS:
            reset_reason = f"stale pullback expired ({int(ts - pb_ts)}s > {MAX_PULLBACK_AGE_SECS}s)"
        if reset_reason:
            if logger:
                logger.info(f"User {user_name} pullback reset ({reset_reason}).")
            ustate["pullback_seen"] = False
            ustate["pullback_time"] = None
            ustate["pullback_dir"] = TREND_NONE

    if anchor_name == "EMA50":
        # Inside a clean EMA50>EMA200 trend, any retracement between slow EMA200 and EMA50+pb_buffer is a valid pullback
        in_bull_zone = setup_dir == TREND_BULLISH and (ema <= price <= anchor_ema + pb_buffer)
        in_bear_zone = setup_dir == TREND_BEARISH and (anchor_ema - pb_buffer <= price <= ema)
    else:
        in_bull_zone = setup_dir == TREND_BULLISH and (-safe_atr * 1.0 <= signed_diff <= pb_buffer)
        in_bear_zone = setup_dir == TREND_BEARISH and (-pb_buffer <= signed_diff <= safe_atr * 1.0)
    if (
        (in_bull_zone or in_bear_zone)
        and gap <= safe_atr * MAX_PULLBACK_HOLD_ATR
        and slow_gap <= safe_atr * slow_cap_atr
    ):
        if not ustate.get("pullback_seen"):
            ustate["pullback_seen"] = True
            ustate["pullback_time"] = ts
            ustate["pullback_dir"] = setup_dir
            side_label = "Bullish" if setup_dir == TREND_BULLISH else "Bearish"
            if logger:
                logger.info(
                    f"User {user_name} pullback spotted on M1 ({side_label} {anchor_name}) | "
                    f"gap={gap:.2f} < buffer={pb_buffer:.2f}"
                )
        else:
            ustate["pullback_time"] = ts

    return setup_dir


def _check_directional_edge(
    direction: str,
    er60: float | None = None,
    plus_di: float | None = None,
    minus_di: float | None = None,
) -> tuple[bool, str]:
    """Validate ER60 non-chop and DI dominance, safe when called before _lazy_init()."""
    fn = has_directional_edge
    if fn is None:
        from indicators.trend_strength import has_directional_edge as fn
    return fn(direction, er60=er60, plus_di=plus_di, minus_di=minus_di, min_er=MIN_EFFICIENCY_RATIO, min_di_diff=MIN_DI_DIFF)


def _compute_peak_lock_arm_threshold(
    safe_atr: float,
    volume: float,
    point_val: float,
    daily_profit_target: float | None = None,
) -> float:
    """Arm Peak Profit Lock at 1.50x ATR, capped at 80% of daily target on non-splittable min-lots."""
    atr_thresh = safe_atr * PEAK_LOCK_ARM_ATR * volume * point_val
    if volume < 0.02 and daily_profit_target is not None and float(daily_profit_target) > 0:
        return min(atr_thresh, float(daily_profit_target) * 0.80)
    return atr_thresh


def _compute_peak_lock_keep_ratio(
    peak_profit: float,
    safe_atr: float,
    volume: float,
    point_val: float,
    daily_profit_target: float | None = None,
) -> float:
    """Keep 75% below target, 80% from 1.0x-1.4x target (runner room past ₹500), 88% on ₹700+/2.8x ATR windfalls."""
    windfall_thresh = safe_atr * PEAK_LOCK_WINDFALL_ATR * volume * point_val
    has_min_lot_target = (
        volume < 0.02
        and daily_profit_target is not None
        and float(daily_profit_target) > 0
    )
    if peak_profit >= windfall_thresh or (has_min_lot_target and peak_profit >= float(daily_profit_target) * 1.40):
        return PEAK_LOCK_WINDFALL_KEEP
    if has_min_lot_target and peak_profit >= float(daily_profit_target):
        return PEAK_LOCK_TARGET_KEEP
    return PEAK_LOCK_KEEP_RATIO


def _passes_entry_action_filters(
    direction: str,
    price: float,
    ema: float,
    atr: float,
    candle_open: float,
    prev_close: float,
    rsi_slope_5: float,
    last_loss_price: float = 0.0,
    live_price: float | None = None,
    er60: float | None = None,
    plus_di: float | None = None,
    minus_di: float | None = None,
    last_loss_time: float = 0.0,
    now_ts: float | None = None,
) -> tuple[bool, str]:
    """Validate structural distance, M1 candle confirmation, live tick momentum, and anti-chop."""
    safe_atr = max(float(atr), 0.1)
    gap = abs(price - ema)
    atr_mult = ATR_MULTIPLIER if ATR_MULTIPLIER is not None else 0.20

    if direction == "BUY" and price <= ema:
        return False, "below EMA"
    if direction == "SELL" and price >= ema:
        return False, "above EMA"
    if gap < safe_atr * atr_mult:
        return False, f"consolidation (gap={gap:.2f})"
    if gap > safe_atr * MAX_ENTRY_EMA_ATR:
        return False, f"overextended (gap={gap:.2f} > {safe_atr * MAX_ENTRY_EMA_ATR:.2f})"
    ts = time.time() if now_ts is None else now_ts
    anti_chop_active = last_loss_price > 0 and (last_loss_time <= 0 or (ts - float(last_loss_time)) < ANTI_CHOP_TTL_SECS)
    if anti_chop_active and abs(price - last_loss_price) < (safe_atr * 0.5):
        return False, "anti-chop level"

    candle_move = max(abs(price - candle_open), abs(price - prev_close))
    if candle_move > safe_atr * MAX_SPIKE_CANDLE_ATR:
        return False, f"exhaustion spike candle (move={candle_move:.2f} > {safe_atr * MAX_SPIKE_CANDLE_ATR:.2f})"

    if direction == "BUY":
        if not (price > candle_open and price > prev_close):
            return False, "M1 candle not bullish/breaking higher"
        if live_price is not None and (live_price <= ema or live_price < price - safe_atr * 0.15):
            return False, f"live tick reversing ({live_price:.2f} < {price:.2f})"
        if rsi_slope_5 < -12.0:
            return False, f"RSI momentum crashing ({rsi_slope_5:.1f})"
    else:
        if not (price < candle_open and price < prev_close):
            return False, "M1 candle not bearish/breaking lower"
        if live_price is not None and (live_price >= ema or live_price > price + safe_atr * 0.15):
            return False, f"live tick reversing ({live_price:.2f} > {price:.2f})"
        if rsi_slope_5 > 12.0:
            return False, f"RSI momentum surging ({rsi_slope_5:+.1f})"

    edge_ok, edge_reason = _check_directional_edge(direction, er60=er60, plus_di=plus_di, minus_di=minus_di)
    if not edge_ok:
        return False, edge_reason

    return True, "ok"


def _compute_cooldown_remaining(ustate: dict, now_ts: float | None = None) -> int:
    """Return ceil remaining cooldown seconds (>= 1 while active, 0 once expired)."""
    ltt = ustate.get("last_trade_time")
    if not ltt:
        return 0
    ts = time.time() if now_ts is None else now_ts
    req_cd = float(ustate.get("custom_cooldown", COOLDOWN_SECONDS or 30) or 0)
    rem = req_cd - (ts - float(ltt))
    return int(math.ceil(rem)) if rem > 0 else 0


def _resolve_live_engine_state(
    ustate: dict,
    limit_reached: bool = False,
    is_loss_locked: bool = False,
    is_profit_locked: bool = False,
    cd_left: int = 0,
) -> str:
    """Synchronize ustate['state'] and return the live state string, clearing expired COOLDOWN immediately."""
    if ustate.get("ticket") is not None:
        ustate["state"] = STATE_IN_TRADE
    elif limit_reached:
        ustate["state"] = STATE_LIMIT_REACHED
    elif is_loss_locked:
        ustate["state"] = STATE_DAILY_LOCKED
    elif is_profit_locked:
        ustate["state"] = STATE_PROFIT_LOCKED
    elif cd_left > 0:
        ustate["state"] = STATE_COOLDOWN
    elif ustate.get("state") in (
        STATE_LIMIT_REACHED,
        STATE_DAILY_LOCKED,
        STATE_PROFIT_LOCKED,
        STATE_COOLDOWN,
    ):
        ustate["state"] = STATE_WAITING
    return ustate.get("state", STATE_WAITING)


def can_trade_again(user_id: int = 1) -> bool:
    ustate = _get_user_state(user_id)
    ltt = ustate.get("last_trade_time")
    if ltt is None:
        return True
    req_cd = ustate.get("custom_cooldown", COOLDOWN_SECONDS or 30)
    return (time.time() - ltt) >= req_cd


def get_positions():
    if config.PAPER_TRADING:
        return _paper.get_positions() or []
    return mt5.positions_get(symbol=SYMBOL) or []


def calculate_ema(values: list[float], period: int) -> float:
    k   = 2 / (period + 1)
    ema = values[0]
    for v in values[1:]:
        ema = v * k + ema * (1 - k)
    return ema


def _get_session() -> str:
    hour = datetime.now(timezone.utc).hour
    if 7 <= hour < 16:   return "LONDON"
    if 12 <= hour < 21:  return "NY"
    return "ASIAN"


def _get_point_value_per_lot(symbol: str, ref_price: float | None = None) -> float:
    """Return account-currency P&L for a 1.00 price-point move on 1.0 lot (e.g. ~10268 INR vs 100 USD)."""
    from utils.mt5_ledger import get_point_value_per_lot

    return get_point_value_per_lot(
        symbol,
        ref_price=ref_price,
        mt5_mod=mt5,
        is_paper=bool(getattr(config, "PAPER_TRADING", True)),
    )


def _cap_lot_for_margin(order_type: int, symbol: str, lot: float, price: float) -> float:
    """Ensure requested lot fits safely inside free margin; returns 0.0 if even 0.01 lot exceeds safe free margin."""
    if getattr(config, "PAPER_TRADING", True):
        return lot
    calc_margin = getattr(mt5, "order_calc_margin", None)
    acc_fn = getattr(mt5, "account_info", None)
    if calc_margin is None or acc_fn is None or price <= 0:
        return lot
    try:
        acc = acc_fn()
        free_margin = float(getattr(acc, "margin_free", 0.0)) if acc else 0.0
        unit_margin = calc_margin(order_type, symbol, 1.0, price)
        if free_margin <= 0 or unit_margin is None or float(unit_margin) <= 0:
            return lot
        margin_per_001 = float(unit_margin) * 0.01
        if margin_per_001 > free_margin * 0.90:
            return 0.0
        max_safe_lot = math.floor(((free_margin * 0.65) / float(unit_margin)) * 100.0) / 100.0
        return max(0.01, min(lot, max_safe_lot))
    except Exception:
        return lot


def _get_mt5_closed_deal_info(ticket: int | None, fallback_pnl: float, fallback_price: float) -> tuple[float, float, str]:
    """Fetch exact realized profit, exit price, and reason from MT5 history for a closed position."""
    deals_fn = getattr(mt5, "history_deals_get", None)
    if ticket is not None and deals_fn is not None:
        try:
            deals = deals_fn(position=ticket)
            if deals:
                closing = [d for d in deals if getattr(d, "entry", None) == getattr(mt5, "DEAL_ENTRY_OUT", 1)]
                if closing:
                    total_pnl = sum(float(getattr(d, "profit", 0.0)) + float(getattr(d, "swap", 0.0)) + float(getattr(d, "commission", 0.0)) for d in closing)
                    last_deal = closing[-1]
                    exit_px = float(getattr(last_deal, "price", fallback_price) or fallback_price)
                    reason_code = getattr(last_deal, "reason", None)
                    if reason_code == getattr(mt5, "DEAL_REASON_SL", 4):
                        reason = "SL hit"
                    elif reason_code == getattr(mt5, "DEAL_REASON_TP", 5):
                        reason = "TP hit"
                    else:
                        reason = "SL/TP"
                    return round(total_pnl, 2), exit_px, reason
        except Exception:
            pass
    return float(fallback_pnl), float(fallback_price), "SL/TP"


def _get_effective_stats(user_id: int) -> dict:
    """Return live MT5 deal-derived stats when PAPER_TRADING=False, else SQLite stats."""
    if config and not getattr(config, "PAPER_TRADING", True) and getattr(mt5, "history_deals_get", None):
        from utils.mt5_ledger import fetch_mt5_closed_trades, compute_stats_from_trades
        return compute_stats_from_trades(fetch_mt5_closed_trades(mt5_mod=mt5))
    return load_stats(user_id=user_id)


def calculate_lot(
    atr: float,
    score: int,
    user_id: int = 1,
    risk_multiplier: float = 1.0,
    conviction: float = 1.0,
    rf_prob: float = 0.50,
) -> float:
    account = mt5.account_info()
    if account is None:
        return 0.01
    balance     = account.balance
    risk_amount = balance * (RISK_PERCENT / 100) * risk_multiplier
    sl_distance = _compute_sl_distance(atr)
    point_val   = _get_point_value_per_lot(SYMBOL)
    base_lot    = risk_amount / (sl_distance * point_val)
    multiplier  = 1.10 if score >= 90 else 1.00 if score >= 75 else 0.75

    # Institutional Kelly Criterion & RF Meta-Filter Edge Scaling:
    # Cap total combined risk scaling <= 1.15x so high-score heuristics never blow up single-trade SL loss.
    if rf_prob >= 0.65:
        rf_sizing_mult = 1.15  # High conviction edge setup
    elif rf_prob >= 0.55:
        rf_sizing_mult = 1.00  # Solid conviction edge
    elif rf_prob >= 0.48:
        rf_sizing_mult = 0.85  # Moderate edge
    else:
        rf_sizing_mult = 0.65  # Borderline setup -> trim lot size to avoid scratch drag

    conviction_mult = max(0.6, min(float(conviction), 1.25))
    multiplier = min(multiplier * conviction_mult * rf_sizing_mult, 1.15)

    stats = _get_effective_stats(user_id)
    if stats["loss_streak"] >= 3:   multiplier *= 0.60
    elif stats["loss_streak"] == 2: multiplier *= 0.80
    return round(max(base_lot * multiplier, 0.01), 2)


def send_order(
    user_id: int,
    risk_multiplier: float,
    order_type: int,
    atr: float,
    score: int,
    magic: int = 123456,
    conviction: float = 1.0,
    rf_prob: float = 0.50,
) -> bool:
    ustate = _get_user_state(user_id)

    tick = mt5.symbol_info_tick(SYMBOL)
    if tick is None:
        logger.warning(f"send_order for user {user_id}: no tick data")
        return False

    sl_dist = _compute_sl_distance(atr)
    price = tick.ask if order_type == mt5.ORDER_TYPE_BUY else tick.bid
    lot   = calculate_lot(
        atr, score, user_id=user_id, risk_multiplier=risk_multiplier, conviction=conviction, rf_prob=rf_prob
    )
    lot = _cap_lot_for_margin(order_type, SYMBOL, lot, price)
    if lot <= 0:
        logger.warning(f"send_order aborted for user {user_id}: insufficient free margin for minimum 0.01 lot")
        return False
    sl_dist = _cap_sl_for_risk_budget(sl_dist, lot, SYMBOL, ref_price=price)
    sl    = price - sl_dist if order_type == mt5.ORDER_TYPE_BUY else price + sl_dist
    tp    = price + atr * TP_ATR_MULT if order_type == mt5.ORDER_TYPE_BUY else price - atr * TP_ATR_MULT
    side  = "BUY" if order_type == mt5.ORDER_TYPE_BUY else "SELL"

    ustate["entry_price"]     = price
    ustate["sl"]              = round(sl, 2)
    ustate["tp"]              = round(tp, 2)
    ustate["lot"]             = lot
    ustate["score"]           = score
    ustate["entry_time"]      = datetime.now().isoformat()
    ustate["peak_profit"]     = 0.0
    ustate["breakeven_done"]  = False
    ustate["partial_tp_done"] = False

    user_name = f"User {user_id}"
    try:
        with _raw_conn() as conn:
            row = conn.execute("SELECT display_name FROM users WHERE id = ?", (user_id,)).fetchone()
            if row:
                user_name = row["display_name"]
    except Exception:
        pass

    if config.PAPER_TRADING:
        ok = _paper.open_position(
            order_type, price, round(sl, 2), lot, score, SYMBOL,
            magic=magic, tp=round(tp, 2), user_id=user_id, comment=f"NUR SaaS {user_id}"
        )
        if ok:
            logger.info(f"📝 [PAPER] User {user_name} | {side} | {price:.2f} | SL={sl:.2f} | TP={tp:.2f} | lot={lot} | score={score} | magic={magic}")
            paper_positions = _paper.get_positions()
            if paper_positions:
                ustate["ticket"] = paper_positions[-1].ticket
            if shared_state.send_message:
                shared_state.send_message(f"👤 {user_name} | 📝 [PAPER] {side}\nPrice:{price:.2f} SL:{sl:.2f} TP:{tp:.2f} Lot:{lot}")
        return ok

    request = {
        "action": mt5.TRADE_ACTION_DEAL, "symbol": SYMBOL,
        "volume": lot, "type": order_type, "price": price,
        "sl": round(sl, 2), "tp": round(tp, 2), "deviation": DEVIATION,
        "comment": f"NUR SaaS {user_id}", "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": mt5.ORDER_FILLING_IOC,
        "magic": magic,
    }
    result = mt5.order_send(request)
    if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
        logger.error(
            f"Order FAILED for user {user_id} retcode={getattr(result, 'retcode', None)} "
            f"comment={getattr(result, 'comment', mt5.last_error())}"
        )
        return False

    ustate["ticket"] = result.order
    trade_log.info(f"User {user_id} ({user_name}) | OPEN {side} price={price:.2f} sl={sl:.2f} lot={lot} score={score}")
    logger.info(f"📤 User {user_name} | {side} | {price:.2f} | SL={sl:.2f} | lot={lot} | score={score}")
    if shared_state.send_message:
        shared_state.send_message(f"👤 {user_name} | 📤 {side}\nPrice:{price:.2f} SL:{sl:.2f} Lot:{lot}")
    return True


def modify_sl(position, new_sl: float) -> None:
    if config.PAPER_TRADING:
        _paper.modify_sl(position.ticket, new_sl); return
    mt5.order_send({"action": mt5.TRADE_ACTION_SLTP,
                    "position": position.ticket, "sl": round(new_sl, 2)})


def trail_stop_loss(position, atr: float, entry_price: float = 0.0) -> None:
    """
    Dynamic tiered trailing stop loss (only engages once gain >= BREAKEVEN_ATR_MULT * ATR,
    preserving full initial SL breathing room while a trade is developing):
      - Base profit (>= 1.20x ATR gain): 1.2x ATR trail (clamped at BE cushion)
      - Solid (>= 2.0x ATR gain): 0.75x ATR trail
      - Huge run (>= 3.5x ATR gain): 0.45x ATR trail to lock large profits
    """
    tick = mt5.symbol_info_tick(SYMBOL)
    if tick is None:
        return
    safe_atr = max(float(atr), 0.1)
    ref_entry = entry_price if entry_price > 0 else getattr(position, "price_open", 0.0)
    arm_dist = safe_atr * BREAKEVEN_ATR_MULT
    base_mult = TRAIL_ATR_MULT if TRAIL_ATR_MULT is not None else 1.2

    if position.type == mt5.ORDER_TYPE_BUY:
        gain = (tick.bid - ref_entry) if ref_entry > 0 else 0.0
        # Preserve full initial SL until trade is genuinely in profit >= BREAKEVEN_ATR_MULT x ATR
        if position.sl > 0 and ref_entry > 0 and gain < arm_dist:
            return
        trail_mult = 0.35 if gain >= safe_atr * 2.8 else (0.55 if gain >= safe_atr * 1.8 else 0.85)
        new_sl = tick.bid - safe_atr * trail_mult
        if ref_entry > 0 and position.sl > 0:
            new_sl = max(new_sl, _compute_breakeven_sl(position.type, ref_entry, safe_atr, tick.bid))
        if position.sl == 0 or new_sl > position.sl:
            modify_sl(position, new_sl)
    elif position.type == mt5.ORDER_TYPE_SELL:
        gain = (ref_entry - tick.ask) if ref_entry > 0 else 0.0
        # Preserve full initial SL until trade is genuinely in profit >= BREAKEVEN_ATR_MULT x ATR
        if position.sl > 0 and ref_entry > 0 and gain < arm_dist:
            return
        trail_mult = 0.35 if gain >= safe_atr * 2.8 else (0.55 if gain >= safe_atr * 1.8 else 0.85)
        new_sl = tick.ask + safe_atr * trail_mult
        if ref_entry > 0 and position.sl > 0:
            new_sl = min(new_sl, _compute_breakeven_sl(position.type, ref_entry, safe_atr, tick.ask))
        if position.sl == 0 or new_sl < position.sl:
            modify_sl(position, new_sl)


def close_single_position(position, price: float, reason: str, user_id: int) -> bool:
    """Immediately closes a single open position (Paper or MT5) and logs the booked PnL."""
    ustate = _get_user_state(user_id)
    closed_ok = False
    realized_pnl = float(getattr(position, "profit", 0.0))

    if config.PAPER_TRADING and _paper:
        closed_pos = _paper.close_position(position.ticket, price, reason)
        if closed_pos:
            realized_pnl = closed_pos.profit
            closed_ok = True
    else:
        if close_position_mt5(position):
            closed_ok = True

    if closed_ok:
        _handle_trade_closed(realized_pnl, price, reason, user_id=user_id)
        ustate["state"] = STATE_COOLDOWN
        ustate["ticket"] = None
        ustate["peak_profit"] = 0.0
    return closed_ok


def _handle_trade_closed(
    pnl: float,
    exit_price: float,
    reason: str = "SL/TP",
    user_id: int = 1,
    is_partial: bool = False,
    partial_lot: float = 0.0,
) -> None:
    ustate = _get_user_state(user_id)
    update_stats(pnl, user_id=user_id)
    log_lot = partial_lot if is_partial and partial_lot > 0 else ustate["lot"]
    log_trade(
        direction    = "BUY" if ustate["trend"] == TREND_BULLISH else "SELL",
        entry_price  = ustate["entry_price"],
        exit_price   = exit_price,
        sl           = ustate["sl"],
        lot          = log_lot,
        score        = ustate["score"],
        pnl          = pnl,
        exit_reason  = reason,
        entry_time   = ustate["entry_time"] or "",
        exit_time    = datetime.now().isoformat(),
        is_paper     = config.PAPER_TRADING,
        session      = _get_session(),
        user_id      = user_id,
    )
    stats = _get_effective_stats(user_id)
    user_name = f"User {user_id}"
    try:
        with _raw_conn() as conn:
            row = conn.execute("SELECT display_name FROM users WHERE id = ?", (user_id,)).fetchone()
            if row:
                user_name = row["display_name"]
    except Exception:
        pass

    action_label = "PARTIAL TP" if is_partial else "Closed"
    logger.info(f"User {user_name} {action_label} PnL={pnl:+.2f} Today={stats['today_pnl']:.2f} W/L={stats['wins']}/{stats['losses']}")
    trade_log.info(f"User {user_id} ({user_name}) | {action_label} pnl={pnl:+.2f} exit={exit_price:.2f} [{reason}] regime={_current_regime}")
    if shared_state.send_message:
        emoji = "🎯" if is_partial else ("✅" if pnl > 0 else "❌")
        tag = "🎯 PARTIAL TP 50%" if is_partial else f"{emoji} Closed"
        shared_state.send_message(
            f"👤 {user_name} | {tag} PnL:{pnl:+.2f}\nToday:{stats['today_pnl']:.2f} "
            f"W{stats['win_streak']}/L{stats['loss_streak']}"
        )
    if is_partial:
        # Deduct closed lot from active tracked lot
        ustate["lot"] = round(max(ustate["lot"] - log_lot, 0.01), 2)
    else:
        ustate["last_known_profit"] = 0.0
        ustate["last_trade_time"]   = time.time()
        ustate["last_trade_pnl"]    = pnl
        if pnl < 0:
            # Smart Post-Loss Cooldown: 180s (3 minutes) to avoid chop whipsaws
            ustate["custom_cooldown"] = 180
            ustate["last_loss_price"] = ustate.get("entry_price", exit_price)
            ustate["last_loss_time"] = ustate["last_trade_time"]
            logger.info(f"User {user_name} trade closed with LOSS ({pnl:.2f}) → Extended 3-min cooldown active to prevent chop whipsaw.")
        else:
            # Win trade: standard 30s cooldown
            ustate["custom_cooldown"] = COOLDOWN_SECONDS or 30
            ustate["last_loss_price"] = 0.0
            ustate["last_loss_time"] = 0.0


def load_pending_commands(user_id: int) -> list[dict]:
    from database.db import _raw_conn
    conn = _raw_conn()
    try:
        rows = conn.execute("""
            SELECT id, command, direction, reason 
            FROM manual_commands 
            WHERE tenant_id = ? AND status = 'PENDING'
            ORDER BY created_at ASC
        """, (str(user_id),)).fetchall()
        return [dict(r) for r in rows]
    except Exception as exc:
        logger.error(f"Error loading manual commands for user {user_id}: {exc}")
        return []
    finally:
        conn.close()


def update_command_status(cmd_id: int, status: str) -> None:
    from database.db import get_connection
    try:
        with get_connection() as conn:
            conn.execute("""
                UPDATE manual_commands 
                SET status = ?, executed_at = ? 
                WHERE id = ?
            """, (status, datetime.utcnow().isoformat(), cmd_id))
    except Exception as exc:
        logger.error(f"Error updating command status for command {cmd_id}: {exc}")


def close_position_mt5(position) -> bool:
    tick = mt5.symbol_info_tick(position.symbol)
    if tick is None:
        return False
    order_type = mt5.ORDER_TYPE_SELL if position.type == mt5.ORDER_TYPE_BUY else mt5.ORDER_TYPE_BUY
    price = tick.bid if position.type == mt5.ORDER_TYPE_BUY else tick.ask
    
    request = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": position.symbol,
        "volume": position.volume,
        "type": order_type,
        "position": position.ticket,
        "price": price,
        "deviation": DEVIATION,
        "comment": "NUR Close Override",
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": mt5.ORDER_FILLING_IOC,
    }
    result = mt5.order_send(request)
    return result.retcode == mt5.TRADE_RETCODE_DONE


def close_all_positions(user_id: int) -> int:
    closed_count = 0
    ustate = _get_user_state(user_id)
    
    if config.PAPER_TRADING and _paper:
        tick = mt5.symbol_info_tick(SYMBOL)
        price = tick.bid if tick else 2000.0
        user_ticket = ustate.get("ticket")
        if user_ticket is not None:
            pos = _paper.close_position(user_ticket, price, "CLOSE_ALL manual override")
            if pos:
                _handle_trade_closed(pos.profit, price, "Manual override close", user_id=user_id)
                closed_count += 1
        
        for pos in list(_paper.get_positions()):
            if getattr(pos, "magic", 0) == 999999:
                _paper.close_position(pos.ticket, price, "CLOSE_ALL manual override")
                closed_count += 1
    else:
        positions = mt5.positions_get(symbol=SYMBOL)
        if positions:
            for pos in positions:
                comment = getattr(pos, "comment", "")
                belongs = False
                if f"NUR SaaS {user_id}" in comment or comment == f"NUR SaaS {user_id}":
                    belongs = True
                elif user_id == 1 and not comment:
                    belongs = True
                
                if belongs:
                    if close_position_mt5(pos):
                        closed_count += 1
                        if ustate.get("ticket") == pos.ticket:
                            tick = mt5.symbol_info_tick(SYMBOL)
                            price = tick.bid if tick else pos.price_current
                            _handle_trade_closed(pos.profit, price, "Manual override close", user_id=user_id)
    
    ustate["state"] = STATE_COOLDOWN
    ustate["ticket"] = None
    return closed_count


def _attach_position_to_user(ustate: dict, user_id: int, pos) -> None:
    """Populate user state from an open MT5 or Paper position (after restart or manual entry)."""
    ustate["state"] = STATE_IN_TRADE
    ustate["ticket"] = pos.ticket
    ustate["trend"] = TREND_BULLISH if pos.type == mt5.ORDER_TYPE_BUY else TREND_BEARISH
    ustate["entry_price"] = float(getattr(pos, "price_open", 0.0))
    ustate["sl"] = float(getattr(pos, "sl", 0.0))
    ustate["tp"] = float(getattr(pos, "tp", 0.0))
    ustate["lot"] = float(getattr(pos, "volume", 0.0))
    ustate["score"] = getattr(pos, "score", ustate.get("score", 75))
    ustate["entry_time"] = getattr(pos, "entry_time", datetime.now().isoformat())
    ustate["last_known_profit"] = float(getattr(pos, "profit", 0.0))
    ustate["peak_profit"] = max(
        float(getattr(pos, "peak_profit", 0.0)),
        float(getattr(pos, "profit", 0.0)),
    )
    sl_at_be = (
        (pos.type == mt5.ORDER_TYPE_BUY and ustate["sl"] >= ustate["entry_price"] > 0)
        or (pos.type == mt5.ORDER_TYPE_SELL and 0 < ustate["sl"] <= ustate["entry_price"])
    )
    ustate["breakeven_done"] = bool(getattr(pos, "breakeven_done", False) or sl_at_be)
    ustate["partial_tp_done"] = bool(getattr(pos, "partial_tp_done", False))


def sync_all_open_positions(active_users: list[dict]) -> None:
    """
    Reconciles active MT5/Paper positions (BOTH bot magic=123456 and manual magic=999999)
    with in-memory user states so trades restored from disk or restart are NEVER orphaned.
    """
    positions = get_positions()
    if not positions:
        return

    open_by_ticket = {pos.ticket: pos for pos in positions}
    claimed_tickets = set()

    # Pass 1: Keep already-tracked valid tickets
    for user in active_users:
        uid = user["user_id"]
        ustate = _get_user_state(uid)
        t = ustate.get("ticket")
        if t is not None and t in open_by_ticket:
            claimed_tickets.add(t)

    # Pass 2: Match untracked positions by explicit user_id or comment tag
    for pos in positions:
        if pos.ticket in claimed_tickets:
            continue
        pos_uid = getattr(pos, "user_id", 0) or 0
        comment = getattr(pos, "comment", "") or ""
        for user in active_users:
            uid = user["user_id"]
            ustate = _get_user_state(uid)
            if ustate.get("ticket") is not None and ustate.get("ticket") in open_by_ticket:
                continue
            belongs = (pos_uid == uid) or (f"NUR SaaS {uid}" in comment)
            if belongs:
                _attach_position_to_user(ustate, uid, pos)
                claimed_tickets.add(pos.ticket)
                magic = getattr(pos, "magic", 0)
                logger.info(
                    f"🔄 Recovered active {'manual' if magic == 999999 else 'bot'} position "
                    f"ticket={pos.ticket} for user {uid} (entry={pos.price_open:.2f}, pnl={getattr(pos, 'profit', 0.0):+.2f})"
                )
                break

    # Pass 3: Legacy fallback for paper/MT5 positions saved without user_id/comment
    for pos in positions:
        if pos.ticket in claimed_tickets:
            continue
        pos_uid = getattr(pos, "user_id", 0) or 0
        comment = getattr(pos, "comment", "") or ""
        if pos_uid != 0 or comment:
            continue
        for user in active_users:
            uid = user["user_id"]
            ustate = _get_user_state(uid)
            if ustate.get("ticket") is not None and ustate.get("ticket") in open_by_ticket:
                continue
            _attach_position_to_user(ustate, uid, pos)
            if config.PAPER_TRADING:
                pos.user_id = uid
                pos.comment = f"NUR SaaS {uid}"
            claimed_tickets.add(pos.ticket)
            logger.info(
                f"🔄 Assigned legacy open position ticket={pos.ticket} to user {uid} "
                f"(entry={pos.price_open:.2f}, pnl={getattr(pos, 'profit', 0.0):+.2f})"
            )
            break


def sync_agent_with_manual_trades(user_id: int) -> None:
    """Backward-compatible single-user wrapper around sync_all_open_positions."""
    sync_all_open_positions([{"user_id": user_id}])


def _manage_open_position(user: dict, ustate: dict, user_position, price: float, atr: float, rsi: float) -> None:
    """
    Actively manages an open trade:
      1. Tracks peak floating profit
      2. Peak Profit Drawback Guard & RSI Extreme Profit Lock (books big profits before full reversal)
      3. Scale-Out 50% Partial TP @ 1.0x ATR (+ moves SL to Breakeven)
      4. Breakeven SL @ 0.5x ATR
      5. Dynamic Tiered Trailing Stop Loss (1.2x -> 0.75x -> 0.45x ATR)
    """
    user_id = user["user_id"]
    ustate["last_known_profit"] = float(user_position.profit)
    ustate["peak_profit"] = max(float(ustate.get("peak_profit", 0.0)), float(user_position.profit))
    if config.PAPER_TRADING:
        user_position.peak_profit = ustate["peak_profit"]

    safe_atr = max(float(atr), 0.5)
    entry_price = ustate.get("entry_price") or getattr(user_position, "price_open", price)
    point_val = _get_point_value_per_lot(SYMBOL, ref_price=price)

    # ── 1. Peak Profit Lock & RSI Extreme Reversal Profit-Take ──
    daily_tgt = DAILY_PROFIT_TARGET if DAILY_PROFIT_TARGET is not None else getattr(config, "DAILY_PROFIT_TARGET", None)
    peak_arm_threshold = _compute_peak_lock_arm_threshold(
        safe_atr, user_position.volume, point_val, daily_profit_target=daily_tgt
    )
    if ustate["peak_profit"] >= peak_arm_threshold and user_position.profit > 0:
        keep_ratio = _compute_peak_lock_keep_ratio(
            ustate["peak_profit"], safe_atr, user_position.volume, point_val, daily_profit_target=daily_tgt
        )
        if user_position.profit <= ustate["peak_profit"] * keep_ratio:
            logger.info(
                f"💎 User {user['name']} Peak Profit Lock ({int(keep_ratio * 100)}%) triggered @ {price:.2f} | "
                f"Booking +{user_position.profit:.2f} (peak was +{ustate['peak_profit']:.2f})"
            )
            close_single_position(user_position, price, "Peak Profit Lock", user_id)
            return

        is_buy = user_position.type == mt5.ORDER_TYPE_BUY
        if ((is_buy and rsi >= 80.0) or (not is_buy and rsi <= 20.0)) and user_position.profit <= ustate["peak_profit"] * 0.85:
            logger.info(
                f"🎯 User {user['name']} RSI Extreme Profit Lock (RSI={rsi:.1f}) @ {price:.2f} | "
                f"Booking +{user_position.profit:.2f}"
            )
            close_single_position(user_position, price, "RSI Extreme Profit Lock", user_id)
            return

    # ── 2. Scale-Out Partial TP: Bank 50% Profit @ 1.0x ATR (only when volume can be split >= 0.01 + 0.01) ──
    if not ustate.get("partial_tp_done", False):
        scale_out_threshold = safe_atr * SCALE_OUT_ATR_MULT * user_position.volume * point_val
        if user_position.profit >= scale_out_threshold:
            half_lot = math.floor((user_position.volume / 2.0) * 100.0 + 1e-9) / 100.0
            rem_lot = round(user_position.volume - half_lot, 2)
            if half_lot >= 0.01 and rem_lot >= 0.01:
                partial_pnl = 0.0
                partial_ok = False
                if config.PAPER_TRADING:
                    res = _paper.partial_close_position(user_position.ticket, half_lot, price, "Partial TP 50% [paper]")
                    if res:
                        partial_pnl = res[0]
                        partial_ok = True
                else:
                    close_type = mt5.ORDER_TYPE_SELL if user_position.type == mt5.ORDER_TYPE_BUY else mt5.ORDER_TYPE_BUY
                    close_tick = mt5.symbol_info_tick(SYMBOL)
                    close_px = (close_tick.bid if user_position.type == mt5.ORDER_TYPE_BUY else close_tick.ask) if close_tick else price
                    req = {
                        "action": mt5.TRADE_ACTION_DEAL,
                        "position": user_position.ticket,
                        "symbol": SYMBOL,
                        "volume": half_lot,
                        "type": close_type,
                        "price": close_px,
                        "deviation": DEVIATION,
                        "magic": getattr(user_position, "magic", 123456),
                        "comment": f"NUR Partial TP {user_id}",
                        "type_time": mt5.ORDER_TIME_GTC,
                        "type_filling": mt5.ORDER_FILLING_IOC,
                    }
                    res_mt5 = mt5.order_send(req)
                    if res_mt5 and res_mt5.retcode == mt5.TRADE_RETCODE_DONE:
                        partial_ok = True
                        price = close_px
                        partial_pnl = (close_px - entry_price) * half_lot * point_val if user_position.type == mt5.ORDER_TYPE_BUY else (entry_price - close_px) * half_lot * point_val

                if partial_ok:
                    _handle_trade_closed(partial_pnl, price, "Partial TP 50%", user_id=user_id, is_partial=True, partial_lot=half_lot)
                    ustate["partial_tp_done"] = True
                    be_sl = _compute_breakeven_sl(user_position.type, entry_price, safe_atr, price)
                    modify_sl(user_position, be_sl)
                    ustate["breakeven_done"] = True
                    # Scale peak_profit down to remaining open volume so Peak Profit Lock
                    # compares remaining lots fairly instead of against pre-scale-out peak
                    rem_ratio = rem_lot / max(rem_lot + half_lot, 0.01)
                    ustate["peak_profit"] = round(max(0.0, float(ustate.get("peak_profit", 0.0)) * rem_ratio), 2)
                    if config.PAPER_TRADING:
                        user_position.partial_tp_done = True
                        user_position.breakeven_done = True
                        user_position.peak_profit = ustate["peak_profit"]
                        _paper._save_state()
                    logger.info(
                        f"User {user['name']} 🎯 Scale-Out 50% ({half_lot} lots) booked @ {price:.2f} | "
                        f"Banked profit=+{partial_pnl:.2f} | Remaining {rem_lot:.2f} lots locked at Breakeven {be_sl:.2f}"
                    )

    # ── 3. Breakeven Stop Loss: move SL past entry with cushion once gain > BREAKEVEN_ATR_MULT × ATR ──
    if not ustate.get("breakeven_done", False):
        breakeven_threshold = safe_atr * BREAKEVEN_ATR_MULT * user_position.volume * point_val
        if user_position.profit >= breakeven_threshold:
            be_sl = _compute_breakeven_sl(user_position.type, entry_price, safe_atr, price)
            should_move = (
                (user_position.type == mt5.ORDER_TYPE_BUY and (user_position.sl == 0 or user_position.sl < be_sl))
                or (user_position.type == mt5.ORDER_TYPE_SELL and (user_position.sl == 0 or user_position.sl > be_sl))
            )
            if should_move:
                modify_sl(user_position, be_sl)
                ustate["breakeven_done"] = True
                if config.PAPER_TRADING:
                    user_position.breakeven_done = True
                    _paper._save_state()
                logger.info(f"User {user['name']} ✅ Breakeven SL locked at {be_sl:.2f} (entry={entry_price:.2f}, profit={user_position.profit:.2f})")

    # ── 4. Dynamic Tiered Trailing Stop Loss ──
    trail_stop_loss(user_position, safe_atr, entry_price=entry_price)


def _realtime_manage_positions(active_users: list[dict], live_price: float) -> None:
    """
    Runs intra-candle (~every 1s) whenever there are open positions so live profit peaks,
    partial TPs, breakevens, trailing SLs, and paper SL/TP hits execute in real time
    instead of waiting up to 60 seconds for an M1 candle close.
    """
    global _last_rt_manage_ts
    now_ts = time.time()
    if (now_ts - _last_rt_manage_ts) < 1.0:
        return
    _last_rt_manage_ts = now_ts

    atr = float(globals().get("_current_atr", 2.0) or 2.0)
    rsi = float(globals().get("_last_rsi", 50.0) or 50.0)

    closed_paper = []
    if config.PAPER_TRADING and _paper:
        closed_paper = _paper.update(live_price)

    positions = get_positions()
    pos_by_ticket = {p.ticket: p for p in positions}

    for user in active_users:
        uid = user["user_id"]
        ustate = _get_user_state(uid)
        user_ticket = ustate.get("ticket")
        if user_ticket is None:
            continue

        if config.PAPER_TRADING and closed_paper:
            closed_pos = next((cp for cp in closed_paper if cp.ticket == user_ticket), None)
            if closed_pos:
                reason = getattr(closed_pos, "close_reason", "SL hit [paper]")
                _handle_trade_closed(closed_pos.profit, live_price, reason, user_id=uid)
                ustate["state"] = STATE_COOLDOWN
                ustate["ticket"] = None
                ustate["peak_profit"] = 0.0
                continue

        user_pos = pos_by_ticket.get(user_ticket)
        if not user_pos:
            if not config.PAPER_TRADING:
                pnl_closed, exit_px_closed, reason_closed = _get_mt5_closed_deal_info(
                    user_ticket, ustate["last_known_profit"], live_price
                )
                _handle_trade_closed(pnl_closed, exit_px_closed, reason_closed, user_id=uid)
            ustate["state"] = STATE_COOLDOWN
            ustate["ticket"] = None
            ustate["peak_profit"] = 0.0
            continue

        _manage_open_position(user, ustate, user_pos, live_price, atr, rsi)


def send_telegram_alert(message: str) -> None:
    logger.info(f"Telegram alert: {message}")
    if shared_state.send_message:
        try:
            shared_state.send_message(message)
        except Exception as exc:
            logger.error(f"Failed to send Telegram alert: {exc}")


# ─── Main loop ────────────────────────────────────────────────

def main() -> None:
    # Load all heavy modules NOW (in this background thread, not at app startup)
    _lazy_init()
    
    logger.info("Bot engine thread started — waiting for user authentication...")

    # ── Phase 1: DORMANT — wait until a user authenticates ────
    while not shared_state.shutdown:
        if shared_state.authenticated:
            break
        time.sleep(1)

    if shared_state.shutdown:
        logger.info("Shutdown received before authentication — exiting bot engine")
        return

    # ── Phase 2: CONNECT MT5 — only after authentication ──────
    if not connect_mt5():
        logger.error(f"MT5 init failed after auth: {mt5.last_error()}")
        # Don't crash the thread — just log and stay alive for retry
        while not shared_state.shutdown:
            if not shared_state.authenticated:
                logger.info("User de-authenticated — bot engine returning to dormant")
                break
            time.sleep(5)
            if connect_mt5():
                break
        else:
            return

    mode = "PAPER" if config.PAPER_TRADING else "LIVE"
    logger.info(f"MT5 connected | {mode} mode | symbol={SYMBOL}")

    # ── Phase 3: TRADING LOOP — runs while authenticated ──────
    while not shared_state.shutdown:
        # If user logs out, shut down MT5 and go back to dormant
        if not shared_state.authenticated:
            logger.info("User de-authenticated — shutting down MT5 and going dormant")
            try:
                mt5.shutdown()
            except Exception:
                pass
            # Re-enter dormant wait
            while not shared_state.shutdown:
                if shared_state.authenticated:
                    break
                time.sleep(1)
            if shared_state.shutdown:
                break
            # Re-connect MT5 after re-authentication
            if not connect_mt5():
                logger.error(f"MT5 reconnect failed: {mt5.last_error()}")
                continue
            logger.info("MT5 reconnected after re-authentication")
            continue

        if not ensure_connected():
            try:
                write_status(SYMBOL, "MT5_RECONNECTING", None)
            except Exception:
                pass
            time.sleep(60); continue
        if not shared_state.bot_running:
            time.sleep(1); continue
        try:
            _tick()
        except Exception as exc:
            logger.error(f"Tick error: {exc}", exc_info=True)
            time.sleep(SLEEP_TIME * 5)

    # ── Phase 4: CLEAN SHUTDOWN ───────────────────────────────
    logger.info("Shutdown signal received — cleaning up MT5 connection")
    try:
        mt5.shutdown()
    except Exception:
        pass
    logger.info("Bot shutdown complete")


def _tick() -> None:
    global last_candle_time, _ema_history, _atr_history, _current_regime
    global _current_atr, _current_ema
    tick = None

    # 1. Real-time manual override handling (runs on every tick, i.e., every 200ms)
    active_users = []
    try:
        with _raw_conn() as conn:
            # Map display_name and id columns correctly to SaaS mapping keys
            rows = conn.execute("SELECT id AS user_id, display_name AS name, risk_multiplier, mt5_login FROM users WHERE is_active = 1").fetchall()
            active_users = [dict(r) for r in rows]
    except Exception as exc:
        logger.error(f"Failed to query active users: {exc}", exc_info=True)
        # Fallback to active user
        active_users = [{"user_id": 4, "name": "Abusahil", "risk_multiplier": 2.0}]

    command_users = list(active_users)
    if not config.PAPER_TRADING and len(active_users) > 1:
        acc_info = mt5.account_info() if getattr(mt5, "account_info", None) else None
        active_login = getattr(acc_info, "login", None) if acc_info else None
        matched = [u for u in active_users if active_login and u.get("mt5_login") == active_login]
        active_users = matched[:1] if matched else active_users[:1]

    for user in command_users:
        user_id = user["user_id"]
        risk_multiplier = user["risk_multiplier"]
        ustate = _get_user_state(user_id)

        # ── Check for pending manual commands ──────────────────
        pending_commands = load_pending_commands(user_id)
        if pending_commands:
            atr = globals().get("_current_atr", 2.0)
            ema = globals().get("_current_ema", None)
            for cmd in pending_commands:
                cmd_id = cmd["id"]
                command = cmd["command"]
                direction = cmd.get("direction", "")
                reason = cmd.get("reason", "")
                
                try:
                    if command in ("BUY", "SELL"):
                        order_type = mt5.ORDER_TYPE_BUY if command == "BUY" else mt5.ORDER_TYPE_SELL
                        ok = send_order(user_id, risk_multiplier, order_type, atr, score=100, magic=999999)
                        if ok:
                            update_command_status(cmd_id, "EXECUTED")
                            try:
                                tick = mt5.symbol_info_tick(SYMBOL)
                                price = tick.bid if tick else None
                                write_status(SYMBOL, ustate["state"], ema if ema else price, trend=ustate["trend"], last_close=price)
                            except Exception:
                                pass
                            send_telegram_alert(f"👤 {user['name']} | ✋ Manual {command} Executed\nReason: {reason}")
                        else:
                            update_command_status(cmd_id, "FAILED")
                    elif command == "CLOSE_ALL":
                        closed_count = close_all_positions(user_id)
                        update_command_status(cmd_id, "EXECUTED")
                        try:
                            tick = mt5.symbol_info_tick(SYMBOL)
                            price = tick.bid if tick else None
                            write_status(SYMBOL, ustate["state"], ema if ema else price, trend=ustate["trend"])
                        except Exception:
                            pass
                        send_telegram_alert(f"👤 {user['name']} | ✋ Manual CLOSE_ALL Executed\nClosed: {closed_count} positions")
                except Exception as exc:
                    logger.error(f"Failed to execute manual command {command} for user {user_id}: {exc}")
                    update_command_status(cmd_id, "FAILED")

    # ── Reconcile ALL active MT5/Paper positions (bot + manual) after startup/ticks ──
    sync_all_open_positions(active_users)

    # ── Session filter ────────────────────────────────────────
    if not trading_session_open():
        try:
            write_status(SYMBOL, "SESSION_CLOSED", None)
        except Exception:
            pass
        time.sleep(30); return

    # ── News filter (Phase 2) ─────────────────────────────────
    blocked, event_name = is_news_window()
    if blocked and not getattr(config, "BYPASS_NEWS_FILTER", False):
        logger.info(f"📰 News blackout: {event_name} — skipping")
        try:
            tick = mt5.symbol_info_tick(SYMBOL)
            price = tick.bid if tick else None
            ema = globals().get("_current_ema", price)
            write_status(
                SYMBOL,
                f"NEWS_BLACKOUT ({event_name})",
                ema,
                trend="WAITING",
                last_close=price,
                rf_prob=0.50,
                rf_approved=False,
                h4_bias="RANGE",
                h1_trend="WAITING",
                regime="NEWS_BLACKOUT",
            )
        except Exception:
            pass
        time.sleep(15); return

    # ── Spread filter ─────────────────────────────────────────
    if not config.PAPER_TRADING and not spread_ok(SYMBOL):
        try:
            tick = mt5.symbol_info_tick(SYMBOL)
            price = tick.bid if tick else None
            write_status(SYMBOL, "HIGH_SPREAD", None, last_close=price)
        except Exception:
            pass
        time.sleep(5); return

    # Fetch just the last 2 bars of M1 first (very fast) to check if a new candle closed
    m1_latest = mt5.copy_rates_from_pos(SYMBOL, M1_TF, 0, 2)
    if m1_latest is None or len(m1_latest) < 2:
        time.sleep(SLEEP_TIME); return

    last_closed = m1_latest[-2]
    if last_candle_time == last_closed["time"]:
        try:
            tick = mt5.symbol_info_tick(SYMBOL)
            price = tick.bid if tick else None
            has_tracked_trade = any(_get_user_state(u["user_id"]).get("ticket") is not None for u in active_users)
            if price is not None and (has_tracked_trade or get_positions()):
                _realtime_manage_positions(active_users, price)
            primary_uid = active_users[0]["user_id"] if active_users else 4
            u_main = _get_user_state(primary_uid)
            stats_main = _get_effective_stats(primary_uid)
            current_max = getattr(config, "MAX_TRADES_PER_DAY", MAX_TRADES_PER_DAY or 12)
            limit_reached_flag = stats_main["today_trades"] >= current_max
            cd_left = _compute_cooldown_remaining(u_main)
            if config and not getattr(config, "PAPER_TRADING", True) and getattr(mt5, "history_deals_get", None):
                loss_lock_flag = DAILY_LOSS_LIMIT is not None and stats_main["today_pnl"] <= float(DAILY_LOSS_LIMIT)
                profit_lock_flag = DAILY_PROFIT_TARGET is not None and stats_main["today_pnl"] >= float(DAILY_PROFIT_TARGET)
            else:
                loss_lock_flag = (u_main.get("state") == STATE_DAILY_LOCKED)
                profit_lock_flag = (u_main.get("state") == STATE_PROFIT_LOCKED)
            active_state = _resolve_live_engine_state(
                u_main,
                limit_reached=limit_reached_flag,
                is_loss_locked=loss_lock_flag,
                is_profit_locked=profit_lock_flag,
                cd_left=cd_left,
            )

            now_dt = datetime.now()
            midnight = (now_dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            reset_secs = max(0, int((midnight - now_dt).total_seconds()))
            rh = reset_secs // 3600
            rm = (reset_secs % 3600) // 60
            reset_str = f"{rh}h {rm}m (12:00 AM IST)"

            ema = globals().get("_current_ema", price)
            last_rf = globals().get("_last_rf_prob", 0.55)
            regime_label = REGIME_LABELS.get(_current_regime, _current_regime) if REGIME_LABELS else str(_current_regime)
            write_status(
                SYMBOL,
                active_state,
                ema,
                trend=u_main["trend"],
                last_close=price,
                rf_prob=last_rf,
                rf_approved=(last_rf >= 0.42),
                h4_bias=globals().get("_last_h4_bias", "BEARISH"),
                h1_trend=globals().get("_last_h1_trend", "BEARISH"),
                regime=regime_label,
                rsi=round(globals().get("_last_rsi", 50.0), 1),
                today_trades=stats_main["today_trades"],
                max_daily_trades=current_max,
                limit_reached=limit_reached_flag,
                cooldown_left=cd_left,
                reset_seconds_left=reset_secs,
                reset_time_str=reset_str,
            )
        except Exception:
            pass
        time.sleep(SLEEP_TIME); return
    last_candle_time = last_closed["time"]
    tick = mt5.symbol_info_tick(SYMBOL)

    # ── Fetch full M1 + M5 + H1 + H4 data only when a new candle closed ──
    m1_rates = mt5.copy_rates_from_pos(SYMBOL, M1_TF, 0, EMA_PERIOD + ATR_PERIOD + 65)
    m5_rates = mt5.copy_rates_from_pos(SYMBOL, M5_TF, 0, EMA_PERIOD + 3) if M5_TF is not None else None
    h1_rates = mt5.copy_rates_from_pos(SYMBOL, H1_TF, 0, EMA_PERIOD + 3)
    h4_rates = mt5.copy_rates_from_pos(SYMBOL, H4_TF, 0, EMA_PERIOD + 3)

    if (m1_rates is None or len(m1_rates) < EMA_PERIOD + 3 or
            h1_rates is None or len(h1_rates) < EMA_PERIOD + 3):
        time.sleep(SLEEP_TIME); return

    # Use strictly CLOSED candles (exclude live forming bar [-1]) to eliminate bar-open ATR/RSI noise
    m1_closed = m1_rates[:-1]
    closes = [r["close"] for r in m1_closed]
    highs  = [r["high"] for r in m1_closed]
    lows   = [r["low"] for r in m1_closed]
    ema    = calculate_ema(closes[-EMA_PERIOD:], EMA_PERIOD)
    m1_ema_fast = calculate_ema(closes[-min(50, len(closes)):], min(50, len(closes)))
    price  = float(last_closed["close"])

    # Update global variables for manual trades
    globals()["_current_ema"] = ema

    # ATR on closed bars
    atr_vals = [
        max(m1_closed[i]["high"] - m1_closed[i]["low"],
            abs(m1_closed[i]["high"] - m1_closed[i-1]["close"]),
            abs(m1_closed[i]["low"]  - m1_closed[i-1]["close"]))
        for i in range(-ATR_PERIOD, 0)
    ]
    atr = sum(atr_vals) / ATR_PERIOD
    globals()["_current_atr"] = atr

    # ── M5 structure (closed bars only, aligned with RF training z_m5) ──
    m5_ema = None
    m5_trend = None
    if m5_rates is not None and len(m5_rates) >= EMA_PERIOD + 2:
        m5_closed = m5_rates[:-1]
        m5_closes = [r["close"] for r in m5_closed]
        m5_ema = calculate_ema(m5_closes[-EMA_PERIOD:], EMA_PERIOD)
        m5_price = m5_closed[-1]["close"]
        if m5_price > m5_ema:
            m5_trend = TREND_BULLISH
        elif m5_price < m5_ema:
            m5_trend = TREND_BEARISH
        else:
            m5_trend = TREND_NONE

    # ── H1 trend (slow 200h EMA + responsive 50h EMA, closed bars only) ──
    h1_closed = h1_rates[:-1]
    h1_closes = [r["close"] for r in h1_closed]
    h1_ema    = calculate_ema(h1_closes[-EMA_PERIOD:], EMA_PERIOD)
    h1_ema_fast = calculate_ema(h1_closes[-min(50, len(h1_closes)):], min(50, len(h1_closes)))
    h1_price  = h1_closed[-1]["close"]
    if   h1_price > h1_ema: h1_trend = TREND_BULLISH
    elif h1_price < h1_ema: h1_trend = TREND_BEARISH
    else:                   h1_trend = TREND_NONE
    if   h1_price > h1_ema_fast: h1_fast_trend = TREND_BULLISH
    elif h1_price < h1_ema_fast: h1_fast_trend = TREND_BEARISH
    else:                        h1_fast_trend = TREND_NONE

    # ── H4 bias (Phase 2, closed bars only) ───────────────────
    h4_trend = TREND_NONE
    h4_ema   = None
    if h4_rates is not None and len(h4_rates) >= EMA_PERIOD + 2:
        h4_closed = h4_rates[:-1]
        h4_closes = [r["close"] for r in h4_closed]
        h4_ema    = calculate_ema(h4_closes[-EMA_PERIOD:], EMA_PERIOD)
        h4_price  = h4_closed[-1]["close"]
        if   h4_price > h4_ema: h4_trend = TREND_BULLISH
        elif h4_price < h4_ema: h4_trend = TREND_BEARISH

    # ── RSI + MACD + Trend Quality (ER60, ADX/+DI/-DI) on closed bars ──
    rsi              = calculate_rsi(closes, period=14)
    globals()["_last_rsi"] = rsi
    macd_l, macd_s, _ = calculate_macd(closes)
    er60 = calculate_efficiency_ratio(closes, period=60)
    adx_val, plus_di, minus_di = calculate_directional_index(highs, lows, closes, period=14)
    atr_norm_val = compute_rolling_atr_zscore(highs, lows, closes, atr_period=ATR_PERIOD, lookback=60)

    # ── Regime detection (Phase 2) ────────────────────────────
    _ema_history.append(ema)
    _atr_history.append(atr)
    if len(_ema_history) > 50: _ema_history.pop(0)
    if len(_atr_history) > 50: _atr_history.pop(0)
    _current_regime = detect_regime(closes, _ema_history, atr, _atr_history)
    regime_score_threshold = get_threshold(_current_regime, MIN_SCORE)

    # ── Paper position update ─────────────────────────────────
    closed_paper_positions = []
    if config.PAPER_TRADING and _paper:
        closed_paper_positions = _paper.update(price)

    # Get active positions for trailing / state checks
    positions = get_positions()

    # ── RL Agent Manual Overrides State Synchronization ───────
    manual_trades = []
    for pos in positions:
        magic = getattr(pos, "magic", 0)
        if magic != 123456:
            pos_type = getattr(pos, "type", 0)
            manual_trades.append({
                'ticket': pos.ticket,
                'type': 'BUY' if pos_type == mt5.ORDER_TYPE_BUY else 'SELL',
                'entry_price': getattr(pos, "price_open", pos.price_open if hasattr(pos, "price_open") else 0.0),
                'current_price': getattr(pos, "price_current", pos.price_current if hasattr(pos, "price_current") else 0.0),
                'volume': getattr(pos, "volume", pos.volume if hasattr(pos, "volume") else 0.0),
                'pnl': getattr(pos, "profit", pos.profit if hasattr(pos, "profit") else 0.0),
                'magic': magic
            })
    
    if manual_trades:
        already_overridden = getattr(_rl_agent, "has_manual_override", False)
        agent_mode = _rl_agent.sync_with_manual_positions(manual_trades)
        if not already_overridden:
            logger.info(f"Agent synced. Mode: {agent_mode}")
            send_telegram_alert(
                f"⚠️ Agent Aware of Manual Trade\n"
                f"Direction: {manual_trades[0]['type']}\n"
                f"Entry: ${manual_trades[0]['entry_price']:.2f}\n"
                f"P&L: ${manual_trades[0]['pnl']:.2f}\n"
                f"Agent is now TRAILING this position."
            )
    else:
        _rl_agent.has_manual_override = False

    # ── Quantitative Feature Engineering for RF Meta-Filter & RL ──
    safe_atr = max(atr, 0.1)
    z_m1_val = (price - ema) / safe_atr
    z_h1_val = (price - h1_ema) / safe_atr if 'h1_ema' in locals() and h1_ema else (1.0 if h1_trend == TREND_BULLISH else -1.0)
    if m5_ema is not None:
        z_m5_val = (price - m5_ema) / safe_atr
    elif 'h4_ema' in locals() and h4_ema:
        z_m5_val = (price - h4_ema) / safe_atr
    else:
        z_m5_val = 1.0 if h1_trend == TREND_BULLISH else -1.0
    z_align_val = min(abs(z_h1_val), abs(z_m5_val)) * (1.0 if (z_h1_val * z_m5_val) > 0 else -1.0)

    spread_diff = (tick.ask - tick.bid) if (tick and getattr(tick, 'ask', None) and getattr(tick, 'bid', None)) else 0.2
    # Convert $ spread to XAUUSD points (*100) to match historical CSV units used in RF training
    spread_ratio_val = float((spread_diff * 100.0) / safe_atr)

    realized_vol_20_val = 0.0
    if len(closes) >= 21:
        log_rets = [math.log(max(closes[i], 1e-8) / max(closes[i-1], 1e-8)) for i in range(-20, 0)]
        mean_ret = sum(log_rets) / len(log_rets)
        var_ret = sum((r - mean_ret) ** 2 for r in log_rets) / len(log_rets)
        realized_vol_20_val = float(math.sqrt(var_ret))

    rsi_slope_5_val = 0.0
    if len(closes) >= 20:
        rsi_prev5 = calculate_rsi(closes[:-5], period=14)
        # Keep raw 5-bar RSI delta (not /5) to match RF training compute_technical_series
        rsi_slope_5_val = float(rsi - rsi_prev5)

    # ── RF Meta-Filter Baseline Prediction & Alignment ────────
    _current_rf_prob = 0.55
    _h = datetime.now(timezone.utc).hour
    _base_rl_state = {
        "rsi":              rsi,
        "rsi_slope_5":      rsi_slope_5_val,
        "macd_hist":        macd_l - macd_s,
        "atr":              atr,
        "ema_distance_pct": (price - ema) / max(ema, 1.0) * 100.0,
        "atr_normalized":   atr_norm_val,
        "z_m1":             z_m1_val,
        "z_h1":             z_h1_val,
        "z_m5":             z_m5_val,
        "z_alignment":      z_align_val,
        "realized_vol_20":  realized_vol_20_val,
        "spread_ratio":     spread_ratio_val,
        "hour":             _h,
        "hour_sin":         math.sin(2 * math.pi * _h / 24.0),
        "hour_cos":         math.cos(2 * math.pi * _h / 24.0),
        "session":          0 if _get_session() == "ASIAN" else (1 if _get_session() == "LONDON" else 2),
        "session_london":   1.0 if 7 <= _h < 16 else 0.0,
        "session_ny":       1.0 if 12 <= _h < 21 else 0.0,
        "session_asian":    1.0 if 0 <= _h < 8 else 0.0,
        "position":         0,
        "log_ret":          math.log(max(closes[-1], 1e-8) / max(closes[-2], 1e-8)) if len(closes) >= 2 else 0.0,
        "candle_time":      last_candle_time,
    }
    if _rf_filter is not None and getattr(_rf_filter, "is_fitted", False):
        try:
            _current_rf_prob = _rf_filter.predict_probability(_base_rl_state)
        except Exception:
            pass
    globals()["_last_rf_prob"] = _current_rf_prob
    globals()["_last_h4_bias"] = h4_trend
    globals()["_last_h1_trend"] = h1_trend
    globals()["_last_regime"] = REGIME_LABELS.get(_current_regime, _current_regime) if REGIME_LABELS else str(_current_regime)

    # ── Loop through active SaaS accounts dynamically ─────────
    for user in active_users:
        user_id = user["user_id"]
        risk_multiplier = user["risk_multiplier"]
        ustate = _get_user_state(user_id)

        # ── Check paper trade closure for this user ───────────
        if config.PAPER_TRADING and _paper:
            user_ticket = ustate.get("ticket")
            closed_pos = None
            for cp in closed_paper_positions:
                if cp.ticket == user_ticket:
                    closed_pos = cp
                    break
            if closed_pos:
                reason = getattr(closed_pos, "close_reason", "SL hit [paper]")
                _handle_trade_closed(closed_pos.profit, price, reason, user_id=user_id)
                ustate["state"] = STATE_COOLDOWN
                ustate["ticket"] = None
                ustate["peak_profit"] = 0.0

        # ── User-specific Daily Limits & Cooldown ─────────────
        stats = _get_effective_stats(user_id)
        current_max_trades = getattr(config, "MAX_TRADES_PER_DAY", MAX_TRADES_PER_DAY or 12)
        is_limit_reached = stats["today_trades"] >= current_max_trades
        if config and not getattr(config, "PAPER_TRADING", True) and getattr(mt5, "history_deals_get", None):
            is_loss_locked = DAILY_LOSS_LIMIT is not None and stats["today_pnl"] <= float(DAILY_LOSS_LIMIT)
            is_profit_locked = DAILY_PROFIT_TARGET is not None and stats["today_pnl"] >= float(DAILY_PROFIT_TARGET)
        else:
            is_loss_locked = check_daily_lock(DAILY_LOSS_LIMIT, user_id=user_id)
            is_profit_locked = check_profit_lock(DAILY_PROFIT_TARGET, user_id=user_id)

        cooldown_left = _compute_cooldown_remaining(ustate)

        # Maintain coherent state
        _resolve_live_engine_state(
            ustate,
            limit_reached=is_limit_reached,
            is_loss_locked=is_loss_locked,
            is_profit_locked=is_profit_locked,
            cd_left=cooldown_left,
        )

        # Only pause new entries on daily limit / profit lock / cooldown; NEVER abandon an active open trade
        if ustate.get("ticket") is None and (is_limit_reached or is_loss_locked or is_profit_locked or cooldown_left > 0):
            continue

        # ── Live PnL check & Stop trailing for active user ────
        user_ticket = ustate.get("ticket")
        user_position = None
        if user_ticket is not None:
            for pos in positions:
                if pos.ticket == user_ticket:
                    user_position = pos
                    break

        live_pnl = user_position.profit if user_position else 0.0
        now_str = datetime.now().strftime("%H:%M")
        logger.info(
            f"{'[P]' if config.PAPER_TRADING else ''}{now_str} User {user['name']} | "
            f"price={price:.2f} ema={ema:.2f} | "
            f"h4={h4_trend} h1={h1_trend} rsi={rsi:.1f} | "
            f"state={ustate['state']} regime={REGIME_LABELS.get(_current_regime, _current_regime)} | "
            f"float={live_pnl:.2f}"
        )

        # ═══════════════════════════════════════════════════════
        # STATE MACHINE
        # ═══════════════════════════════════════════════════════

        if ustate["state"] == STATE_WAITING:
            if not can_trade_again(user_id):
                continue

            # ── 1. Pullback Detection & Freshness Expiry ──
            setup_dir = _update_pullback_state(
                ustate, user["name"], price, ema, atr, h1_trend, h4_trend,
                require_h4=bool(REQUIRE_H4_ALIGNMENT),
                m5_trend=m5_trend,
                h1_fast_trend=h1_fast_trend,
                ema_fast=m1_ema_fast,
            )

            # ── 2. RL Inference and Veto ──
            _pos_code = 0  # flat
            if user_position:
                _pos_code = 1 if user_position.type == mt5.ORDER_TYPE_BUY else 2
            _rl_state = dict(_base_rl_state)
            _rl_state["position"] = _pos_code
            try:
                rl_action = _rl_agent.predict(_rl_state)
                rl_conf   = _rl_agent.get_confidence(_rl_state)
            except Exception as exc:
                logger.warning(f"RL inference exception for user {user_id}: {exc} — falling back to HOLD", exc_info=True)
                rl_action = "HOLD"
                rl_conf   = {"HOLD": 0.333, "BUY": 0.333, "SELL": 0.333}
            logger.info(f"User {user_id} ({user['name']}) RL: {rl_action} | conf={rl_conf}")

            # Track RL conviction boost without letting a biased PPO policy starve valid MTF/RF setups
            rl_degenerate = (rl_action == "HOLD" and rl_conf.get("HOLD", 0.0) >= 0.995)

            # ── 3. RSI Extreme Guard (block entries into exhausted moves) ──
            if rsi < RSI_OVERSOLD_BLOCK and setup_dir == TREND_BEARISH:
                logger.debug(f"User {user['name']} RSI={rsi:.1f} < {RSI_OVERSOLD_BLOCK} — SELL blocked (oversold)")
                continue
            if rsi > RSI_OVERBOUGHT_BLOCK and setup_dir == TREND_BULLISH:
                logger.debug(f"User {user['name']} RSI={rsi:.1f} > {RSI_OVERBOUGHT_BLOCK} — BUY blocked (overbought)")
                continue

            # ── 4. Unified Trade Entry Execution (BUY & SELL) ──
            cand_dir = "BUY" if setup_dir == TREND_BULLISH else ("SELL" if setup_dir == TREND_BEARISH else None)
            if cand_dir and ustate["pullback_seen"]:
                anchor_ema, anchor_name, _ = _resolve_pullback_anchor(
                    setup_dir, price, ema, atr, ema_fast=m1_ema_fast
                )
                candle_open = float(last_closed["open"])
                prev_close = float(closes[-2]) if len(closes) >= 2 else price
                live_px = (tick.ask if cand_dir == "BUY" else tick.bid) if tick else None
                filter_ok, filter_reason = _passes_entry_action_filters(
                    cand_dir, price, anchor_ema, atr, candle_open, prev_close,
                    rsi_slope_5_val, ustate.get("last_loss_price", 0.0), live_price=live_px,
                    er60=er60, plus_di=plus_di, minus_di=minus_di,
                    last_loss_time=ustate.get("last_loss_time", 0.0),
                )
                if not filter_ok:
                    if ustate.get("_last_skip_reason") != filter_reason:
                        ustate["_last_skip_reason"] = filter_reason
                        logger.info(f"User {user['name']} {cand_dir} skipped ({anchor_name}): {filter_reason}")
                    continue
                ustate.pop("_last_skip_reason", None)

                score, reasons = calculate_score(
                    True, ustate["pullback_seen"], atr, price, anchor_ema, True,
                    rsi=rsi, macd_line=macd_l, macd_signal=macd_s, direction=cand_dir,
                    user_id=user_id, stats=stats,
                    daily_loss_limit=DAILY_LOSS_LIMIT, daily_profit_target=DAILY_PROFIT_TARGET,
                )
                min_req_score = max(int(getattr(config, "MIN_SCORE_TO_TRADE", 75)), regime_score_threshold)
                counter_h4 = (
                    (cand_dir == "BUY" and h4_trend == TREND_BEARISH)
                    or (cand_dir == "SELL" and h4_trend == TREND_BULLISH)
                )
                cautious_lag = (setup_dir != h1_trend)
                mtf_sustained = (m5_trend == setup_dir and h1_fast_trend == setup_dir)
                effective_risk_mult = risk_multiplier * (0.60 if (counter_h4 or cautious_lag) else 1.0)
                logger.info(
                    f"User {user['name']} {cand_dir} ({anchor_name}) score={score}/{min_req_score} | "
                    f"h4={h4_trend} m5={m5_trend} er60={er60:.2f} di={plus_di:.1f}/{minus_di:.1f} "
                    f"(risk={effective_risk_mult:.2f}x) | {reasons}"
                )
                if score >= min_req_score:
                    vetoed, opp_dir, opp_conf = _is_opposite_rl_veto(cand_dir, rl_action, rl_conf, rl_degenerate)
                    if vetoed:
                        logger.warning(
                            f"User {user['name']} {cand_dir} vetoed by strong opposite RL "
                            f"({opp_dir}={opp_conf * 100:.1f}% >= {OPPOSITE_RL_VETO_CONF * 100:.0f}%)"
                        )
                        continue
                    rl_edge = float(rl_conf.get(cand_dir, 0.0))
                    rl_strong = (not rl_degenerate) and (rl_action == cand_dir) and (rl_edge >= MIN_RL_EDGE_CONF)
                    rf_prob = 0.50
                    if _rf_filter is not None and getattr(_rf_filter, "is_fitted", False):
                        rf_threshold = _compute_rf_threshold(counter_h4, score, mtf_sustained, rl_strong)
                        rf_ok, rf_prob, rf_reason = _rf_filter.evaluate_trade(cand_dir, _rl_state, min_prob_override=rf_threshold)
                        if not rf_ok:
                            logger.warning(f"User {user['name']} {rf_reason}")
                            continue
                        logger.info(f"User {user['name']} {rf_reason}")

                    base_conv = rl_edge if rl_strong else 1.0
                    entry_conviction = max(base_conv, float(rf_prob * 1.5))
                    order_type = mt5.ORDER_TYPE_BUY if cand_dir == "BUY" else mt5.ORDER_TYPE_SELL
                    if send_order(user_id, effective_risk_mult, order_type, atr, score, conviction=entry_conviction, rf_prob=rf_prob):
                        ustate["state"] = STATE_IN_TRADE
                        ustate["trend"] = setup_dir
                        ustate["pullback_seen"] = False
                        ustate["pullback_time"] = None
                        ustate["pullback_dir"] = TREND_NONE
                        ustate["breakeven_done"] = False
                        ustate["partial_tp_done"] = False

        elif ustate["state"] == STATE_IN_TRADE:
            if not user_position:
                if not config.PAPER_TRADING:
                    pnl_closed, exit_px_closed, reason_closed = _get_mt5_closed_deal_info(
                        user_ticket, ustate["last_known_profit"], price
                    )
                    _handle_trade_closed(pnl_closed, exit_px_closed, reason_closed, user_id=user_id)
                ustate["state"] = STATE_COOLDOWN
                ustate["ticket"] = None
                ustate["peak_profit"] = 0.0
            else:
                _manage_open_position(user, ustate, user_position, price, atr, rsi)

        elif ustate["state"] == STATE_COOLDOWN:
            if can_trade_again(user_id):
                ustate["state"] = STATE_WAITING

    # Write fallback engine status for active user
    try:
        primary_uid = active_users[0]["user_id"] if active_users else 4
        u_main = _get_user_state(primary_uid)
        stats_main = _get_effective_stats(primary_uid)
        current_max = getattr(config, "MAX_TRADES_PER_DAY", MAX_TRADES_PER_DAY or 12)
        cd_left = _compute_cooldown_remaining(u_main)
        limit_reached_flag = stats_main["today_trades"] >= current_max

        now_dt = datetime.now()
        midnight = (now_dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        reset_secs = max(0, int((midnight - now_dt).total_seconds()))
        rh = reset_secs // 3600
        rm = (reset_secs % 3600) // 60
        reset_str = f"{rh}h {rm}m (12:00 AM IST)"

        regime_label = REGIME_LABELS.get(_current_regime, _current_regime) if REGIME_LABELS else str(_current_regime)
        active_state = _resolve_live_engine_state(
            u_main,
            limit_reached=limit_reached_flag,
            is_loss_locked=(u_main.get("state") == STATE_DAILY_LOCKED),
            is_profit_locked=(u_main.get("state") == STATE_PROFIT_LOCKED),
            cd_left=cd_left,
        )

        write_status(
            SYMBOL,
            active_state,
            ema,
            trend=u_main["trend"],
            last_close=price,
            rf_prob=_current_rf_prob,
            rf_approved=(_current_rf_prob >= 0.45),
            h4_bias=h4_trend,
            h1_trend=h1_trend,
            regime=regime_label,
            z_m1=round((price - ema) / max(atr, 0.1), 2),
            rsi=round(rsi, 1),
            atr=round(atr, 2),
            spread=round((tick.ask - tick.bid), 2) if tick else 0.20,
            today_trades=stats_main["today_trades"],
            max_daily_trades=current_max,
            limit_reached=limit_reached_flag,
            cooldown_left=cd_left,
            reset_seconds_left=reset_secs,
            reset_time_str=reset_str,
        )
        shared_state.engine_state = active_state
    except Exception as e:
        if logger:
            logger.error(f"Status write error: {e}")

    time.sleep(SLEEP_TIME)


if __name__ == "__main__":
    main()
