"""
indicators/trend_strength.py — Quantitative Trend Quality & Anti-Chop Indicators.

Provides scale-invariant trend strength metrics computed strictly from closed bars:
  - Kaufman Efficiency Ratio (ER60): separates clean directional flow from choppy whipsaws.
  - Wilder Directional Movement Index (+DI / -DI / ADX): confirms active buyer/seller dominance.
  - Rolling ATR Z-Score: keeps volatility normalization calibrated across price regimes.
"""

from __future__ import annotations

from typing import Sequence

import numpy as np


def calculate_efficiency_ratio(closes: Sequence[float], period: int = 60) -> float:
    """Return Kaufman Efficiency Ratio in [0.0, 1.0]; returns 1.0 if history < period + 1."""
    if period <= 0 or len(closes) < period + 1:
        return 1.0
    window = np.asarray(closes[-(period + 1):], dtype=np.float64)
    net_change = abs(float(window[-1] - window[0]))
    total_path = float(np.sum(np.abs(np.diff(window))))
    if total_path <= 1e-12:
        return 0.0
    return round(min(max(net_change / total_path, 0.0), 1.0), 4)


def _true_ranges(
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
) -> np.ndarray:
    """Vectorized True Range series matching standard OHLC definition."""
    tr = np.empty(len(closes), dtype=np.float64)
    tr[0] = highs[0] - lows[0]
    if len(closes) > 1:
        prev_c = closes[:-1]
        tr[1:] = np.maximum(
            highs[1:] - lows[1:],
            np.maximum(np.abs(highs[1:] - prev_c), np.abs(lows[1:] - prev_c)),
        )
    return tr


def _rolling_sum(values: np.ndarray, period: int) -> np.ndarray:
    """Fast prefix-sum rolling window sum (min_periods=1 for leading bars)."""
    csum = np.cumsum(values, dtype=np.float64)
    out = csum.copy()
    if len(values) > period:
        out[period:] = csum[period:] - csum[:-period]
    return out


def calculate_directional_index(
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    period: int = 14,
) -> tuple[float, float, float]:
    """Return (adx, plus_di, minus_di) for the latest closed bar; neutral fallback if short."""
    n = min(len(highs), len(lows), len(closes))
    if period <= 1 or n < period * 2:
        return 20.0, 20.0, 20.0

    h = np.asarray(highs[-n:], dtype=np.float64)
    l = np.asarray(lows[-n:], dtype=np.float64)
    c = np.asarray(closes[-n:], dtype=np.float64)

    tr = _true_ranges(h, l, c)
    up_move = np.diff(h, prepend=h[0])
    dn_move = -np.diff(l, prepend=l[0])
    plus_dm = np.where((up_move > dn_move) & (up_move > 0.0), up_move, 0.0)
    minus_dm = np.where((dn_move > up_move) & (dn_move > 0.0), dn_move, 0.0)

    tr_sum = _rolling_sum(tr, period) + 1e-9
    plus_di_s = 100.0 * _rolling_sum(plus_dm, period) / tr_sum
    minus_di_s = 100.0 * _rolling_sum(minus_dm, period) / tr_sum
    dx_s = 100.0 * np.abs(plus_di_s - minus_di_s) / (plus_di_s + minus_di_s + 1e-9)

    adx = float(np.mean(dx_s[-period:]))
    return round(adx, 2), round(float(plus_di_s[-1]), 2), round(float(minus_di_s[-1]), 2)


def has_directional_edge(
    direction: str,
    er60: float | None = None,
    plus_di: float | None = None,
    minus_di: float | None = None,
    min_er: float = 0.08,
    min_di_diff: float = 0.0,
) -> tuple[bool, str]:
    """Reject choppy non-directional ranges (ER60 < min_er) or opposing DI pressure."""
    if er60 is not None and float(er60) < min_er:
        return False, f"choppy market (ER60={float(er60):.3f} < {min_er:.2f})"
    if plus_di is not None and minus_di is not None:
        di_diff = (float(plus_di) - float(minus_di)) if direction == "BUY" else (float(minus_di) - float(plus_di))
        if di_diff <= min_di_diff:
            return False, f"weak DI dominance (+DI={float(plus_di):.1f}, -DI={float(minus_di):.1f})"
    return True, "ok"


def compute_rolling_atr_zscore(
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    atr_period: int = 14,
    lookback: int = 60,
) -> float:
    """Compute rolling Z-score of current ATR(atr_period) over recent closed bars in [-3.0, 3.0]."""
    n = min(len(highs), len(lows), len(closes))
    if n < atr_period + 5:
        return 0.0

    h = np.asarray(highs[-n:], dtype=np.float64)
    l = np.asarray(lows[-n:], dtype=np.float64)
    c = np.asarray(closes[-n:], dtype=np.float64)

    tr = _true_ranges(h, l, c)
    # Build simple rolling ATR matching bot_engine's ATR definition
    tr_sum = _rolling_sum(tr, atr_period)
    counts = np.minimum(np.arange(1, n + 1), atr_period).astype(np.float64)
    atr_series = np.maximum(tr_sum / counts, 0.1)

    valid = atr_series[atr_period - 1:]
    if len(valid) < 5:
        return 0.0
    tail = valid[-min(lookback, len(valid)):]
    mean = float(np.mean(tail))
    std = float(np.std(tail))
    if std < 1e-6:
        return 0.0
    z = (float(tail[-1]) - mean) / std
    return round(float(np.clip(z, -3.0, 3.0)), 4)
