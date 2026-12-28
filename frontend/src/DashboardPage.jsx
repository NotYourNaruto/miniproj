import React, { useEffect, useState } from "react";
import { formatIST } from "./utils/time.js";

function plainActionLabel(kind) {
  const map = {
    simulation_preview: "Delay preview",
    quotation: "Quote",
    purchase_order: "Supplier order",
    invoice: "Invoice",
    delay_notification: "Delay mail",
    inbox_review: "Inbox",
  };
  return map[kind] || kind.replaceAll("_", " ");
}

export default function DashboardPage({ onNavigate }) {
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  async function loadDashboard() {
    try {
      const res = await fetch("/api/dashboard");
      if (!res.ok) throw new Error(`Could not load overview (${res.status})`);
      setData(await res.json());
      setError(null);
    } catch (err) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    loadDashboard();
    const timer = setInterval(loadDashboard, 10000);
    return () => clearInterval(timer);
  }, []);

  function go(e, path) {
    e.preventDefault();
    if (onNavigate) onNavigate(path);
  }

  const cards = data?.cards || {};

  return (
    <>
      <div className="page-header">
        <div>
          <h1>Overview</h1>
          <p className="subtitle">Today’s orders, items waiting for your decision, and stock alerts.</p>
        </div>
        <button className="btn ghost" onClick={loadDashboard}>Refresh</button>
      </div>

      {error && <div className="error-box" style={{ marginBottom: "1rem" }}>{error}</div>}

      {data?.active_simulations?.length > 0 && (
        <div className="sim-alert-banner">
          <div style={{ fontWeight: 700 }}>
            Pending simulated delay ({data.active_simulations.length})
          </div>
          {data.active_simulations.map((sim) => (
            <div key={sim.id} className="sim-alert-row">
              <div>
                <strong>{sim.po_number}</strong> ({sim.order_number}) — +{sim.extra_delay_days} day(s) simulated
                <div className="small">{sim.recommendation_text}</div>
              </div>
              <a
                href={sim.link}
                className="btn amber"
                onClick={(e) => go(e, sim.link)}
              >
                Review plan
              </a>
            </div>
          ))}
        </div>
      )}

      <div className="dash-layout">
        {/* Main Column */}
        <div className="dash-main-col">
          <section className="card">
            <div className="section-heading">
              <h2>Needs your attention</h2>
              <span className={`badge ${(data?.needs_action?.length || 0) > 0 ? "amber" : "neutral"}`}>
                {data?.needs_action?.length ?? 0}
              </span>
            </div>
            {loading ? (
              <div className="muted small">Loading…</div>
            ) : !data?.needs_action?.length ? (
              <div className="muted small">Nothing is waiting for your approval right now.</div>
            ) : (
              <div className="dash-list">
                {data.needs_action.map((item, idx) => (
                  <div key={`${item.kind}-${idx}`} className={`dash-item ${item.severity === "high" ? "amber-mark" : ""}`}>
                    <div style={{ minWidth: 0 }}>
                      <div style={{ display: "flex", gap: "0.45rem", alignItems: "center", flexWrap: "wrap" }}>
                        <span className={`badge ${item.severity === "high" ? "amber" : "neutral"}`}>
                          {plainActionLabel(item.kind)}
                        </span>
                        <strong className="small">{item.title}</strong>
                      </div>
                      <div className="small muted" style={{ marginTop: "0.18rem" }}>{item.detail}</div>
                    </div>
                    <a
                      href={item.link}
                      className="btn ghost"
                      onClick={(e) => go(e, item.link)}
                    >
                      {item.action_label}
                    </a>
                  </div>
                ))}
              </div>
            )}
          </section>

          <section className="card">
            <div className="section-heading">
              <h2>Orders at risk</h2>
              <span className={`badge ${(data?.orders_at_risk?.length || 0) > 0 ? "amber" : "green"}`}>
                {data?.orders_at_risk?.length ?? 0}
              </span>
            </div>
            {loading ? (
              <div className="muted small">Checking schedules…</div>
            ) : !data?.orders_at_risk?.length ? (
              <div className="muted small">All open orders are currently on track.</div>
            ) : (
              <div className="dash-list">
                {data.orders_at_risk.map((ord) => (
                  <div key={ord.order_id} className={`dash-item ${ord.risk_level === "High" ? "amber-mark" : ""}`}>
                    <div style={{ minWidth: 0 }}>
                      <div style={{ display: "flex", gap: "0.45rem", alignItems: "center", flexWrap: "wrap" }}>
                        <span className={`badge risk-${ord.risk_level}`}>{ord.risk_level} risk</span>
                        <strong>{ord.order_number}</strong>
                        <span className="small muted">{ord.customer_name}</span>
                      </div>
                      <div className="small" style={{ marginTop: "0.2rem" }}>{ord.reason}</div>
                      {ord.target_date && (
                        <div className="small muted">
                          Target {ord.target_date}
                          {ord.expected_delivery_date && <> · Expected {ord.expected_delivery_date}</>}
                          {ord.buffer_days !== null && <> · {ord.buffer_days}d buffer</>}
                        </div>
                      )}
                    </div>
                    <a
                      href={ord.link}
                      className="btn ghost"
                      onClick={(e) => go(e, ord.link)}
                    >
                      {ord.has_pending_simulation ? "Review plan" : "View order"}
                    </a>
                  </div>
                ))}
              </div>
            )}
          </section>
        </div>

        {/* Quiet Right Rail (hairline-separated numbers + activity timeline) */}
        <aside className="dash-rail">
          <section className="card">
            <div className="section-heading">
              <h2>At a glance</h2>
            </div>
            <div className="metric-list">
              <a href="/orders" className="metric-row" onClick={(e) => go(e, "/orders")}>
                <div>
                  <div className="metric-label">New orders</div>
                  <div className="metric-sub">Just received</div>
                </div>
                <div className="metric-val">{cards.new_orders ?? "—"}</div>
              </a>
              <div className="metric-row">
                <div>
                  <div className="metric-label">Waiting for approval</div>
                  <div className="metric-sub">Quotes, supplier orders &amp; invoices</div>
                </div>
                <div className={`metric-val ${(cards.pending_approvals || 0) > 0 ? "amber" : ""}`}>
                  {cards.pending_approvals ?? "—"}
                </div>
              </div>
              <a href="/orders" className="metric-row" onClick={(e) => go(e, "/orders")}>
                <div>
                  <div className="metric-label">In making</div>
                  <div className="metric-sub">On the floor</div>
                </div>
                <div className="metric-val">{cards.in_production ?? "—"}</div>
              </a>
              <div className="metric-row">
                <div>
                  <div className="metric-label">At risk</div>
                  <div className="metric-sub">
                    {data ? `${cards.at_risk_high} high · ${cards.at_risk_medium} medium` : "Loading…"}
                  </div>
                </div>
                <div className={`metric-val ${(cards.at_risk || 0) > 0 ? "amber" : ""}`}>
                  {cards.at_risk ?? "—"}
                </div>
              </div>
              <a href="/inventory" className="metric-row" onClick={(e) => go(e, "/inventory")}>
                <div>
                  <div className="metric-label">Low stock</div>
                  <div className="metric-sub">
                    {data ? `${cards.out_of_stock} out of stock` : "Loading…"}
                  </div>
                </div>
                <div className={`metric-val ${(cards.low_stock || 0) + (cards.out_of_stock || 0) > 0 ? "amber" : ""}`}>
                  {cards.low_stock ?? "—"}
                </div>
              </a>
            </div>
          </section>

          <section className="card">
            <div className="section-heading">
              <h2>Recent activity</h2>
              <span className="small muted">IST</span>
            </div>
            {!data?.recent_activity?.length ? (
              <div className="muted small">No activity recorded yet.</div>
            ) : (
              <div className="dash-list">
                {data.recent_activity.slice(0, 8).map((act, idx) => (
                  <div key={idx} className="dash-item" style={{ padding: "0.6rem 0" }}>
                    <div style={{ minWidth: 0 }}>
                      <div className="small" style={{ fontWeight: 600 }}>{act.title}</div>
                      <div className="small muted">{act.detail}</div>
                    </div>
                    <span className="small muted" style={{ whiteSpace: "nowrap" }}>
                      {formatIST(act.timestamp)}
                    </span>
                  </div>
                ))}
              </div>
            )}
          </section>
        </aside>
      </div>
    </>
  );
}
