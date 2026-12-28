import React, { useEffect, useState } from "react";
import { formatIST } from "./utils/time.js";

export default function DashboardPage({ onNavigate }) {
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  async function loadDashboard() {
    try {
      const res = await fetch("/api/dashboard");
      if (!res.ok) throw new Error(`Dashboard request failed (${res.status})`);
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
          <h1>Operations Dashboard</h1>
          <p className="subtitle">
            Orders, approvals, delivery risk, inventory health, and live disruption alerts.
          </p>
        </div>
        <button className="btn" onClick={loadDashboard}>Refresh</button>
      </div>

      {error && <div className="error-box" style={{ marginBottom: "1rem" }}>{error}</div>}

      {data?.active_simulations?.length > 0 && (
        <div className="sim-alert-banner">
          <div style={{ fontWeight: 700, marginBottom: "0.35rem" }}>
            Pending Simulated Delay Alert ({data.active_simulations.length})
          </div>
          {data.active_simulations.map((sim) => (
            <div key={sim.id} className="sim-alert-row">
              <div>
                <strong>{sim.po_number}</strong> ({sim.order_number}) — +{sim.extra_delay_days} day(s) simulated
                <div className="small">{sim.recommendation_text}</div>
              </div>
              <a
                href={sim.link}
                className="btn accent"
                style={{ textDecoration: "none", whiteSpace: "nowrap" }}
                onClick={(e) => go(e, sim.link)}
              >
                Review plan
              </a>
            </div>
          ))}
        </div>
      )}

      <div className="summary-grid summary-grid-5">
        <a href="/orders" className="summary-card card-link" onClick={(e) => go(e, "/orders")}>
          <div className="summary-label">New Orders</div>
          <div className="summary-value">{cards.new_orders ?? "—"}</div>
          <div className="small muted">Status: received</div>
        </a>
        <div className="summary-card low">
          <div className="summary-label">Pending Approvals</div>
          <div className="summary-value">{cards.pending_approvals ?? "—"}</div>
          <div className="small muted">Quotes, POs, invoices, delay mails</div>
        </div>
        <a href="/orders" className="summary-card card-link" onClick={(e) => go(e, "/orders")}>
          <div className="summary-label">In Production</div>
          <div className="summary-value">{cards.in_production ?? "—"}</div>
          <div className="small muted">Active shop-floor orders</div>
        </a>
        <div className={`summary-card ${(cards.at_risk_high || 0) > 0 ? "out" : "low"}`}>
          <div className="summary-label">At Risk</div>
          <div className="summary-value">{cards.at_risk ?? "—"}</div>
          <div className="small muted">
            {data ? `${cards.at_risk_high} High • ${cards.at_risk_medium} Medium` : "Loading…"}
          </div>
        </div>
        <a href="/inventory" className="summary-card card-link low" onClick={(e) => go(e, "/inventory")}>
          <div className="summary-label">Low Stock</div>
          <div className="summary-value">{cards.low_stock ?? "—"}</div>
          <div className="small muted">
            {data ? `${cards.out_of_stock} out of stock` : "Loading…"}
          </div>
        </a>
      </div>

      <div className="dash-grid">
        <section className="card">
          <div className="section-heading">
            <h2>Needs Your Action</h2>
            <span className="badge assumed">{data?.needs_action?.length ?? 0}</span>
          </div>
          {loading ? (
            <div className="muted small">Loading actions…</div>
          ) : !data?.needs_action?.length ? (
            <div className="muted small">Nothing pending your approval right now.</div>
          ) : (
            <div className="dash-list">
              {data.needs_action.map((item, idx) => (
                <div key={`${item.kind}-${idx}`} className="dash-item">
                  <div>
                    <div style={{ display: "flex", gap: "0.4rem", alignItems: "center", flexWrap: "wrap" }}>
                      <span className={`badge ${item.severity === "high" ? "risk-High" : "risk-Medium"}`}>
                        {item.kind.replaceAll("_", " ")}
                      </span>
                      <strong className="small">{item.title}</strong>
                    </div>
                    <div className="small muted" style={{ marginTop: "0.18rem" }}>{item.detail}</div>
                  </div>
                  <a
                    href={item.link}
                    className="btn"
                    style={{ textDecoration: "none", whiteSpace: "nowrap" }}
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
            <h2>Orders at Risk</h2>
            <span className="badge risk-High">{data?.orders_at_risk?.length ?? 0}</span>
          </div>
          {loading ? (
            <div className="muted small">Evaluating delivery risks…</div>
          ) : !data?.orders_at_risk?.length ? (
            <div className="muted small">All open orders are currently low risk.</div>
          ) : (
            <div className="dash-list">
              {data.orders_at_risk.map((ord) => (
                <div key={ord.order_id} className="dash-item">
                  <div>
                    <div style={{ display: "flex", gap: "0.45rem", alignItems: "center", flexWrap: "wrap" }}>
                      <span className={`badge risk-${ord.risk_level}`}>{ord.risk_level} Risk</span>
                      <strong>{ord.order_number}</strong>
                      <span className="small muted">{ord.customer_name}</span>
                    </div>
                    <div className="small" style={{ marginTop: "0.2rem" }}>{ord.reason}</div>
                    {ord.target_date && (
                      <div className="small muted">
                        Target: {ord.target_date}
                        {ord.expected_delivery_date && <> • Expected: {ord.expected_delivery_date}</>}
                        {ord.buffer_days !== null && <> • Buffer: {ord.buffer_days}d</>}
                      </div>
                    )}
                  </div>
                  <a
                    href={ord.link}
                    className="btn"
                    style={{ textDecoration: "none", whiteSpace: "nowrap" }}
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

      <section className="card" style={{ marginTop: "1rem" }}>
        <div className="section-heading">
          <h2>Recent Activity</h2>
          <span className="small muted">Latest updates (IST)</span>
        </div>
        {!data?.recent_activity?.length ? (
          <div className="muted small">No recent activity yet.</div>
        ) : (
          <div className="dash-list">
            {data.recent_activity.map((act, idx) => (
              <div key={idx} className="dash-item">
                <div>
                  <strong className="small">{act.title}</strong>
                  <div className="small muted">{act.detail}</div>
                </div>
                <div style={{ display: "flex", gap: "0.6rem", alignItems: "center", whiteSpace: "nowrap" }}>
                  <span className="small muted">{formatIST(act.timestamp)} IST</span>
                  {act.link && (
                    <a
                      href={act.link}
                      className="small"
                      onClick={(e) => go(e, act.link)}
                    >
                      Open
                    </a>
                  )}
                </div>
              </div>
            ))}
          </div>
        )}
      </section>
    </>
  );
}
