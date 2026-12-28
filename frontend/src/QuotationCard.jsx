import React, { useState } from "react";
import { formatIST } from "./utils/time.js";

export default function QuotationCard({
  order,
  onGenerateDraft,
  onApprove,
  onReject,
  busyAction,
}) {
  const q = order.quotation;
  const [showInlinePdf, setShowInlinePdf] = useState(false);
  const [actionError, setActionError] = useState(null);

  async function run(fn) {
    setActionError(null);
    try {
      await fn();
    } catch (err) {
      setActionError(err.message);
    }
  }

  const canDraft = !q && order.items?.length > 0 && order.status === "received";
  const canApproveOrReject = q && (q.status === "draft" || q.status === "send_failed");
  const isBusy = Boolean(busyAction);

  return (
    <div className="quotation-card">
      <div className="feasibility-header">
        <div>
          <div style={{ display: "flex", gap: "0.45rem", alignItems: "center", flexWrap: "wrap" }}>
            <strong>Quotation &amp; Approval</strong>
            {q ? (
              <>
                <span className="badge assumed">{q.quotation_number}</span>
                <span className={`badge qtn-${q.status}`}>{q.status.replaceAll("_", " ")}</span>
                <span className="badge flag">HSN {q.hsn_code}</span>
              </>
            ) : (
              <span className="badge pending">No draft yet</span>
            )}
          </div>
          {q && (
            <div className="small muted" style={{ marginTop: "0.2rem" }}>
              Valid until: <strong>{q.valid_until}</strong>
              {q.sent_at && <> • Sent: {formatIST(q.sent_at)} IST</>}
              {q.customer_responded_at && (
                <> • Customer replied: {formatIST(q.customer_responded_at)} IST</>
              )}
            </div>
          )}
        </div>

        <div style={{ display: "flex", gap: "0.4rem", flexWrap: "wrap" }}>
          {canDraft && (
            <button
              className="btn primary"
              disabled={isBusy}
              onClick={() => run(() => onGenerateDraft(order.id))}
            >
              {busyAction === "draft" ? "Generating…" : "Generate Draft Quotation"}
            </button>
          )}
          {q && (
            <>
              <a
                className="btn"
                href={`/api/quotations/${q.id}/pdf`}
                target="_blank"
                rel="noreferrer"
                style={{ textDecoration: "none", display: "inline-flex", alignItems: "center" }}
              >
                Open PDF
              </a>
              <button className="btn" onClick={() => setShowInlinePdf((v) => !v)}>
                {showInlinePdf ? "Hide Preview" : "Preview PDF"}
              </button>
            </>
          )}
          {canApproveOrReject && (
            <>
              <button
                className="btn accent"
                disabled={isBusy}
                onClick={() => run(() => onApprove(q.id))}
              >
                {busyAction === "approve"
                  ? "Sending…"
                  : q.status === "send_failed"
                  ? "Retry Send"
                  : "Approve & Send"}
              </button>
              <button
                className="btn danger"
                disabled={isBusy}
                onClick={() => run(() => onReject(q.id))}
              >
                {busyAction === "reject" ? "Rejecting…" : "Reject"}
              </button>
            </>
          )}
        </div>
      </div>

      {actionError && <div className="error-box" style={{ marginBottom: "0.6rem" }}>{actionError}</div>}
      {q?.send_error && <div className="error-box" style={{ marginBottom: "0.6rem" }}>Send failed: {q.send_error}</div>}
      {q?.delivery_date_note && (
        <div className="suggestion-box">{q.delivery_date_note}</div>
      )}
      {q?.customer_response_note && (
        <div className={q.status === "accepted" ? "status-note" : "feasibility-summary"} style={{ marginBottom: "0.6rem" }}>
          {q.customer_response_note}
        </div>
      )}

      {q && (
        <>
          <div className="fields-grid" style={{ marginBottom: "0.7rem" }}>
            <div className="field-tile">
              <div className="lbl">Subtotal</div>
              <div><strong>INR {q.subtotal}</strong></div>
            </div>
            <div className="field-tile">
              <div className="lbl">GST ({q.gst_rate}% • HSN {q.hsn_code})</div>
              <div><strong>INR {q.gst_amount}</strong></div>
            </div>
            <div className="field-tile">
              <div className="lbl">Grand Total</div>
              <div><strong>INR {q.total_amount}</strong></div>
            </div>
            <div className="field-tile">
              <div className="lbl">Quoted Delivery Date</div>
              <div>
                <strong>{q.quoted_delivery_date || "TBD"}</strong>
                {q.requested_due_date && (
                  <div className="small muted">Requested: {q.requested_due_date}</div>
                )}
              </div>
            </div>
          </div>

          <div className="small muted" style={{ marginBottom: showInlinePdf ? "0.65rem" : 0 }}>
            <strong>Terms:</strong> {q.terms}
          </div>

          {showInlinePdf && (
            <iframe
              title={`PDF Preview ${q.quotation_number}`}
              src={`/api/quotations/${q.id}/pdf?v=${encodeURIComponent(
                `${q.feasibility_check_id ?? 0}-${q.supplier_recommendation_id ?? 0}-${q.total_amount}-${q.quoted_delivery_date ?? ""}`
              )}`}
              style={{
                width: "100%",
                height: "460px",
                border: "1px solid #cbd5e1",
                borderRadius: "8px",
                background: "#fff",
              }}
            />
          )}
        </>
      )}
    </div>
  );
}
