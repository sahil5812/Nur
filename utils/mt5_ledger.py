"""
utils/mt5_ledger.py — Live MT5 Deal-History & Performance Mirror.

When PAPER_TRADING=False, this module acts as the single source of truth for
Dashboard metrics (Today's P&L, Total Realized, Win Rate, History, Equity Curve,
and Performance Analytics) directly from the connected MT5 account's closed deals,
guaranteeing 100% parity between MetaTrader 5 and the Nur Terminal UI.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import threading
import time
from typing import Any

_CACHE_LOCK = threading.Lock()
_DEAL_CACHE: dict[str, Any] = {"ts": 0.0, "login": None, "trades": []}


def _session_from_ts(ts: int) -> str:
    h = datetime.fromtimestamp(ts, tz=timezone.utc).hour
    if 7 <= h < 16:
        return "LONDON"
    if 12 <= h < 21:
        return "NY"
    return "ASIAN"


def _classify_exit_reason(deal: Any) -> str:
    comment = str(getattr(deal, "comment", "") or "")
    if "partial" in comment.lower():
        return "Partial TP 50%"
    reason = getattr(deal, "reason", None)
    if reason == 4:  # DEAL_REASON_SL
        return "SL hit"
    if reason == 5:  # DEAL_REASON_TP
        return "TP hit"
    return "Closed [MT5]"


def deals_to_closed_trades(deals: list[Any] | tuple[Any, ...] | None) -> list[dict[str, Any]]:
    """Convert raw MT5 history deals into dashboard-compatible closed trade records (newest first)."""
    if not deals:
        return []

    entry_by_pos: dict[int, Any] = {}
    for d in deals:
        pos_id = int(getattr(d, "position_id", 0) or 0)
        entry_flag = getattr(d, "entry", None)
        d_type = getattr(d, "type", None)
        if pos_id > 0 and entry_flag == 0 and d_type in (0, 1):
            if pos_id not in entry_by_pos:
                entry_by_pos[pos_id] = d

    closed: list[dict[str, Any]] = []
    for d in deals:
        entry_flag = getattr(d, "entry", None)
        d_type = getattr(d, "type", None)
        vol = float(getattr(d, "volume", 0.0) or 0.0)
        sym = str(getattr(d, "symbol", "") or "")
        # Skip balance/credit/deposit deals (type >= 2, volume == 0, empty symbol) and entry-only deals
        if entry_flag not in (1, 2) or d_type not in (0, 1) or vol <= 0 or not sym:
            continue

        pos_id = int(getattr(d, "position_id", 0) or 0)
        entry_deal = entry_by_pos.get(pos_id)
        if entry_deal is not None:
            orig_dir = "BUY" if getattr(entry_deal, "type", 0) == 0 else "SELL"
            entry_price = float(getattr(entry_deal, "price", 0.0) or 0.0)
            entry_ts = int(getattr(entry_deal, "time", 0) or 0)
        else:
            # Closing SELL (type==1) closed an original BUY, and vice versa
            orig_dir = "BUY" if d_type == 1 else "SELL"
            entry_price = float(getattr(d, "price", 0.0) or 0.0)
            entry_ts = int(getattr(d, "time", 0) or 0)

        exit_ts = int(getattr(d, "time", 0) or 0)
        exit_price = float(getattr(d, "price", 0.0) or 0.0)
        pnl = (
            float(getattr(d, "profit", 0.0) or 0.0)
            + float(getattr(d, "swap", 0.0) or 0.0)
            + float(getattr(d, "commission", 0.0) or 0.0)
            + float(getattr(d, "fee", 0.0) or 0.0)
        )

        closed.append({
            "id": int(getattr(d, "ticket", pos_id) or pos_id),
            "ticket": pos_id or int(getattr(d, "ticket", 0) or 0),
            "symbol": sym,
            "direction": orig_dir,
            "entry_price": round(entry_price, 2),
            "exit_price": round(exit_price, 2),
            "lot": round(vol, 2),
            "pnl": round(pnl, 2),
            "exit_reason": _classify_exit_reason(d),
            "is_paper": 0,
            "entry_time": datetime.fromtimestamp(entry_ts).isoformat() if entry_ts else "",
            "exit_time": datetime.fromtimestamp(exit_ts).isoformat() if exit_ts else "",
            "session": _session_from_ts(exit_ts) if exit_ts else "LONDON",
        })

    closed.sort(key=lambda r: (r["exit_time"], r["id"]), reverse=True)
    return closed


def fetch_mt5_closed_trades(mt5_mod=None, ttl_secs: float = 1.0) -> list[dict[str, Any]]:
    """Fetch closed trades from the active MT5 terminal with a lightweight 1s IPC cache."""
    if mt5_mod is None:
        import MetaTrader5 as mt5_mod

    now = time.time()
    acc_login = None
    try:
        if mt5_mod.initialize():
            acc = mt5_mod.account_info()
            acc_login = getattr(acc, "login", None) if acc else None
        else:
            return []
    except Exception:
        return []

    with _CACHE_LOCK:
        if (
            ttl_secs > 0
            and (now - _DEAL_CACHE["ts"]) < ttl_secs
            and _DEAL_CACHE["login"] == acc_login
        ):
            return list(_DEAL_CACHE["trades"])

    try:
        deals = mt5_mod.history_deals_get(datetime(2020, 1, 1), datetime.now() + timedelta(days=1))
        parsed = deals_to_closed_trades(deals)
    except Exception:
        parsed = []

    with _CACHE_LOCK:
        _DEAL_CACHE["ts"] = now
        _DEAL_CACHE["login"] = acc_login
        _DEAL_CACHE["trades"] = parsed

    return list(parsed)


def compute_stats_from_trades(trades_newest_first: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute exact bot_stats-shaped summary from closed trades list."""
    today_str = str(datetime.now().date())
    ordered = list(reversed(trades_newest_first))  # oldest -> newest for streaks

    total_trades = len(ordered)
    today_trades = 0
    wins = 0
    losses = 0
    total_pnl = 0.0
    today_pnl = 0.0
    best_win = 0.0
    worst_loss = 0.0
    gross_win = 0.0
    gross_loss = 0.0
    win_streak = 0
    loss_streak = 0
    max_win_streak = 0
    max_loss_streak = 0

    for tr in ordered:
        pnl = float(tr.get("pnl", 0.0) or 0.0)
        exit_time = str(tr.get("exit_time", "") or "")
        total_pnl += pnl
        if exit_time.startswith(today_str):
            today_trades += 1
            today_pnl += pnl

        if pnl > 0:
            wins += 1
            gross_win += pnl
            win_streak += 1
            loss_streak = 0
            best_win = max(best_win, pnl)
            max_win_streak = max(max_win_streak, win_streak)
        else:
            losses += 1
            gross_loss += abs(pnl)
            loss_streak += 1
            win_streak = 0
            worst_loss = min(worst_loss, pnl)
            max_loss_streak = max(max_loss_streak, loss_streak)

    return {
        "total_trades": total_trades,
        "today_trades": today_trades,
        "wins": wins,
        "losses": losses,
        "win_rate": round((wins / total_trades) * 100.0, 2) if total_trades > 0 else 0.0,
        "total_pnl": round(total_pnl, 2),
        "today_pnl": round(today_pnl, 2),
        "best_win": round(best_win, 2),
        "worst_loss": round(worst_loss, 2),
        "win_streak": win_streak,
        "loss_streak": loss_streak,
        "max_win_streak": max_win_streak,
        "max_loss_streak": max_loss_streak,
        "avg_win": round(gross_win / wins, 2) if wins > 0 else 0.0,
        "avg_loss": round(gross_loss / losses, 2) if losses > 0 else 0.0,
        "gross_win": round(gross_win, 2),
        "gross_loss": round(gross_loss, 2),
        "trading_locked": False,
        "last_reset_day": today_str,
        "loss_lock_timestamp": None,
    }


def compute_equity_from_trades(trades_newest_first: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute cumulative equity trajectory points (oldest -> newest)."""
    cumulative = 0.0
    points = []
    for tr in reversed(trades_newest_first):
        pnl = float(tr.get("pnl", 0.0) or 0.0)
        cumulative += pnl
        points.append({
            "time": tr.get("exit_time", ""),
            "pnl": round(pnl, 2),
            "equity": round(cumulative, 2),
        })
    return {"points": points, "total_pnl": round(cumulative, 2)}


def compute_analytics_from_trades(trades_newest_first: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute Performance Metrics dock summary and session breakdown."""
    total = len(trades_newest_first)
    if total == 0:
        return {
            "summary": {
                "total": 0, "wins": 0, "losses": 0, "win_rate": 0.0,
                "profit_factor": 0.0, "avg_pnl": 0.0, "best": 0.0, "worst": 0.0,
            },
            "by_session": {},
            "by_score": {},
            "by_regime": {},
        }

    pnls = [float(tr.get("pnl", 0.0) or 0.0) for tr in trades_newest_first]
    wins = sum(1 for p in pnls if p > 0)
    gw = sum(p for p in pnls if p > 0)
    gl = sum(abs(p) for p in pnls if p <= 0)
    pf = round(gw / gl, 2) if gl > 0 else 999.0

    by_session: dict[str, dict[str, Any]] = {}
    for tr in trades_newest_first:
        sess = tr.get("session") or "UNKNOWN"
        bucket = by_session.setdefault(sess, {"total": 0, "wins": 0, "win_rate": 0.0})
        bucket["total"] += 1
        if float(tr.get("pnl", 0.0) or 0.0) > 0:
            bucket["wins"] += 1
    for bucket in by_session.values():
        bucket["win_rate"] = round((bucket["wins"] / bucket["total"]) * 100.0, 1)

    return {
        "summary": {
            "total": total,
            "wins": wins,
            "losses": total - wins,
            "win_rate": round((wins / total) * 100.0, 1),
            "profit_factor": pf,
            "avg_pnl": round(sum(pnls) / total, 2),
            "best": round(max(pnls), 2),
            "worst": round(min(pnls), 2),
        },
        "by_session": by_session,
        "by_score": {},
        "by_regime": {},
    }


def get_point_value_per_lot(
    symbol: str,
    ref_price: float | None = None,
    mt5_mod=None,
    is_paper: bool = False,
) -> float:
    """Return account-currency P&L for a 1.00 price move on 1.0 lot (e.g. ~10268 INR vs 100 USD)."""
    if is_paper:
        return 100.0
    if mt5_mod is None:
        return 100.0
    calc_profit = getattr(mt5_mod, "order_calc_profit", None)
    tick_fn = getattr(mt5_mod, "symbol_info_tick", None)
    if calc_profit is None or tick_fn is None:
        return 100.0
    try:
        p = ref_price
        if p is None:
            t = tick_fn(symbol)
            p = float(getattr(t, "ask", 0.0) or getattr(t, "bid", 0.0)) if t else 0.0
        if p and p > 0:
            val = calc_profit(getattr(mt5_mod, "ORDER_TYPE_BUY", 0), symbol, 1.0, p, p + 1.0)
            if val is not None and abs(float(val)) > 1.0:
                return abs(float(val))
    except Exception:
        pass
    return 100.0
