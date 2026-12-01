// src/components/OrderHistoryDrawer.jsx — Hamburger Slide-Over Order History
import React, { useState, useEffect, useCallback } from 'react';
import { getApiBase } from '../config';
import { formatCurrency } from '../utils/currency';

export default function OrderHistoryDrawer({
  open,
  onClose,
  token,
  currency = 'INR',
  fallbackTrades = [],
}) {
  const [orders, setOrders] = useState([]);
  const [totalCount, setTotalCount] = useState(0);
  const [filterDir, setFilterDir] = useState('ALL'); // 'ALL' | 'BUY' | 'SELL'
  const [loading, setLoading] = useState(false);

  const fetchOrders = useCallback(async () => {
    setLoading(true);
    try {
      const base = getApiBase();
      const authToken = token || localStorage.getItem('token');
      const headers = authToken ? { Authorization: `Bearer ${authToken}` } : {};
      const dirParam = filterDir !== 'ALL' ? `&direction=${filterDir}` : '';
      const res = await fetch(`${base}/api/trades?limit=200${dirParam}`, { headers });
      if (res.ok) {
        const json = await res.json();
        setOrders(Array.isArray(json.trades) ? json.trades : []);
        setTotalCount(json.total ?? (json.trades?.length || 0));
      } else {
        setOrders(fallbackTrades);
        setTotalCount(fallbackTrades.length);
      }
    } catch {
      setOrders(fallbackTrades);
      setTotalCount(fallbackTrades.length);
    } finally {
      setLoading(false);
    }
  }, [token, filterDir, fallbackTrades]);

  useEffect(() => {
    if (open) {
      fetchOrders();
    }
  }, [open, fetchOrders]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, onClose]);

  if (!open) return null;

  const displayed = orders.filter((t) => {
    if (filterDir === 'ALL') return true;
    const side = (t.direction || t.action || (t.type === 0 ? 'BUY' : 'SELL')).toUpperCase();
    return side === filterDir;
  });

  const netPnl = displayed.reduce((acc, t) => acc + (Number(t.pnl) || 0), 0);
  const wins = displayed.filter((t) => (Number(t.pnl) || 0) > 0).length;
  const losses = displayed.filter((t) => (Number(t.pnl) || 0) < 0).length;

  return (
    <div className="order-drawer-backdrop" onClick={onClose}>
      <aside className="order-drawer-panel" onClick={(e) => e.stopPropagation()}>
        {/* ── Drawer Header ── */}
        <div className="order-drawer-header">
          <div>
            <div className="order-drawer-title">
              Order History <span className="mono order-drawer-count">({totalCount})</span>
            </div>
            <div className="order-drawer-sub">
              Complete historical trade ledger · Paper &amp; Live Executions
            </div>
          </div>

          <button
            type="button"
            className="order-drawer-close"
            onClick={onClose}
            aria-label="Close Order History"
          >
            ×
          </button>
        </div>

        {/* ── Summary & Filter Bar ── */}
        <div className="order-drawer-toolbar">
          <div className="order-filter-group">
            {['ALL', 'BUY', 'SELL'].map((dir) => (
              <button
                key={dir}
                type="button"
                className={`tf-chip ${filterDir === dir ? 'active' : ''}`}
                onClick={() => setFilterDir(dir)}
              >
                {dir}
              </button>
            ))}
          </div>

          <div className="order-drawer-stats mono">
            <span>W/L: <strong>{wins}/{losses}</strong></span>
            <span>
              Net:{' '}
              <strong className={netPnl >= 0 ? 'positive' : 'negative'}>
                {formatCurrency(netPnl, currency, true)}
              </strong>
            </span>
            <button
              type="button"
              className="tf-chip"
              onClick={fetchOrders}
              disabled={loading}
              title="Refresh Order History"
            >
              {loading ? '…' : '↻ Refresh'}
            </button>
          </div>
        </div>

        {/* ── Orders Table ── */}
        <div className="order-drawer-body">
          {loading && displayed.length === 0 ? (
            <div className="dock-empty-state">
              <span className="empty-sub">Loading order history...</span>
            </div>
          ) : displayed.length === 0 ? (
            <div className="dock-empty-state">
              <span className="empty-sub">No historical orders found for this filter.</span>
            </div>
          ) : (
            <table className="terminal-table">
              <thead>
                <tr>
                  <th>Date &amp; Time</th>
                  <th>Side</th>
                  <th>Lot</th>
                  <th>Entry</th>
                  <th>Exit</th>
                  <th>Reason</th>
                  <th>Mode</th>
                  <th style={{ textAlign: 'right' }}>Net P&amp;L</th>
                </tr>
              </thead>
              <tbody>
                {displayed.map((t, idx) => {
                  const pnl = Number(t.pnl ?? 0);
                  const sideStr = (t.direction || t.action || (t.type === 0 ? 'BUY' : 'SELL')).toUpperCase();
                  const isBuy = sideStr === 'BUY';
                  const dt = t.exit_time ? new Date(t.exit_time) : null;
                  const timeLabel = dt && !isNaN(dt.getTime())
                    ? `${dt.toLocaleDateString([], { day: '2-digit', month: 'short' })} ${dt.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`
                    : '—';

                  return (
                    <tr key={t.id || t.ticket || idx}>
                      <td className="mono" style={{ color: 'var(--text-3)', whiteSpace: 'nowrap' }}>
                        {timeLabel}
                      </td>
                      <td>
                        <span className={`side-tag ${isBuy ? 'buy' : 'sell'}`}>
                          {isBuy ? 'Buy' : 'Sell'}
                        </span>
                      </td>
                      <td className="mono">{t.lot ?? t.lot_size ?? t.volume ?? '0.01'}</td>
                      <td className="mono">${Number(t.entry_price ?? t.price_open ?? 0).toFixed(2)}</td>
                      <td className="mono">${Number(t.exit_price ?? t.price_close ?? 0).toFixed(2)}</td>
                      <td style={{ fontSize: 11, color: 'var(--text-2)' }}>{t.exit_reason || '—'}</td>
                      <td>
                        <span
                          style={{
                            fontSize: 10,
                            fontWeight: 600,
                            padding: '2px 6px',
                            borderRadius: 'var(--radius-sm)',
                            backgroundColor: 'var(--bg-card2)',
                            border: '1px solid var(--border)',
                            color: t.is_paper ? 'var(--text-2)' : 'var(--green)',
                          }}
                        >
                          {t.is_paper ? 'Paper' : 'Live'}
                        </span>
                      </td>
                      <td
                        className={`mono ${pnl >= 0 ? 'positive' : 'negative'}`}
                        style={{ textAlign: 'right', fontWeight: 600, whiteSpace: 'nowrap' }}
                      >
                        {formatCurrency(pnl, currency, true)}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
        </div>
      </aside>
    </div>
  );
}
