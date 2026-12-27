import React from "react";

function formatIST(isoString) {
  if (!isoString) return "—";
  try {
    return new Intl.DateTimeFormat("en-IN", {
      timeZone: "Asia/Kolkata",
      dateStyle: "medium",
      timeStyle: "short",
    }).format(new Date(isoString));
  } catch {
    return isoString;
  }
}

export default function FeasibilityCard({ order, onRecheck, rechecking }) {
  const f = order.feasibility;

  return (
    <div className="feasibility-card">
      <div className="feasibility-header">
        <div>
          <div style={{ display: "flex", gap: "0.5rem", alignItems: "center", flexWrap: "wrap" }}>
            <strong>Feasibility Check</strong>
            {f ? (
              <span className={`badge feas-${f.result}`}>{f.result}</span>
            ) : (
              <span className="badge pending">Not checked yet</span>
            )}
            {f?.details_json?.dates_note && (
              <span className="badge flag">{f.details_json.dates_note}</span>
            )}
          </div>
          {f && (
            <div className="small muted" style={{ marginTop: "0.2rem" }}>
              Checked: {formatIST(f.checked_at)} IST
            </div>
          )}
        </div>
        <button className="btn primary" onClick={() => onRecheck(order.id)} disabled={rechecking}>
          {rechecking ? "Checking…" : "Re-check"}
        </button>
      </div>

      {!f ? (
        <p className="muted small" style={{ margin: "0.5rem 0 0" }}>
          No feasibility check saved for this order yet. Click <strong>Re-check</strong> to run it.
        </p>
      ) : (
        <>
          <div className="feasibility-summary">{f.summary}</div>

          {f.reasons?.length > 0 && (
            <div className="chip-row" style={{ marginBottom: "0.7rem" }}>
              {f.reasons.map((r) => (
                <span key={r} className="badge missing">{r}</span>
              ))}
            </div>
          )}

          <div className="fields-grid" style={{ marginBottom: "0.8rem" }}>
            <div className="field-tile">
              <div className="lbl">Stock Used / To Produce</div>
              <div>
                <strong>{f.details_json.total_stock_used}</strong> from stock •{" "}
                <strong>{f.details_json.total_to_produce}</strong> to produce
              </div>
            </div>
            <div className="field-tile">
              <div className="lbl">
                Earliest Production Done{" "}
                {f.details_json.dates_note && <span className="muted">(if material avail.)</span>}
              </div>
              <div>
                <strong>{f.details_json.earliest_completion_date || "Blocked"}</strong>
              </div>
            </div>
            <div className="field-tile">
              <div className="lbl">
                Expected Delivery{" "}
                {f.details_json.dates_note && <span className="muted">(if material avail.)</span>}
              </div>
              <div>
                <strong>{f.details_json.expected_delivery_date || "Blocked"}</strong>
                <div className="small muted">
                  +{f.details_json.transit_days}d transit to {f.details_json.delivery_city || "unknown"}
                  {f.details_json.transit_source === "default" ? " (default)" : ""}
                </div>
              </div>
            </div>
            <div className="field-tile">
              <div className="lbl">Customer Due Date</div>
              <div>
                <strong style={{ color: f.details_json.is_past_due ? "#b91c1c" : "inherit" }}>
                  {f.details_json.due_date || "TBD"}
                </strong>
                {f.details_json.is_past_due && (
                  <div className="small" style={{ color: "#b91c1c", fontWeight: 600 }}>Past due</div>
                )}
              </div>
            </div>
          </div>

          {f.details_json.items?.length > 0 && (
            <div style={{ marginBottom: "0.8rem" }}>
              <div className="section-label">Finished Goods Allocation (Read-Only Check)</div>
              <table className="mini-table">
                <thead>
                  <tr>
                    <th>Product</th>
                    <th>Ordered</th>
                    <th>Available (On Hand − Reserved)</th>
                    <th>Stock Used</th>
                    <th>Qty to Produce</th>
                  </tr>
                </thead>
                <tbody>
                  {f.details_json.items.map((it) => (
                    <tr key={it.product_id}>
                      <td><strong>{it.product_sku}</strong> — {it.product_name}</td>
                      <td>{it.ordered_qty}</td>
                      <td>{it.finished_available} <span className="muted small">({it.finished_on_hand} − {it.finished_reserved})</span></td>
                      <td>{it.stock_used}</td>
                      <td><strong>{it.qty_to_produce}</strong></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          {f.details_json.materials?.length > 0 && (
            <div style={{ marginBottom: "0.8rem" }}>
              <div className="section-label">Raw Material Check (BOM incl. Waste)</div>
              <table className="mini-table">
                <thead>
                  <tr>
                    <th>Material</th>
                    <th>Unit</th>
                    <th>Waste %</th>
                    <th>Needed</th>
                    <th>Available</th>
                    <th>Short</th>
                  </tr>
                </thead>
                <tbody>
                  {f.details_json.materials.map((m) => (
                    <tr key={m.code} className={m.is_short ? "row-short" : ""}>
                      <td><strong>{m.code}</strong> — {m.name}</td>
                      <td>{m.unit}</td>
                      <td>{m.waste_pct}%</td>
                      <td>{m.needed}</td>
                      <td>{m.available}</td>
                      <td>
                        {m.is_short ? (
                          <strong style={{ color: "#b91c1c" }}>{m.short}</strong>
                        ) : (
                          <span className="muted">0</span>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          {f.details_json.timeline?.length > 0 && (
            <div>
              <div className="section-label">
                Production Timeline{" "}
                {f.details_json.dates_note && (
                  <span className="badge flag" style={{ marginLeft: "0.35rem" }}>
                    {f.details_json.dates_note}
                  </span>
                )}
              </div>
              <table className="mini-table">
                <thead>
                  <tr>
                    <th>Product</th>
                    <th>Step</th>
                    <th>Machine</th>
                    <th>Status</th>
                    <th>Setup</th>
                    <th>Units</th>
                    <th>Dates</th>
                  </tr>
                </thead>
                <tbody>
                  {f.details_json.timeline.map((step, idx) => (
                    <tr key={idx} className={step.blocked_reason ? "row-short" : ""}>
                      <td>{step.product_sku}</td>
                      <td>#{step.sequence}</td>
                      <td>{step.machine_code} ({step.machine_name})</td>
                      <td>
                        <span className={`badge ${step.machine_status === "operational" ? "received" : "escalated"}`}>
                          {step.machine_status}
                        </span>
                      </td>
                      <td>{step.setup_time_minutes} min</td>
                      <td>{step.units}</td>
                      <td>
                        {step.blocked_reason ? (
                          <span style={{ color: "#b91c1c", fontWeight: 600 }}>{step.blocked_reason}</span>
                        ) : (
                          <span>{step.start_date} → {step.end_date}</span>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}
    </div>
  );
}
