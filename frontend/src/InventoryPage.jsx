import React, { useEffect, useState } from "react";
import { formatIST } from "./utils/time.js";

function fmtQty(val) {
  const num = Number(val);
  if (Number.isNaN(num)) return val;
  return Number.isInteger(num) ? String(num) : num.toFixed(4).replace(/\.?0+$/, "");
}

function stockBadgeLabel(status) {
  if (status === "out_of_stock") return "Out of stock";
  if (status === "low_stock") return "Low stock";
  return "In stock";
}

function movementLabel(type) {
  const map = {
    manual_add: "Manual Add",
    manual_adjust: "Manual Adjust",
    po_received: "PO Received",
    dispatch: "Dispatch",
  };
  return map[type] || type;
}

function StockModal({ modal, onClose, onSaved }) {
  const isAdd = modal.mode === "add";
  const item = modal.item;
  const currentOnHand = Number(item.quantity_on_hand);
  const currentReserved = Number(item.quantity_reserved);

  const [amount, setAmount] = useState(isAdd ? "" : String(fmtQty(item.quantity_on_hand)));
  const [reason, setReason] = useState("");
  const [reference, setReference] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState(null);

  const parsedAmount = amount === "" ? NaN : Number(amount);
  const delta = !isAdd && Number.isFinite(parsedAmount) ? parsedAmount - currentOnHand : NaN;
  const belowZero = !isAdd && Number.isFinite(parsedAmount) && parsedAmount < 0;
  const belowReserved = !isAdd && Number.isFinite(parsedAmount) && parsedAmount < currentReserved;

  async function handleSubmit(e) {
    e.preventDefault();
    setError(null);

    if (!reason.trim()) {
      setError("Reason is required.");
      return;
    }
    if (!Number.isFinite(parsedAmount)) {
      setError("Enter a valid number.");
      return;
    }
    if (isAdd && parsedAmount <= 0) {
      setError("Quantity to add must be greater than 0.");
      return;
    }
    if (belowZero) {
      setError("Stock cannot be negative.");
      return;
    }
    if (belowReserved) {
      setError(`Stock cannot be lower than reserved (${fmtQty(currentReserved)}).`);
      return;
    }
    if (!isAdd && delta === 0) {
      setError("New on-hand quantity must differ from current on-hand stock.");
      return;
    }

    setSubmitting(true);
    try {
      const url = isAdd ? `/api/inventory/${item.id}/add` : `/api/inventory/${item.id}/adjust`;
      const payload = isAdd
        ? { quantity: String(parsedAmount), reason: reason.trim(), reference: reference.trim() || null }
        : { new_on_hand: String(parsedAmount), reason: reason.trim(), reference: reference.trim() || null };
      const res = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(body.detail || `Request failed (${res.status})`);
      }
      await onSaved(body);
    } catch (err) {
      setError(err.message);
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal-card" onClick={(e) => e.stopPropagation()} role="dialog" aria-modal="true">
        <div className="modal-header">
          <div>
            <strong>{isAdd ? "Add Stock" : "Adjust Stock"}</strong>
            <div className="small muted">
              {item.code} — {item.name} ({item.unit})
            </div>
          </div>
          <button className="btn" onClick={onClose} type="button">Close</button>
        </div>

        <div className="fields-grid" style={{ marginBottom: "0.85rem" }}>
          <div className="field-tile">
            <div className="lbl">On Hand</div>
            <strong>{fmtQty(item.quantity_on_hand)} {item.unit}</strong>
          </div>
          <div className="field-tile">
            <div className="lbl">Reserved</div>
            <strong>{fmtQty(item.quantity_reserved)} {item.unit}</strong>
          </div>
          <div className="field-tile">
            <div className="lbl">Available</div>
            <strong>{fmtQty(item.quantity_available)} {item.unit}</strong>
          </div>
        </div>

        <form onSubmit={handleSubmit}>
          <div className="form-group">
            <label htmlFor="stock-qty-input">
              {isAdd ? `Quantity to Add (${item.unit})` : `New On-Hand Quantity (${item.unit})`}
            </label>
            <input
              id="stock-qty-input"
              type="number"
              step="any"
              min={isAdd ? "0.0001" : String(currentReserved)}
              value={amount}
              onChange={(e) => setAmount(e.target.value)}
              placeholder={isAdd ? "e.g. 500" : `Min ${fmtQty(currentReserved)}`}
              required
              autoFocus
            />
            {!isAdd && Number.isFinite(parsedAmount) && (
              <div
                className="small"
                style={{
                  marginTop: "0.25rem",
                  color: belowZero || belowReserved ? "#b91c1c" : delta > 0 ? "#047857" : delta < 0 ? "#b45309" : "#5a677a",
                  fontWeight: 600,
                }}
              >
                {belowZero
                  ? "Stock cannot be negative."
                  : belowReserved
                  ? `Cannot go below reserved (${fmtQty(currentReserved)} ${item.unit}).`
                  : `Delta: ${delta > 0 ? "+" : ""}${fmtQty(delta)} ${item.unit} (min allowed: ${fmtQty(currentReserved)})`}
              </div>
            )}
          </div>

          <div className="form-group">
            <label htmlFor="stock-reason-input">Reason (required)</label>
            <textarea
              id="stock-reason-input"
              value={reason}
              onChange={(e) => setReason(e.target.value)}
              placeholder={isAdd ? "e.g. Local market purchase, GRN-45" : "e.g. Physical count correction / damaged roll"}
              style={{ minHeight: "68px" }}
              required
            />
          </div>

          <div className="form-group">
            <label htmlFor="stock-ref-input">Reference (optional)</label>
            <input
              id="stock-ref-input"
              type="text"
              value={reference}
              onChange={(e) => setReference(e.target.value)}
              placeholder="e.g. GRN-2026-014 or Count Sheet #3"
            />
          </div>

          {error && <div className="error-box" style={{ marginBottom: "0.75rem" }}>{error}</div>}

          <div style={{ display: "flex", gap: "0.5rem", justifyContent: "flex-end" }}>
            <button type="button" className="btn" onClick={onClose} disabled={submitting}>Cancel</button>
            <button
              type="submit"
              className={`btn ${isAdd ? "primary" : "accent"}`}
              disabled={submitting || belowZero || belowReserved}
            >
              {submitting ? "Saving…" : isAdd ? "Add Stock" : "Save Adjustment"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

export default function InventoryPage({ onInventoryChanged }) {
  const [activeTab, setActiveTab] = useState("raw_materials");
  const [summary, setSummary] = useState(null);
  const [items, setItems] = useState([]);
  const [suppliers, setSuppliers] = useState([]);
  const [movements, setMovements] = useState([]);
  const [movementFilter, setMovementFilter] = useState("");
  const [modal, setModal] = useState(null);
  const [feedback, setFeedback] = useState(null);
  const [loading, setLoading] = useState(true);

  async function loadAll() {
    try {
      const [sRes, iRes, supRes, mRes] = await Promise.all([
        fetch("/api/inventory/summary"),
        fetch("/api/inventory"),
        fetch("/api/inventory/suppliers"),
        fetch(`/api/inventory/movements${movementFilter ? `?movement_type=${encodeURIComponent(movementFilter)}` : ""}`),
      ]);
      if (sRes.ok) setSummary(await sRes.json());
      if (iRes.ok) setItems(await iRes.json());
      if (supRes.ok) setSuppliers(await supRes.json());
      if (mRes.ok) setMovements(await mRes.json());
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    loadAll();
  }, [movementFilter]);

  async function handleSaved(result) {
    setModal(null);
    setFeedback({
      itemCode: result.item?.code,
      delta: result.movement?.quantity_change,
      unit: result.item?.unit,
      reservedAllocations: result.reserved_allocations || [],
      recheckedOrders: result.rechecked_orders || [],
      updatedPos: result.updated_pos || [],
      warnings: result.warnings || [],
    });
    await loadAll();
    if (onInventoryChanged) await onInventoryChanged();
  }

  const rawItems = items.filter((it) => it.item_type === "raw_material");
  const boxItems = items.filter((it) => it.item_type === "product");

  function renderStockTable(rows, codeHeader) {
    return (
      <div className="card" style={{ overflowX: "auto" }}>
        <table>
          <thead>
            <tr>
              <th>{codeHeader}</th>
              <th>Name</th>
              <th>Unit</th>
              <th>Location</th>
              <th>On Hand</th>
              <th>Reserved</th>
              <th>Available</th>
              <th>Reorder Level</th>
              <th>Status</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody>
            {rows.length === 0 ? (
              <tr>
                <td colSpan={10} className="empty-state">
                  {loading ? "Loading inventory…" : "No inventory items found."}
                </td>
              </tr>
            ) : (
              rows.map((it) => (
                <tr key={it.id} className={it.status === "out_of_stock" ? "row-rejected" : it.status === "low_stock" ? "row-low-stock" : ""}>
                  <td><strong>{it.code}</strong></td>
                  <td>
                    {it.name}
                    {it.category_or_type && <div className="small muted">{it.category_or_type}</div>}
                  </td>
                  <td>{it.unit}</td>
                  <td className="small muted">{it.warehouse_location}</td>
                  <td><strong>{fmtQty(it.quantity_on_hand)}</strong></td>
                  <td>{fmtQty(it.quantity_reserved)}</td>
                  <td><strong>{fmtQty(it.quantity_available)}</strong></td>
                  <td>{fmtQty(it.reorder_level)}</td>
                  <td>
                    <span className={`badge stk-${it.status}`}>{stockBadgeLabel(it.status)}</span>
                  </td>
                  <td>
                    <div style={{ display: "flex", gap: "0.35rem", flexWrap: "wrap" }}>
                      <button
                        className="btn primary"
                        onClick={() => setModal({ mode: "add", item: it })}
                      >
                        Add stock
                      </button>
                      <button
                        className="btn"
                        onClick={() => setModal({ mode: "adjust", item: it })}
                      >
                        Adjust stock
                      </button>
                    </div>
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    );
  }

  return (
    <>
      <div className="page-header">
        <div>
          <h1>Inventory</h1>
          <p className="subtitle">
            Raw materials, finished boxes, supplier catalog, and full stock movement history.
          </p>
        </div>
        <button className="btn" onClick={loadAll}>Refresh</button>
      </div>

      <div className="summary-grid">
        <div className="summary-card out">
          <div className="summary-label">Out of Stock</div>
          <div className="summary-value">{summary?.out_of_stock_count ?? "—"}</div>
          <div className="small muted">
            {summary
              ? `${summary.raw_materials_out_of_stock} raw • ${summary.finished_boxes_out_of_stock} boxes`
              : "Loading…"}
          </div>
        </div>
        <div className="summary-card low">
          <div className="summary-label">Low Stock</div>
          <div className="summary-value">{summary?.low_stock_count ?? "—"}</div>
          <div className="small muted">
            {summary
              ? `${summary.raw_materials_low_stock} raw • ${summary.finished_boxes_low_stock} boxes`
              : "Loading…"}
          </div>
        </div>
        <div className="summary-card">
          <div className="summary-label">Raw Materials</div>
          <div className="summary-value">{summary?.raw_materials_count ?? "—"}</div>
          <div className="small muted">Tracked in kg / liters</div>
        </div>
        <div className="summary-card">
          <div className="summary-label">Finished Boxes</div>
          <div className="summary-value">{summary?.finished_boxes_count ?? "—"}</div>
          <div className="small muted">{summary?.suppliers_count ?? "—"} active suppliers</div>
        </div>
      </div>

      {feedback && (
        <div className="inventory-feedback">
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: "0.75rem" }}>
            <div>
              <strong>
                Updated {feedback.itemCode}: {Number(feedback.delta) > 0 ? "+" : ""}
                {fmtQty(feedback.delta)} {feedback.unit}
              </strong>
              {feedback.reservedAllocations.length > 0 && (
                <div className="small" style={{ marginTop: "0.3rem" }}>
                  <strong>Reserved for short orders:</strong>{" "}
                  {feedback.reservedAllocations
                    .map((a) => `${a.order_number} (+${fmtQty(a.reserved_added)} ${a.code})`)
                    .join(", ")}
                </div>
              )}
              {feedback.recheckedOrders.length > 0 && (
                <div className="small" style={{ marginTop: "0.25rem" }}>
                  <strong>Re-checked orders:</strong>{" "}
                  {feedback.recheckedOrders
                    .map(
                      (o) =>
                        `${o.order_number} (${o.old_result || "none"} → ${o.new_result}${
                          o.pr_updated ? ", PR dates updated" : ""
                        })`
                    )
                    .join("; ")}
                </div>
              )}
              {feedback.updatedPos.length > 0 && (
                <div className="small" style={{ marginTop: "0.25rem" }}>
                  <strong>Draft POs synced:</strong>{" "}
                  {feedback.updatedPos
                    .map((p) => `${p.po_number} (${p.action}${p.new_total ? ` → INR ${p.new_total}` : ""})`)
                    .join(", ")}
                </div>
              )}
              {feedback.warnings.length > 0 && (
                <ul className="feedback-warnings">
                  {feedback.warnings.map((w, idx) => (
                    <li key={idx}>{w}</li>
                  ))}
                </ul>
              )}
            </div>
            <button className="btn" onClick={() => setFeedback(null)}>Dismiss</button>
          </div>
        </div>
      )}

      <div className="status-tabs" role="tablist" aria-label="Inventory tabs">
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "raw_materials"}
          className={`status-tab ${activeTab === "raw_materials" ? "active" : ""}`}
          onClick={() => setActiveTab("raw_materials")}
        >
          Raw Materials <span className="tab-count">{rawItems.length}</span>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "finished_boxes"}
          className={`status-tab ${activeTab === "finished_boxes" ? "active" : ""}`}
          onClick={() => setActiveTab("finished_boxes")}
        >
          Finished Boxes <span className="tab-count">{boxItems.length}</span>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "suppliers"}
          className={`status-tab ${activeTab === "suppliers" ? "active" : ""}`}
          onClick={() => setActiveTab("suppliers")}
        >
          Suppliers <span className="tab-count">{suppliers.length}</span>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "history"}
          className={`status-tab ${activeTab === "history" ? "active" : ""}`}
          onClick={() => setActiveTab("history")}
        >
          History <span className="tab-count">{movements.length}</span>
        </button>
      </div>

      {activeTab === "raw_materials" && renderStockTable(rawItems, "Code")}
      {activeTab === "finished_boxes" && renderStockTable(boxItems, "SKU")}

      {activeTab === "suppliers" && (
        <div className="card" style={{ overflowX: "auto" }}>
          <table>
            <thead>
              <tr>
                <th>Material</th>
                <th>Supplier</th>
                <th>Unit Cost (INR)</th>
                <th>Lead Time</th>
                <th>MOQ</th>
                <th>Reliability</th>
                <th>Payment Terms</th>
              </tr>
            </thead>
            <tbody>
              {suppliers.length === 0 ? (
                <tr>
                  <td colSpan={7} className="empty-state">No supplier materials found.</td>
                </tr>
              ) : (
                suppliers.map((sm) => (
                  <tr key={sm.id}>
                    <td>
                      <strong>{sm.material_code}</strong>
                      <div className="small muted">{sm.material_name} ({sm.unit})</div>
                    </td>
                    <td>
                      {sm.supplier_name}{" "}
                      {sm.is_preferred && <span className="badge received">Preferred</span>}
                      <div className="small muted">{sm.supplier_city}</div>
                    </td>
                    <td><strong>{sm.unit_cost}</strong></td>
                    <td>{sm.lead_time_days} day(s)</td>
                    <td>{fmtQty(sm.min_order_qty)} {sm.unit}</td>
                    <td>{sm.reliability_score} / 5</td>
                    <td className="small">{sm.payment_terms}</td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      )}

      {activeTab === "history" && (
        <div className="card" style={{ overflowX: "auto" }}>
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "0.75rem", flexWrap: "wrap", gap: "0.5rem" }}>
            <div className="small muted">Every manual add, adjustment, PO receipt, and dispatch (IST).</div>
            <select
              value={movementFilter}
              onChange={(e) => setMovementFilter(e.target.value)}
              style={{ padding: "0.4rem 0.6rem", borderRadius: 7, border: "1px solid #dfe4ec" }}
            >
              <option value="">All movements</option>
              <option value="manual_add">Manual Add</option>
              <option value="manual_adjust">Manual Adjust</option>
              <option value="po_received">PO Received</option>
              <option value="dispatch">Dispatch</option>
            </select>
          </div>
          <table>
            <thead>
              <tr>
                <th>Time (IST)</th>
                <th>Item</th>
                <th>Type</th>
                <th>Change</th>
                <th>Before → After</th>
                <th>Reason</th>
                <th>Reference</th>
              </tr>
            </thead>
            <tbody>
              {movements.length === 0 ? (
                <tr>
                  <td colSpan={7} className="empty-state">No stock movements recorded yet.</td>
                </tr>
              ) : (
                movements.map((mv) => {
                  const delta = Number(mv.quantity_change);
                  return (
                    <tr key={mv.id}>
                      <td className="small">{formatIST(mv.created_at)} IST</td>
                      <td>
                        <strong>{mv.item_code}</strong>
                        <div className="small muted">{mv.item_name}</div>
                      </td>
                      <td>
                        <span className={`badge mv-${mv.movement_type}`}>{movementLabel(mv.movement_type)}</span>
                      </td>
                      <td>
                        <strong className={delta > 0 ? "delta-pos" : "delta-neg"}>
                          {delta > 0 ? "+" : ""}{fmtQty(mv.quantity_change)} {mv.unit}
                        </strong>
                      </td>
                      <td className="small">
                        {fmtQty(mv.quantity_before)} → <strong>{fmtQty(mv.quantity_after)}</strong>
                      </td>
                      <td className="small">{mv.reason}</td>
                      <td className="small">
                        {mv.po_number && <span className="badge assumed">{mv.po_number}</span>}{" "}
                        {mv.order_number && <span className="badge flag">{mv.order_number}</span>}{" "}
                        {!mv.po_number && !mv.order_number && (mv.reference || <span className="muted">—</span>)}
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      )}

      {modal && (
        <StockModal
          modal={modal}
          onClose={() => setModal(null)}
          onSaved={handleSaved}
        />
      )}
    </>
  );
}
