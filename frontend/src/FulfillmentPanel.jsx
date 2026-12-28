import React, { useEffect, useState } from "react";
import { formatIST } from "./utils/time.js";
import { docStatusLabel } from "./utils/labels.js";

export default function FulfillmentPanel({ order, onOrderChanged }) {
  const [data, setData] = useState(null);
  const [simData, setSimData] = useState({ simulations: [], delay_notifications: [] });
  const [delayPoId, setDelayPoId] = useState(null);
  const [delayDays, setDelayDays] = useState("4");
  const [busy, setBusy] = useState("");
  const [error, setError] = useState(null);
  const [notice, setNotice] = useState(null);
  const [previewUrl, setPreviewUrl] = useState(null);

  async function load() {
    try {
      const [fRes, sRes] = await Promise.all([
        fetch(`/api/orders/${order.id}/fulfillment`),
        fetch(`/api/orders/${order.id}/simulations`),
      ]);
      if (fRes.ok) setData(await fRes.json());
      if (sRes.ok) setSimData(await sRes.json());
    } catch {
      // Ignore transient refresh error
    }
  }

  useEffect(() => {
    load();
  }, [order.id, order.status]);

  async function callAction(label, url, method = "POST") {
    setBusy(label);
    setError(null);
    setNotice(null);
    try {
      const res = await fetch(url, { method });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(body.detail || `Action failed (${res.status})`);
      }
      setData(body.fulfillment || body);
      if (body.warnings?.length || body.reserved_allocations?.length || body.updated_pos?.length) {
        setNotice({
          warnings: body.warnings || [],
          reservedAllocations: body.reserved_allocations || [],
          updatedPos: body.updated_pos || [],
        });
      }
      if (onOrderChanged) await onOrderChanged();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy("");
    }
  }

  async function callSimAction(label, url, bodyPayload = null) {
    setBusy(label);
    setError(null);
    setNotice(null);
    try {
      const res = await fetch(url, {
        method: "POST",
        headers: bodyPayload ? { "Content-Type": "application/json" } : undefined,
        body: bodyPayload ? JSON.stringify(bodyPayload) : undefined,
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(body.detail || `Action failed (${res.status})`);
      }
      if (body.warnings?.length) {
        setNotice({
          warnings: body.warnings,
          reservedAllocations: [],
          updatedPos: [],
        });
      }
      setDelayPoId(null);
      await load();
      if (onOrderChanged) await onOrderChanged();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy("");
    }
  }

  const canRun = order.status === "accepted";
  const canDispatch = order.status === "accepted" || order.status === "in_production";
  const canCancel = !["shipped", "delivered", "cancelled"].includes(order.status);

  return (
    <div className="quotation-card">
      <div className="feasibility-header">
        <div>
          <div style={{ display: "flex", gap: "0.45rem", alignItems: "center", flexWrap: "wrap" }}>
            <strong>Suppliers, Production &amp; Invoices</strong>
            {data?.machine_bookings_count > 0 && (
              <span className="badge neutral">{data.machine_bookings_count} scheduled run(s)</span>
            )}
          </div>
          <div className="small muted" style={{ marginTop: "0.2rem" }}>
            Stock reservations, production request, supplier purchase orders, proforma &amp; tax invoices.
          </div>
        </div>
        <div style={{ display: "flex", gap: "0.4rem", flexWrap: "wrap" }}>
          {canRun && (
            <button
              className="btn primary"
              disabled={Boolean(busy)}
              onClick={() => callAction("run", `/api/orders/${order.id}/fulfillment/run`)}
            >
              {busy === "run" ? "Running…" : "Sync Fulfillment"}
            </button>
          )}
          {canDispatch && (
            <button
              className="btn accent"
              disabled={Boolean(busy)}
              onClick={() => callAction("dispatch", `/api/orders/${order.id}/dispatch`)}
            >
              {busy === "dispatch" ? "Dispatching…" : "Mark Dispatched"}
            </button>
          )}
          {canCancel && (
            <button
              className="btn danger"
              disabled={Boolean(busy)}
              onClick={() => callAction("cancel", `/api/orders/${order.id}/cancel`)}
            >
              {busy === "cancel" ? "Cancelling…" : "Cancel Order"}
            </button>
          )}
        </div>
      </div>

      {error && <div className="error-box" style={{ marginBottom: "0.6rem" }}>{error}</div>}

      {notice && (
        <div className="suggestion-box">
          {notice.reservedAllocations.length > 0 && (
            <div>
              <strong>Reserved:</strong>{" "}
              {notice.reservedAllocations
                .map((a) => `${a.order_number} (+${a.reserved_added} ${a.name || a.code})`)
                .join(", ")}
            </div>
          )}
          {notice.updatedPos.length > 0 && (
            <div>
              <strong>Draft POs updated:</strong>{" "}
              {notice.updatedPos.map((p) => `${p.po_number} (${p.action})`).join(", ")}
            </div>
          )}
          {notice.warnings.map((w, idx) => (
            <div key={idx}><strong>Warning:</strong> {w}</div>
          ))}
        </div>
      )}

      {data?.production_request?.delivery_warning && (
        <div className="suggestion-box">
          <strong>Delivery Warning:</strong> {data.production_request.delivery_warning}
        </div>
      )}

      {data?.reservations?.length > 0 && (
        <div style={{ marginBottom: "0.75rem" }}>
          <div className="section-label">Stock Reservations</div>
          <div className="chip-row">
            {data.reservations.map((r) => (
              <span key={r.id} className={`badge ${r.status === "active" ? "green" : "neutral"}`}>
                {r.name || r.code}: {r.quantity} ({docStatusLabel(r.status)})
              </span>
            ))}
          </div>
        </div>
      )}

      {data?.production_request && (
        <div style={{ marginBottom: "0.8rem" }}>
          <div className="section-label">
            Production Request — {data.production_request.pr_number}{" "}
            <span className={`badge ${data.production_request.status === "cancelled" ? "amber" : "green"}`}>
              {docStatusLabel(data.production_request.status)}
            </span>
          </div>
          <div className="small muted">
            Start: <strong>{data.production_request.start_date || "—"}</strong> • Completion:{" "}
            <strong>{data.production_request.completion_date || "Blocked"}</strong> • Expected Delivery:{" "}
            <strong>{data.production_request.expected_delivery_date || "—"}</strong>
          </div>
          {data.production_request.notes && (
            <div className="small muted" style={{ marginTop: "0.25rem" }}>
              <strong>Note:</strong> {data.production_request.notes}
            </div>
          )}
        </div>
      )}

      {data?.purchase_orders?.length > 0 && (
        <div style={{ marginBottom: "0.8rem", overflowX: "auto" }}>
          <div className="section-label">Purchase Orders (1 per Supplier)</div>
          <table className="mini-table">
            <thead>
              <tr>
                <th>PO #</th>
                <th>Supplier</th>
                <th>Items</th>
                <th>Total (INR)</th>
                <th>Arrival</th>
                <th>Status</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody>
              {data.purchase_orders.map((po) => (
                <tr key={po.id} className={po.status === "cancellation_needed" ? "row-short" : ""}>
                  <td><strong>{po.po_number}</strong></td>
                  <td>
                    {po.supplier_name}
                    <div className="small muted">{po.supplier_email}</div>
                  </td>
                  <td>
                    {po.items_json.map((it) => (
                      <div key={it.code} className="small">
                        {it.name} × {it.purchase_qty} {it.unit}
                      </div>
                    ))}
                  </td>
                  <td><strong>{po.total_amount}</strong></td>
                  <td>{po.expected_arrival_date || "—"}</td>
                  <td>
                    <span className={`badge po-${po.status}`}>{docStatusLabel(po.status)}</span>
                    {po.sent_at && <div className="small muted">{formatIST(po.sent_at)} IST</div>}
                    {po.send_error && <div className="small" style={{ color: "#b91c1c" }}>{po.send_error}</div>}
                    {po.notes && <div className="small muted">{po.notes}</div>}
                  </td>
                  <td>
                    <div style={{ display: "flex", gap: "0.3rem", flexWrap: "wrap" }}>
                      <button
                        className="btn"
                        onClick={() =>
                          setPreviewUrl(
                            previewUrl === `/api/purchase-orders/${po.id}/pdf`
                              ? null
                              : `/api/purchase-orders/${po.id}/pdf`
                          )
                        }
                      >
                        Preview PDF
                      </button>
                      {(po.status === "draft" || po.status === "send_failed") && (
                        <button
                          className="btn primary"
                          disabled={Boolean(busy)}
                          onClick={() => callAction(`po-${po.id}`, `/api/purchase-orders/${po.id}/approve`)}
                        >
                          {busy === `po-${po.id}`
                            ? "Sending…"
                            : po.status === "send_failed"
                            ? "Retry Send"
                            : "Approve & Send"}
                        </button>
                      )}
                      {["sent", "simulated", "draft"].includes(po.status) && (
                        <button
                          className="btn accent"
                          disabled={Boolean(busy)}
                          onClick={() => callAction(`rcv-${po.id}`, `/api/purchase-orders/${po.id}/receive`)}
                        >
                          {busy === `rcv-${po.id}` ? "Adding…" : "Mark material received"}
                        </button>
                      )}
                      {["draft", "sent", "simulated", "send_failed"].includes(po.status) && (
                        <button
                          className="btn"
                          disabled={Boolean(busy)}
                          onClick={() => setDelayPoId(delayPoId === po.id ? null : po.id)}
                        >
                          Simulate supplier delay
                        </button>
                      )}
                    </div>
                    {delayPoId === po.id && (
                      <div className="delay-inline-form">
                        <label className="small muted">Extra delay (days):</label>
                        <input
                          type="number"
                          min="1"
                          max="180"
                          value={delayDays}
                          onChange={(e) => setDelayDays(e.target.value)}
                          style={{ width: "68px", padding: "0.28rem 0.45rem", borderRadius: 6, border: "1px solid #cbd5e1" }}
                        />
                        <button
                          className="btn primary"
                          disabled={Boolean(busy)}
                          onClick={() =>
                            callSimAction(`sim-${po.id}`, `/api/purchase-orders/${po.id}/simulate-delay`, {
                              extra_delay_days: Math.max(1, parseInt(delayDays, 10) || 1),
                            })
                          }
                        >
                          {busy === `sim-${po.id}` ? "Simulating…" : "Run simulation"}
                        </button>
                      </div>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {data?.invoices?.length > 0 && (
        <div style={{ overflowX: "auto" }}>
          <div className="section-label">Invoices</div>
          <table className="mini-table">
            <thead>
              <tr>
                <th>Invoice #</th>
                <th>Type</th>
                <th>Total (INR)</th>
                <th>Advance (50%)</th>
                <th>Balance</th>
                <th>Due Now</th>
                <th>Status</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody>
              {data.invoices.map((inv) => (
                <tr key={inv.id}>
                  <td><strong>{inv.invoice_number}</strong></td>
                  <td><span className="badge flag">{inv.invoice_type}</span></td>
                  <td><strong>{inv.total_amount}</strong></td>
                  <td>{inv.advance_amount}</td>
                  <td>{inv.balance_amount}</td>
                  <td><strong>{inv.amount_due_now}</strong></td>
                  <td>
                    <span className={`badge po-${inv.status}`}>{docStatusLabel(inv.status)}</span>
                    {inv.send_error && <div className="small" style={{ color: "#b91c1c" }}>{inv.send_error}</div>}
                  </td>
                  <td>
                    <div style={{ display: "flex", gap: "0.3rem", flexWrap: "wrap" }}>
                      <button
                        className="btn"
                        onClick={() =>
                          setPreviewUrl(
                            previewUrl === `/api/invoices/${inv.id}/pdf`
                              ? null
                              : `/api/invoices/${inv.id}/pdf`
                          )
                        }
                      >
                        Preview PDF
                      </button>
                      {["draft", "issued", "send_failed"].includes(inv.status) && (
                        <button
                          className="btn primary"
                          disabled={Boolean(busy)}
                          onClick={() => callAction(`inv-${inv.id}`, `/api/invoices/${inv.id}/approve`)}
                        >
                          {busy === `inv-${inv.id}`
                            ? "Sending…"
                            : inv.status === "send_failed"
                            ? "Retry Send"
                            : "Approve & Send"}
                        </button>
                      )}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {simData.simulations?.length > 0 && (
        <div style={{ marginTop: "0.85rem" }}>
          <div className="section-label">Supplier Delay Simulations</div>
          {simData.simulations.map((sim) => {
            const oldP = sim.old_plan || {};
            const newP = sim.new_plan || {};
            const costDiff = Number(newP.cost_diff || 0);
            const delDiff = Number(newP.delivery_diff_days || 0);
            return (
              <div key={sim.id} className={`sim-card sim-${sim.status}`}>
                <div className="feasibility-header" style={{ marginBottom: "0.45rem" }}>
                  <div style={{ display: "flex", gap: "0.4rem", alignItems: "center", flexWrap: "wrap" }}>
                    <strong>{sim.po_number} (+{sim.extra_delay_days} day delay)</strong>
                    <span className={`badge ${sim.status === "applied" ? "received" : sim.status === "preview" ? "risk-Medium" : "pending"}`}>
                      {sim.status}
                    </span>
                  </div>
                  <div style={{ display: "flex", gap: "0.35rem", flexWrap: "wrap" }}>
                    {sim.status === "preview" && (
                      <button
                        className="btn primary"
                        disabled={Boolean(busy)}
                        onClick={() => callSimAction(`apply-${sim.id}`, `/api/simulations/${sim.id}/apply`)}
                      >
                        {busy === `apply-${sim.id}` ? "Applying…" : "Apply new plan"}
                      </button>
                    )}
                    {sim.status === "applied" && (
                      <button
                        className="btn danger"
                        disabled={Boolean(busy)}
                        onClick={() => callSimAction(`reset-${sim.id}`, `/api/simulations/${sim.id}/reset`)}
                      >
                        {busy === `reset-${sim.id}` ? "Resetting…" : "Reset simulation"}
                      </button>
                    )}
                  </div>
                </div>
                <div className="compare-grid">
                  <div className="compare-box">
                    <div className="lbl">Old Plan</div>
                    <div className="small">Supplier: <strong>{oldP.supplier_name}</strong></div>
                    <div className="small">Arrival: {oldP.arrival_date || "—"}</div>
                    <div className="small">Delivery: <strong>{oldP.expected_delivery_date || "—"}</strong></div>
                    <div className="small">PO Cost: INR {oldP.po_cost || "0.00"}</div>
                  </div>
                  <div className="compare-box new">
                    <div className="lbl">New Plan ({newP.strategy === "switch" ? "Switch supplier" : "Keep delayed"})</div>
                    <div className="small">Action: <strong>{newP.po_action_preview}</strong></div>
                    <div className="small">Arrival: {newP.all_materials_arrival_date || "—"}</div>
                    <div className="small">
                      Delivery: <strong>{newP.expected_delivery_date || "—"}</strong>{" "}
                      ({delDiff > 0 ? `+${delDiff}d` : `${delDiff}d`})
                    </div>
                    <div className="small">
                      PO Cost: INR {newP.po_cost || "0.00"}{" "}
                      ({costDiff > 0 ? `+INR ${costDiff.toFixed(2)}` : costDiff < 0 ? `-INR ${Math.abs(costDiff).toFixed(2)}` : "INR 0.00"})
                    </div>
                  </div>
                </div>
                <div className="explanation-line" style={{ marginTop: "0.45rem" }}>
                  <strong>Recommendation:</strong> {sim.recommendation_text}
                </div>
              </div>
            );
          })}
        </div>
      )}

      {simData.delay_notifications?.length > 0 && (
        <div style={{ marginTop: "0.8rem" }}>
          <div className="section-label">Customer Delay Notifications</div>
          {simData.delay_notifications.map((dn) => (
            <div key={dn.id} className="sim-card" style={{ marginBottom: "0.45rem" }}>
              <div className="feasibility-header">
                <div>
                  <div style={{ display: "flex", gap: "0.4rem", alignItems: "center", flexWrap: "wrap" }}>
                    <strong>{dn.subject}</strong>
                    <span className={`badge po-${dn.status}`}>{docStatusLabel(dn.status)}</span>
                  </div>
                  <div className="small muted">
                    To: {dn.recipient_email} • Quoted: {dn.quoted_delivery_date || "—"} → Revised:{" "}
                    <strong>{dn.revised_delivery_date || "—"}</strong> (+{dn.delay_days}d)
                  </div>
                  <div className="small" style={{ marginTop: "0.2rem" }}>{dn.reason}</div>
                  {dn.send_error && <div className="small" style={{ color: "#b91c1c" }}>{dn.send_error}</div>}
                </div>
                {(dn.status === "draft" || dn.status === "send_failed") && (
                  <button
                    className="btn primary"
                    disabled={Boolean(busy)}
                    onClick={() => callSimAction(`dn-${dn.id}`, `/api/delay-notifications/${dn.id}/approve`)}
                  >
                    {busy === `dn-${dn.id}` ? "Sending…" : dn.status === "send_failed" ? "Retry Send" : "Approve & Send Delay Mail"}
                  </button>
                )}
              </div>
            </div>
          ))}
        </div>
      )}

      {previewUrl && (
        <div style={{ marginTop: "0.75rem" }}>
          <div style={{ display: "flex", justifyContent: "space-between", marginBottom: "0.3rem" }}>
            <span className="small muted">Fresh PDF Preview ({previewUrl})</span>
            <button className="btn" onClick={() => setPreviewUrl(null)}>Close Preview</button>
          </div>
          <iframe
            title="Document PDF Preview"
            src={previewUrl}
            style={{ width: "100%", height: "420px", border: "1px solid #cbd5e1", borderRadius: "8px", background: "#fff" }}
          />
        </div>
      )}
    </div>
  );
}
