from datetime import datetime, timedelta
from types import SimpleNamespace

import bot_engine as be
from utils.mt5_ledger import (
    compute_analytics_from_trades,
    compute_equity_from_trades,
    compute_stats_from_trades,
    deals_to_closed_trades,
    fetch_mt5_closed_trades,
)


def _ts(dt: datetime) -> int:
    return int(dt.timestamp())


def test_deals_to_closed_trades_filters_deposits_and_pairs_entries():
    now = datetime.now().replace(microsecond=0)
    t_dep = _ts(now - timedelta(hours=3))
    t_in_1 = _ts(now - timedelta(hours=2))
    t_out_1 = _ts(now - timedelta(hours=1))
    t_in_2 = _ts(now - timedelta(minutes=40))
    t_out_2 = _ts(now - timedelta(minutes=10))

    deals = [
        # Balance deposit deal should be skipped
        SimpleNamespace(
            ticket=1, position_id=0, entry=0, type=2, volume=0.0,
            symbol="", price=0.0, profit=5000.0, swap=0.0, commission=0.0, fee=0.0,
            time=t_dep, comment="Deposit", reason=0,
        ),
        # Entry deal for pos 100 (BUY)
        SimpleNamespace(
            ticket=10, position_id=100, entry=0, type=0, volume=0.02,
            symbol="XAUUSDm", price=3630.0, profit=0.0, swap=0.0, commission=-1.0, fee=0.0,
            time=t_in_1, comment="NUR SaaS 4", reason=0,
        ),
        # Exit deal for pos 100 (SELL closing BUY, TP hit)
        SimpleNamespace(
            ticket=11, position_id=100, entry=1, type=1, volume=0.02,
            symbol="XAUUSDm", price=3635.0, profit=100.0, swap=-0.5, commission=-1.0, fee=0.0,
            time=t_out_1, comment="TP", reason=5,
        ),
        # Entry deal for pos 200 (SELL)
        SimpleNamespace(
            ticket=20, position_id=200, entry=0, type=1, volume=0.01,
            symbol="XAUUSDm", price=3640.0, profit=0.0, swap=0.0, commission=0.0, fee=0.0,
            time=t_in_2, comment="Manual", reason=0,
        ),
        # Exit deal for pos 200 (BUY closing SELL, SL hit)
        SimpleNamespace(
            ticket=21, position_id=200, entry=1, type=0, volume=0.01,
            symbol="XAUUSDm", price=3644.0, profit=-40.0, swap=0.0, commission=-0.5, fee=-0.5,
            time=t_out_2, comment="", reason=4,
        ),
    ]

    trades = deals_to_closed_trades(deals)
    assert len(trades) == 2

    # Sorted newest first: pos 200 then pos 100
    assert trades[0]["ticket"] == 200
    assert trades[0]["direction"] == "SELL"
    assert trades[0]["entry_price"] == 3640.0
    assert trades[0]["exit_price"] == 3644.0
    assert trades[0]["pnl"] == -41.0
    assert trades[0]["exit_reason"] == "SL hit"
    assert trades[0]["is_paper"] == 0

    assert trades[1]["ticket"] == 100
    assert trades[1]["direction"] == "BUY"
    assert trades[1]["entry_price"] == 3630.0
    assert trades[1]["exit_price"] == 3635.0
    assert trades[1]["pnl"] == 98.5
    assert trades[1]["exit_reason"] == "TP hit"


def test_compute_stats_equity_and_analytics_from_trades():
    today_iso = datetime.now().date().isoformat()
    yesterday_iso = (datetime.now().date() - timedelta(days=1)).isoformat()

    trades_newest_first = [
        {"pnl": -20.0, "exit_time": f"{today_iso}T14:00:00", "session": "NY"},
        {"pnl": 60.0, "exit_time": f"{today_iso}T10:00:00", "session": "LONDON"},
        {"pnl": 40.0, "exit_time": f"{yesterday_iso}T15:00:00", "session": "LONDON"},
    ]

    stats = compute_stats_from_trades(trades_newest_first)
    assert stats["total_trades"] == 3
    assert stats["today_trades"] == 2
    assert stats["wins"] == 2
    assert stats["losses"] == 1
    assert stats["total_pnl"] == 80.0
    assert stats["today_pnl"] == 40.0
    assert stats["best_win"] == 60.0
    assert stats["worst_loss"] == -20.0
    assert stats["win_streak"] == 0
    assert stats["loss_streak"] == 1
    assert stats["max_win_streak"] == 2

    equity = compute_equity_from_trades(trades_newest_first)
    assert equity["total_pnl"] == 80.0
    assert [p["equity"] for p in equity["points"]] == [40.0, 100.0, 80.0]

    analytics = compute_analytics_from_trades(trades_newest_first)
    assert analytics["summary"]["total"] == 3
    assert analytics["summary"]["wins"] == 2
    assert analytics["summary"]["losses"] == 1
    assert analytics["summary"]["profit_factor"] == 5.0
    assert analytics["by_session"]["LONDON"]["win_rate"] == 100.0
    assert analytics["by_session"]["NY"]["win_rate"] == 0.0

    empty_analytics = compute_analytics_from_trades([])
    assert empty_analytics["summary"]["total"] == 0
    assert empty_analytics["by_session"] == {}


def test_bot_engine_get_effective_stats_isolates_live_mt5_from_paper(monkeypatch):
    now_ts = int(datetime.now().timestamp())
    mock_mt5 = SimpleNamespace(
        initialize=lambda: True,
        account_info=lambda: SimpleNamespace(login=480687744),
        history_deals_get=lambda _f, _t: [
            SimpleNamespace(
                ticket=99, position_id=99, entry=0, type=2, volume=0.0,
                symbol="", price=0.0, profit=5000.0, swap=0.0, commission=0.0, fee=0.0,
                time=now_ts, comment="Deposit", reason=0,
            )
        ],
    )
    monkeypatch.setattr(be, "mt5", mock_mt5)
    monkeypatch.setattr(be, "config", SimpleNamespace(PAPER_TRADING=False))
    monkeypatch.setattr(be, "load_stats", lambda user_id=1: {"today_trades": 99, "today_pnl": 999.0, "loss_streak": 5})

    live_stats = be._get_effective_stats(4)
    assert live_stats["total_trades"] == 0
    assert live_stats["today_trades"] == 0
    assert live_stats["today_pnl"] == 0.0
    assert live_stats["loss_streak"] == 0

    monkeypatch.setattr(be, "config", SimpleNamespace(PAPER_TRADING=True))
    paper_stats = be._get_effective_stats(4)
    assert paper_stats["today_trades"] == 99
    assert paper_stats["today_pnl"] == 999.0
    assert paper_stats["loss_streak"] == 5

    # Direct fetch sanity
    assert fetch_mt5_closed_trades(mt5_mod=mock_mt5, ttl_secs=0) == []
