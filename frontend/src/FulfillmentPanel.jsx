import React, { useEffect, useState } from "react";
import { formatIST } from "./utils/time.js";

export default function FulfillmentPanel({ order, onOrderChanged }) {
  const [data, setData] = useState(null);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState(null);
  const [notice, setNotice] = useState(null);
  const [previewUrl, setPreviewUrl] = useState(null);

  async function load() {
    try {
      const res = await fetch(`/api/orders/${order.id}/fulfillment`);
      if (res.ok) setData(await res.json());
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

  const canRun = order.status === "accepted";
  const canDispatch = order.status === "accepted" || order.status === "in_production";
  const canCancel = !["shipped", "delivered", "cancelled"].includes(order.status);

  return (
    <div className="quotation-card">
      <div className="feasibility-header">
        <div>
          <div style={{ display: "flex", gap: "0.45rem", alignItems: "center", flexWrap: "wrap" }}>
            <strong>Fulfillment (POs, Production &amp; Invoices)</strong>
            {data?.machine_bookings_count > 0 && (
              <span className="badge assumed">{data.machine_bookings_count} machine booking(s)</span>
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
                .map((a) => `${a.order_number} (+${a.reserved_added} ${a.code})`)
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
              <span key={r.id} className={`badge ${r.status === "active" ? "assumed" : r.status === "consumed" ? "received" : "pending"}`}>
                {r.code}: {r.quantity} ({r.status})
              </span>
            ))}
          </div>
        </div>
      )}

      {data?.production_request && (
        <div style={{ marginBottom: "0.8rem" }}>
          <div className="section-label">
            Production Request — {data.production_request.pr_number}{" "}
            <span className={`badge ${data.production_request.status === "cancelled" ? "escalated" : "received"}`}>
              {data.production_request.status}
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
                        {it.code} × {it.purchase_qty} {it.unit}
                      </div>
                    ))}
                  </td>
                  <td><strong>{po.total_amount}</strong></td>
                  <td>{po.expected_arrival_date || "—"}</td>
                  <td>
                    <span className={`badge po-${po.status}`}>{po.status.replaceAll("_", " ")}</span>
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
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {data?.invoices?.length > 0 && (
        <div style={{ overflowX: "auto" }}>
          <div className="section-label">Invoices (HSN 4819)</div>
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
                    <span className={`badge po-${inv.status}`}>{inv.status.replaceAll("_", " ")}</span>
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
