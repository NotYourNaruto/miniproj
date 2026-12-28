import React, { useEffect, useState } from "react";
import { formatIST } from "./utils/time.js";
import { movementTypeLabel, stockStatusLabel } from "./utils/labels.js";

function fmtQty(val) {
  const num = Number(val);
  if (Number.isNaN(num)) return val;
  return Number.isInteger(num) ? String(num) : num.toFixed(4).replace(/\.?0+$/, "");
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
            <strong>{isAdd ? "Add stock" : "Adjust stock"}</strong>
            <div className="small muted">{item.name} ({item.unit})</div>
          </div>
          <button className="btn ghost" onClick={onClose} type="button">Close</button>
        </div>

        <div className="fields-grid" style={{ marginBottom: "0.9rem" }}>
          <div className="field-tile">
            <div className="lbl">On hand</div>
            <strong className="tabular">{fmtQty(item.quantity_on_hand)} {item.unit}</strong>
          </div>
          <div className="field-tile">
            <div className="lbl">Reserved</div>
            <strong className="tabular">{fmtQty(item.quantity_reserved)} {item.unit}</strong>
          </div>
          <div className="field-tile">
            <div className="lbl">Available</div>
            <strong className="tabular">{fmtQty(item.quantity_available)} {item.unit}</strong>
          </div>
        </div>

        <form onSubmit={handleSubmit}>
          <div className="form-group">
            <label htmlFor="stock-qty-input">
              {isAdd ? `Quantity to add (${item.unit})` : `New on-hand quantity (${item.unit})`}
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
                  color: belowZero || belowReserved || delta < 0 ? "#B45309" : delta > 0 ? "#1B4332" : "#5F6962",
                  fontWeight: 600,
                }}
              >
                {belowZero
                  ? "Stock cannot be negative."
                  : belowReserved
                  ? `Cannot go below reserved (${fmtQty(currentReserved)} ${item.unit}).`
                  : `Change: ${delta > 0 ? "+" : ""}${fmtQty(delta)} ${item.unit} (min allowed: ${fmtQty(currentReserved)})`}
              </div>
            )}
          </div>

          <div className="form-group">
            <label htmlFor="stock-reason-input">Reason (required)</label>
            <textarea
              id="stock-reason-input"
              value={reason}
              onChange={(e) => setReason(e.target.value)}
              placeholder={isAdd ? "e.g. Local market purchase" : "e.g. Physical count correction"}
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
              placeholder="e.g. Receipt #14"
            />
          </div>

          {error && <div className="error-box" style={{ marginBottom: "0.75rem" }}>{error}</div>}

          <div style={{ display: "flex", gap: "0.5rem", justifyContent: "flex-end" }}>
            <button type="button" className="btn ghost" onClick={onClose} disabled={submitting}>Cancel</button>
            <button
              type="submit"
              className={`btn ${isAdd ? "primary" : "amber"}`}
              disabled={submitting || belowZero || belowReserved}
            >
              {submitting ? "Saving…" : isAdd ? "Add stock" : "Save adjustment"}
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
      itemName: result.item?.name || result.item?.code,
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
  const productItems = items.filter((it) => it.item_type === "product");

  function renderStockTable(rows) {
    return (
      <div className="card" style={{ overflowX: "auto", padding: "0.75rem 1rem" }}>
        <table>
          <thead>
            <tr>
              <th>Item</th>
              <th>Unit</th>
              <th>Location</th>
              <th>On hand</th>
              <th>Reserved</th>
              <th>Available</th>
              <th>Reorder at</th>
              <th>Status</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {rows.length === 0 ? (
              <tr>
                <td colSpan={9} className="empty-state">
                  {loading ? "Loading inventory…" : "No inventory items found."}
                </td>
              </tr>
            ) : (
              rows.map((it) => (
                <tr key={it.id} className={it.status !== "in_stock" ? "row-low-stock" : ""}>
                  <td>
                    <strong>{it.name}</strong>
                    {it.category_or_type && <div className="small muted">{it.category_or_type}</div>}
                  </td>
                  <td>{it.unit}</td>
                  <td className="small muted">{it.warehouse_location}</td>
                  <td className="tabular"><strong>{fmtQty(it.quantity_on_hand)}</strong></td>
                  <td className="tabular">{fmtQty(it.quantity_reserved)}</td>
                  <td className="tabular"><strong>{fmtQty(it.quantity_available)}</strong></td>
                  <td className="tabular">{fmtQty(it.reorder_level)}</td>
                  <td>
                    <span className={`badge stk-${it.status}`}>{stockStatusLabel(it.status)}</span>
                  </td>
                  <td>
                    <div style={{ display: "flex", gap: "0.35rem", flexWrap: "wrap", justifyContent: "flex-end" }}>
                      <button className="btn primary" onClick={() => setModal({ mode: "add", item: it })}>
                        Add stock
                      </button>
                      <button className="btn ghost" onClick={() => setModal({ mode: "adjust", item: it })}>
                        Adjust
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
          <p className="subtitle">Raw materials, finished products, suppliers, and full stock history.</p>
        </div>
        <button className="btn ghost" onClick={loadAll}>Refresh</button>
      </div>

      <div className="inv-metrics-bar">
        <div className="inv-metric">
          <span className="metric-label">Out of stock</span>
          <span className={`inv-metric-val ${(summary?.out_of_stock_count || 0) > 0 ? "amber" : ""}`}>
            {summary?.out_of_stock_count ?? "—"}
          </span>
        </div>
        <div className="inv-metric">
          <span className="metric-label">Low stock</span>
          <span className={`inv-metric-val ${(summary?.low_stock_count || 0) > 0 ? "amber" : ""}`}>
            {summary?.low_stock_count ?? "—"}
          </span>
        </div>
        <div className="inv-metric">
          <span className="metric-label">Raw materials</span>
          <span className="inv-metric-val">{summary?.raw_materials_count ?? "—"}</span>
        </div>
        <div className="inv-metric">
          <span className="metric-label">Finished products</span>
          <span className="inv-metric-val">{summary?.finished_boxes_count ?? "—"}</span>
        </div>
        <div className="inv-metric">
          <span className="metric-label">Suppliers</span>
          <span className="inv-metric-val">{summary?.suppliers_count ?? "—"}</span>
        </div>
      </div>

      {feedback && (
        <div className="inventory-feedback">
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: "0.75rem" }}>
            <div>
              <strong>
                Updated {feedback.itemName}: {Number(feedback.delta) > 0 ? "+" : ""}
                {fmtQty(feedback.delta)} {feedback.unit}
              </strong>
              {feedback.reservedAllocations.length > 0 && (
                <div className="small" style={{ marginTop: "0.25rem" }}>
                  <strong>Reserved for short orders:</strong>{" "}
                  {feedback.reservedAllocations
                    .map((a) => `${a.order_number} (+${fmtQty(a.reserved_added)} ${a.name || a.code})`)
                    .join(", ")}
                </div>
              )}
              {feedback.updatedPos.length > 0 && (
                <div className="small" style={{ marginTop: "0.2rem" }}>
                  <strong>Draft supplier orders updated:</strong>{" "}
                  {feedback.updatedPos
                    .map((p) => `${p.po_number} (${p.action})`)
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
            <button className="btn ghost" onClick={() => setFeedback(null)}>Dismiss</button>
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
          Raw materials <span className="tab-count">{rawItems.length}</span>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "finished_products"}
          className={`status-tab ${activeTab === "finished_products" ? "active" : ""}`}
          onClick={() => setActiveTab("finished_products")}
        >
          Finished products <span className="tab-count">{productItems.length}</span>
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

      {activeTab === "raw_materials" && renderStockTable(rawItems)}
      {activeTab === "finished_products" && renderStockTable(productItems)}

      {activeTab === "suppliers" && (
        <div className="card" style={{ overflowX: "auto", padding: "0.75rem 1rem" }}>
          <table>
            <thead>
              <tr>
                <th>Material</th>
                <th>Supplier</th>
                <th>Unit cost (INR)</th>
                <th>Lead time</th>
                <th>Min order</th>
                <th>Reliability</th>
                <th>Payment terms</th>
              </tr>
            </thead>
            <tbody>
              {suppliers.length === 0 ? (
                <tr><td colSpan={7} className="empty-state">No supplier items found.</td></tr>
              ) : (
                suppliers.map((sm) => (
                  <tr key={sm.id}>
                    <td>
                      <strong>{sm.material_name}</strong>
                      <div className="small muted">Unit: {sm.unit}</div>
                    </td>
                    <td>
                      {sm.supplier_name}{" "}
                      {sm.is_preferred && <span className="badge green">Preferred</span>}
                      <div className="small muted">{sm.supplier_city}</div>
                    </td>
                    <td className="tabular"><strong>{sm.unit_cost}</strong></td>
                    <td>{sm.lead_time_days} day(s)</td>
                    <td className="tabular">{fmtQty(sm.min_order_qty)} {sm.unit}</td>
                    <td className="tabular">{sm.reliability_score} / 5</td>
                    <td className="small">{sm.payment_terms}</td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      )}

      {activeTab === "history" && (
        <div className="card" style={{ overflowX: "auto", padding: "0.95rem 1.1rem" }}>
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "0.75rem", flexWrap: "wrap", gap: "0.5rem" }}>
            <div className="small muted">Every manual update, supplier delivery, and shipped order (IST).</div>
            <select
              value={movementFilter}
              onChange={(e) => setMovementFilter(e.target.value)}
              style={{ padding: "0.4rem 0.65rem", borderRadius: 8, border: "1px solid #E5E0D5", fontFamily: "inherit", fontSize: "0.83rem" }}
            >
              <option value="">All changes</option>
              <option value="manual_add">Added stock</option>
              <option value="manual_adjust">Stock adjustment</option>
              <option value="po_received">Supplier delivery</option>
              <option value="dispatch">Shipped order</option>
            </select>
          </div>
          <table>
            <thead>
              <tr>
                <th>Time (IST)</th>
                <th>Item</th>
                <th>Change type</th>
                <th>Amount</th>
                <th>Before → After</th>
                <th>Reason</th>
                <th>Reference</th>
              </tr>
            </thead>
            <tbody>
              {movements.length === 0 ? (
                <tr><td colSpan={7} className="empty-state">No stock changes recorded yet.</td></tr>
              ) : (
                movements.map((mv) => {
                  const delta = Number(mv.quantity_change);
                  return (
                    <tr key={mv.id}>
                      <td className="small">{formatIST(mv.created_at)} IST</td>
                      <td><strong>{mv.item_name}</strong></td>
                      <td><span className={`badge mv-${mv.movement_type}`}>{movementTypeLabel(mv.movement_type)}</span></td>
                      <td className="tabular">
                        <strong className={delta > 0 ? "delta-pos" : "delta-neg"}>
                          {delta > 0 ? "+" : ""}{fmtQty(mv.quantity_change)} {mv.unit}
                        </strong>
                      </td>
                      <td className="small tabular">{fmtQty(mv.quantity_before)} → <strong>{fmtQty(mv.quantity_after)}</strong></td>
                      <td className="small">{mv.reason}</td>
                      <td className="small">
                        {mv.po_number && <span className="badge neutral">{mv.po_number}</span>}{" "}
                        {mv.order_number && <span className="badge neutral">{mv.order_number}</span>}{" "}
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
        <StockModal modal={modal} onClose={() => setModal(null)} onSaved={handleSaved} />
      )}
    </>
  );
}
