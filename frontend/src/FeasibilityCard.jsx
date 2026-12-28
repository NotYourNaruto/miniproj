import React, { useEffect, useState } from "react";
import { formatIST } from "./utils/time.js";
import {
  feasibilityLabel,
  reasonCodeLabel,
  supplierStatusLabel,
} from "./utils/labels.js";

export default function FeasibilityCard({
  order,
  onRecheck,
  rechecking,
  onOverrideSuppliers,
  overriding,
}) {
  const f = order.feasibility;
  const sr = order.supplier_recommendation;
  const [draftOverrides, setDraftOverrides] = useState({});
  const [overrideError, setOverrideError] = useState(null);

  useEffect(() => {
    setDraftOverrides(sr?.overrides_json ? { ...sr.overrides_json } : {});
    setOverrideError(null);
  }, [order.id, sr?.id]);

  function selectSupplier(matCode, supplierId, recommendedId) {
    setDraftOverrides((prev) => {
      const next = { ...prev };
      if (supplierId === recommendedId) {
        delete next[matCode];
      } else {
        next[matCode] = supplierId;
      }
      return next;
    });
  }

  async function applyOverrides() {
    setOverrideError(null);
    try {
      await onOverrideSuppliers(order.id, draftOverrides);
    } catch (err) {
      setOverrideError(err.message);
    }
  }

  async function resetOverrides() {
    setOverrideError(null);
    try {
      await onOverrideSuppliers(order.id, {});
    } catch (err) {
      setOverrideError(err.message);
    }
  }

  const hasSavedOverrides = sr && Object.keys(sr.overrides_json || {}).length > 0;
  const draftChanged =
    JSON.stringify(draftOverrides) !== JSON.stringify(sr?.overrides_json || {});
  const hideRecheck = ["shipped", "delivered", "cancelled"].includes(order.status);

  return (
    <div className="feasibility-card">
      <div className="feasibility-header">
        <div>
          <div style={{ display: "flex", gap: "0.5rem", alignItems: "center", flexWrap: "wrap" }}>
            <strong>Stock &amp; Schedule Check</strong>
            {f ? (
              <span className={`badge feas-${f.result}`}>{feasibilityLabel(f.result)}</span>
            ) : (
              <span className="badge neutral">Not checked yet</span>
            )}
            {f?.details_json?.dates_note && (
              <span className="badge amber">{f.details_json.dates_note}</span>
            )}
          </div>
          {f && (
            <div className="small muted" style={{ marginTop: "0.2rem" }}>
              Checked: {formatIST(f.checked_at)} IST
            </div>
          )}
        </div>
        {!hideRecheck && (
          <button className="btn primary" onClick={() => onRecheck(order.id)} disabled={rechecking}>
            {rechecking ? "Checking…" : "Re-check"}
          </button>
        )}
      </div>

      {!f ? (
        <p className="muted small" style={{ margin: "0.5rem 0 0" }}>
          {hideRecheck ? (
            "No feasibility check saved for this order."
          ) : (
            <>
              No feasibility check saved for this order yet. Click <strong>Re-check</strong> to run it.
            </>
          )}
        </p>
      ) : (
        <>
          <div className="feasibility-summary">{f.summary}</div>

          {f.reasons?.length > 0 && (
            <div className="chip-row" style={{ marginBottom: "0.7rem" }}>
              {f.reasons.map((r) => (
                <span key={r} className="badge amber">{reasonCodeLabel(r)}</span>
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
                <strong style={{ color: f.details_json.is_past_due ? "#B45309" : "inherit" }}>
                  {f.details_json.due_date || "TBD"}
                </strong>
                {f.details_json.is_past_due && (
                  <div className="small" style={{ color: "#B45309", fontWeight: 600 }}>Past due</div>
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
                      <td><strong>{it.product_name}</strong></td>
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
              <div className="section-label">Raw Material Check (Recipe incl. Waste)</div>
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
                      <td><strong>{m.name}</strong></td>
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
            <div style={{ marginBottom: sr ? "0.95rem" : 0 }}>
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
                      <td>{step.product_name || step.product_sku}</td>
                      <td>#{step.sequence}</td>
                      <td>{step.machine_name}</td>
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

          {sr && (
            <div className="supplier-section">
              <div className="feasibility-header">
                <div>
                  <div style={{ display: "flex", gap: "0.45rem", alignItems: "center", flexWrap: "wrap" }}>
                    <strong>Supplier Comparison</strong>
                    <span className={`badge sup-${sr.status}`}>{supplierStatusLabel(sr.status)}</span>
                    <span className={`badge ${sr.meets_due_date ? "green" : "amber"}`}>
                      {sr.meets_due_date ? "Meets due date" : "Misses due date"}
                    </span>
                  </div>
                  <div className="small muted" style={{ marginTop: "0.2rem" }}>
                    Computed: {formatIST(sr.computed_at)} IST • Weights: cost{" "}
                    {sr.details_json?.weights?.cost}, lead {sr.details_json?.weights?.lead_time}, reliability{" "}
                    {sr.details_json?.weights?.reliability}
                  </div>
                </div>
                <div style={{ display: "flex", gap: "0.4rem", flexWrap: "wrap" }}>
                  {draftChanged && (
                    <button className="btn primary" disabled={overriding} onClick={applyOverrides}>
                      {overriding ? "Updating…" : "Apply Override"}
                    </button>
                  )}
                  {(hasSavedOverrides || Object.keys(draftOverrides).length > 0) && (
                    <button className="btn" disabled={overriding} onClick={resetOverrides}>
                      Reset to Recommended
                    </button>
                  )}
                </div>
              </div>

              {overrideError && <div className="error-box" style={{ marginBottom: "0.6rem" }}>{overrideError}</div>}

              {sr.details_json?.warnings?.length > 0 && (
                <div className="error-box" style={{ marginBottom: "0.6rem" }}>
                  {sr.details_json.warnings.map((w, i) => (
                    <div key={i}><strong>Warning:</strong> {w}</div>
                  ))}
                </div>
              )}

              {sr.details_json?.suggestion && (
                <div className="suggestion-box">{sr.details_json.suggestion}</div>
              )}

              <div className="fields-grid" style={{ marginBottom: "0.8rem" }}>
                <div className="field-tile">
                  <div className="lbl">Total Purchase Cost</div>
                  <div><strong>INR {sr.total_purchase_cost}</strong></div>
                </div>
                <div className="field-tile">
                  <div className="lbl">All Materials Arrive</div>
                  <div><strong>{sr.all_materials_arrival_date || "—"}</strong></div>
                </div>
                <div className="field-tile">
                  <div className="lbl">New Production Finish</div>
                  <div><strong>{sr.new_completion_date || "Blocked"}</strong></div>
                </div>
                <div className="field-tile">
                  <div className="lbl">New Expected Delivery</div>
                  <div>
                    <strong style={{ color: sr.meets_due_date ? "#1B4332" : "#B45309" }}>
                      {sr.new_expected_delivery_date || "Blocked"}
                    </strong>
                    {f.details_json.due_date && (
                      <div className="small muted">Due: {f.details_json.due_date}</div>
                    )}
                  </div>
                </div>
              </div>

              {sr.details_json?.materials?.map((mat) => {
                const chosenId =
                  draftOverrides[mat.code] !== undefined
                    ? draftOverrides[mat.code]
                    : mat.selected_supplier_id;
                return (
                  <div key={mat.code} style={{ marginBottom: "0.9rem" }}>
                    <div className="section-label">
                      {mat.name} (Shortage: {mat.shortage} {mat.unit})
                    </div>
                    <div className="explanation-line">{mat.explanation}</div>
                    <div style={{ overflowX: "auto" }}>
                      <table className="mini-table">
                        <thead>
                          <tr>
                            <th>Pick</th>
                            <th>Supplier</th>
                            <th>Unit Cost</th>
                            <th>MOQ</th>
                            <th>Buy Qty</th>
                            <th>Total (INR)</th>
                            <th>Lead</th>
                            <th>Arrival</th>
                            <th>Proj. Delivery</th>
                            <th>Rel.</th>
                            <th>Terms</th>
                            <th>Score</th>
                            <th>Status / Reason</th>
                          </tr>
                        </thead>
                        <tbody>
                          {mat.options.map((opt) => {
                            const rowClass = opt.is_override
                              ? "row-override"
                              : opt.is_recommended
                              ? "row-recommended"
                              : opt.is_rejected
                              ? "row-rejected"
                              : "";
                            return (
                              <tr key={opt.supplier_id} className={rowClass}>
                                <td>
                                  <input
                                    type="radio"
                                    name={`sup-${order.id}-${mat.code}`}
                                    checked={chosenId === opt.supplier_id}
                                    onChange={() =>
                                      selectSupplier(mat.code, opt.supplier_id, mat.recommended_supplier_id)
                                    }
                                    title={opt.is_rejected ? "Late supplier (will warn)" : "Select supplier"}
                                  />
                                </td>
                                <td>
                                  <strong>{opt.supplier_name}</strong>
                                  <div className="small muted">{opt.supplier_city}</div>
                                </td>
                                <td>{opt.unit_cost}</td>
                                <td>{opt.moq}</td>
                                <td>{opt.purchase_qty}</td>
                                <td><strong>{opt.total_cost}</strong></td>
                                <td>{opt.lead_time_days}d</td>
                                <td>{opt.arrival_date}</td>
                                <td>{opt.projected_delivery_date || "Blocked"}</td>
                                <td>{opt.reliability_score}/5</td>
                                <td>{opt.payment_terms}</td>
                                <td>{opt.score}</td>
                                <td>
                                  {opt.is_override && <span className="badge assumed">Override</span>}{" "}
                                  {opt.is_recommended && <span className="badge received">Recommended</span>}{" "}
                                  {opt.is_rejected ? (
                                    <span className="small" style={{ color: "#b91c1c" }}>
                                      <strong>Rejected:</strong> {opt.reject_reason}
                                    </span>
                                  ) : (
                                    !opt.is_recommended && !opt.is_override && (
                                      <span className="muted small">Eligible</span>
                                    )
                                  )}
                                </td>
                              </tr>
                            );
                          })}
                        </tbody>
                      </table>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </>
      )}
    </div>
  );
}
