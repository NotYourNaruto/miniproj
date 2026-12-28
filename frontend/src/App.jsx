import React, { useEffect, useState } from "react";
import { QRCodeSVG } from "qrcode.react";
import PasteEmailForm from "./PasteEmailForm.jsx";
import FeasibilityCard from "./FeasibilityCard.jsx";
import QuotationCard from "./QuotationCard.jsx";
import FulfillmentPanel from "./FulfillmentPanel.jsx";
import InventoryPage from "./InventoryPage.jsx";
import DashboardPage from "./DashboardPage.jsx";
import { formatIST } from "./utils/time.js";
import {
  ORDER_PROGRESS_STEPS,
  feasibilityLabel,
  feasibilityTone,
  getOrderNextAction,
  getOrderProgress,
  messageStatusLabel,
  orderStatusLabel,
  orderStatusTone,
} from "./utils/labels.js";

const SAMPLE_ORDER_BODY = "200 shampoo aur 100 neem soap, 10 din mein, Nashik delivery";
const SAMPLE_ORDER_SUBJECT = "Order: Herbal Shampoo & Neem Soap";

const ORDER_FILTER_TABS = [
  { value: "all", label: "All" },
  { value: "needs_action", label: "Needs action" },
  { value: "making", label: "Making" },
  { value: "shipped", label: "Shipped" },
  { value: "closed", label: "Closed" },
];

const HISTORY_ELIGIBLE_STATUSES = new Set([
  "awaiting_approval",
  "quoted",
  "accepted",
  "in_production",
  "shipped",
  "delivered",
]);

function bucketForOrder(order) {
  if (["needs_clarification", "received", "awaiting_approval"].includes(order.status)) {
    return "needs_action";
  }
  if (["accepted", "in_production"].includes(order.status)) {
    return "making";
  }
  if (["shipped", "delivered"].includes(order.status)) {
    return "shipped";
  }
  return "closed";
}

function hasFulfillmentData(fulfillment) {
  if (!fulfillment) return false;
  return (
    (fulfillment.machine_bookings_count || 0) > 0 ||
    (fulfillment.reservations?.length || 0) > 0 ||
    Boolean(fulfillment.production_request) ||
    (fulfillment.purchase_orders?.length || 0) > 0 ||
    (fulfillment.invoices?.length || 0) > 0
  );
}

function StageTracker({ stage, status }) {
  const isFinalOrder = stage === "order_created" || status === "processed_order";
  const isAsked = stage === "asked_customer" || status === "needs_clarification" || status === "merged_clarification";
  const isFailed = stage === "failed" || status === "extraction_failed" || status === "reply_failed";
  const isHuman = stage === "human_review" || stage === "escalated";
  const isIgnored = stage === "ignored";

  const reachedExtract = !isIgnored && !isHuman && stage !== "received";
  const reachedMatch = ["matched", "order_created", "asked_customer", "escalated"].includes(stage);

  let finalLabel = "Pending";
  let finalClass = "";
  if (isFinalOrder) {
    finalLabel = "Order created";
    finalClass = "final-ok";
  } else if (isAsked) {
    finalLabel = "Asked customer";
    finalClass = "final-ask";
  } else if (isFailed) {
    finalLabel = "Needs retry";
    finalClass = "final-err";
  } else if (isHuman) {
    finalLabel = "Needs your review";
    finalClass = "final-err";
  } else if (isIgnored) {
    finalLabel = status === "ignored_auto" ? "Automated mail skipped" : "Not an order";
    finalClass = "";
  }

  return (
    <div className="stage-bar">
      <span className="stage-step done">Received</span>
      <span className="muted small">·</span>
      <span className={`stage-step ${reachedExtract ? "done" : ""}`}>Reading</span>
      <span className="muted small">·</span>
      <span className={`stage-step ${reachedMatch ? "done" : ""}`}>Matched</span>
      <span className="muted small">·</span>
      <span className={`stage-step ${finalClass}`}>{finalLabel}</span>
    </div>
  );
}

function MessageCard({ msg, onRetry, retryingId }) {
  const parsed = msg.extracted_json?.parsed;
  const matchedItems = msg.extracted_json?.matched_items || [];
  const resolvedCity = msg.extracted_json?.delivery_city_resolved;
  const citySource = msg.extracted_json?.delivery_city_source;
  const canRetry = msg.status === "extraction_failed" || msg.status === "reply_failed";
  const badgeTone = ["processed_order", "quotation_accepted"].includes(msg.status)
    ? "green"
    : ["ignored_non_order", "ignored_auto"].includes(msg.status)
    ? "neutral"
    : "amber";

  return (
    <article className="card">
      <div className="msg-header">
        <div>
          <div style={{ display: "flex", gap: "0.45rem", alignItems: "center", flexWrap: "wrap" }}>
            <strong>{msg.subject || "(No Subject)"}</strong>
            <span className={`badge ${badgeTone}`}>{messageStatusLabel(msg.status)}</span>
            {msg.customer?.is_guest && <span className="badge guest">Guest</span>}
            {msg.order_number && <span className="badge neutral">{msg.order_number}</span>}
          </div>
          <div className="msg-meta" style={{ marginTop: "0.2rem" }}>
            <span>From: <strong>{msg.sender_name || msg.sender_email || "unknown"}</strong></span>
            {msg.sender_email && <span>({msg.sender_email})</span>}
            <span>· {formatIST(msg.received_at || msg.created_at)} IST</span>
            {msg.order_clarification_count > 0 && (
              <span>· Follow-ups sent: {msg.order_clarification_count}/2</span>
            )}
          </div>
        </div>
        {canRetry && (
          <button
            className="btn amber"
            disabled={retryingId === msg.id}
            onClick={() => onRetry(msg.id)}
          >
            {retryingId === msg.id ? "Retrying…" : "Retry"}
          </button>
        )}
      </div>

      <StageTracker stage={msg.stage} status={msg.status} />

      <div className="raw-box">{msg.raw_text}</div>

      {parsed && (
        <div className="fields-grid">
          <div className="field-tile">
            <div className="lbl">Requested Date</div>
            <div>{parsed.due_date || msg.extracted_json?.draft_state?.due_date || <span className="muted">Not provided</span>}</div>
          </div>
          <div className="field-tile">
            <div className="lbl">Delivery City</div>
            <div>
              {resolvedCity || parsed.delivery_city || <span className="muted">Not provided</span>}{" "}
              {citySource === "assumed" && <span className="badge neutral">assumed</span>}
            </div>
          </div>
          <div className="field-tile">
            <div className="lbl">Items</div>
            {matchedItems.length > 0 ? (
              matchedItems.map((it, idx) => (
                <div key={idx} className="small">
                  <strong>{it.product_name || it.source_description || "Unspecified"}</strong> — Qty:{" "}
                  {it.quantity ?? "needed"}
                </div>
              ))
            ) : parsed.items?.length > 0 ? (
              parsed.items.map((it, idx) => (
                <div key={idx} className="small">
                  {it.product_description || "Unspecified"} — Qty: {it.quantity ?? "needed"}
                </div>
              ))
            ) : (
              <span className="muted">—</span>
            )}
          </div>
        </div>
      )}

      {(msg.missing_fields?.length > 0 || msg.flags?.length > 0) && (
        <div className="chip-row" style={{ marginTop: "0.6rem" }}>
          {msg.missing_fields?.map((mf) => (
            <span key={mf} className="badge amber">Missing: {mf.replaceAll("_", " ").replaceAll(".", " ")}</span>
          ))}
          {msg.flags?.map((fl) => (
            <span key={fl} className="badge neutral">{fl.replaceAll("_", " ")}</span>
          ))}
        </div>
      )}

      {msg.error_message && <div className="error-box">{msg.error_message}</div>}

      {msg.reply_body && (
        <details style={{ marginTop: "0.6rem" }}>
          <summary className="small" style={{ cursor: "pointer", fontWeight: 600, color: "#1B4332" }}>
            {msg.reply_sent_at ? `Reply sent (${formatIST(msg.reply_sent_at)} IST)` : "Prepared reply"}: {msg.reply_subject}
          </summary>
          <div className="reply-box">{msg.reply_body}</div>
        </details>
      )}
    </article>
  );
}

function ProgressLine({ index, attention, note }) {
  return (
    <div className="progress-wrap">
      <div className="progress-track">
        {ORDER_PROGRESS_STEPS.map((step, i) => {
          let dotCls = "step-dot";
          if (i < index) dotCls += " done";
          else if (i === index) dotCls += attention ? " attention" : " current";
          return (
            <React.Fragment key={step}>
              <span className={dotCls} title={step} />
              {i < ORDER_PROGRESS_STEPS.length - 1 && (
                <span className={`step-line ${i < index ? "done" : ""}`} />
              )}
            </React.Fragment>
          );
        })}
      </div>
      <div className="progress-labels">
        {ORDER_PROGRESS_STEPS.map((step, i) => {
          let cls = "";
          if (i < index) cls = "is-done";
          else if (i === index) cls = attention ? "is-attention" : "is-current";
          return (
            <span key={step} className={cls}>
              {step}
            </span>
          );
        })}
      </div>
      {note && <p className="progress-note">{note}</p>}
    </div>
  );
}

function OrderDetailsPanel({
  order,
  fulfillment,
  loadingFulfillment,
  onGenerateDraft,
  onApproveQuotation,
  onRejectQuotation,
  busyAction,
  onOrderChanged,
  onRecheck,
  rechecking,
  onOverrideSuppliers,
  overriding,
}) {
  const needsProbe = !order.quotation && !order.feasibility;
  if (needsProbe && loadingFulfillment) {
    return <div className="sample-history-note muted small">Loading order details…</div>;
  }

  const isSampleHistoryOrder =
    needsProbe &&
    !hasFulfillmentData(fulfillment) &&
    HISTORY_ELIGIBLE_STATUSES.has(order.status);

  if (isSampleHistoryOrder) {
    return (
      <div className="sample-history-note">
        <strong>Historical order</strong>
        <div className="small muted" style={{ marginTop: "0.2rem" }}>
          {order.notes || "No quote, stock check, or supplier documents are attached."}
        </div>
      </div>
    );
  }

  return (
    <>
      <QuotationCard
        order={order}
        onGenerateDraft={onGenerateDraft}
        onApprove={(qid) => onApproveQuotation(order.id, qid)}
        onReject={(qid) => onRejectQuotation(order.id, qid)}
        busyAction={busyAction}
      />
      <FulfillmentPanel order={order} onOrderChanged={onOrderChanged} />
      <FeasibilityCard
        order={order}
        onRecheck={onRecheck}
        rechecking={rechecking}
        onOverrideSuppliers={onOverrideSuppliers}
        overriding={overriding}
      />
    </>
  );
}

function OrderRow({
  order,
  isOpen,
  onToggle,
  onGenerateDraft,
  onApproveQuotation,
  onRejectQuotation,
  busyAction,
  onOrderChanged,
  onRecheck,
  rechecking,
  onOverrideSuppliers,
  overriding,
}) {
  const [fulfillment, setFulfillment] = useState(null);
  const [loadingFul, setLoadingFul] = useState(false);

  useEffect(() => {
    if (!isOpen && !["accepted", "shipped", "delivered"].includes(order.status)) return;
    let cancelled = false;
    setLoadingFul(true);
    fetch(`/api/orders/${order.id}/fulfillment`)
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (!cancelled) setFulfillment(data);
      })
      .catch(() => {})
      .finally(() => {
        if (!cancelled) setLoadingFul(false);
      });
    return () => {
      cancelled = true;
    };
  }, [order.id, order.status, isOpen]);

  const progress = getOrderProgress(order, fulfillment);
  const next = getOrderNextAction(order, fulfillment);

  const primaryBadgeText = order.feasibility && ["MATERIAL_SHORTAGE", "CAPACITY_SHORTAGE"].includes(order.feasibility.result) && !["shipped", "delivered", "cancelled", "rejected"].includes(order.status)
    ? feasibilityLabel(order.feasibility.result)
    : orderStatusLabel(order.status);

  const primaryBadgeTone = order.feasibility && ["MATERIAL_SHORTAGE", "CAPACITY_SHORTAGE"].includes(order.feasibility.result) && !["shipped", "delivered", "cancelled", "rejected"].includes(order.status)
    ? feasibilityTone(order.feasibility.result)
    : orderStatusTone(order.status);

  async function runNextAction() {
    if (next.action === "expand") {
      onToggle();
      return;
    }
    if (next.action === "draft_quote") {
      await onGenerateDraft(order.id);
      return;
    }
    if (next.action === "approve_quote" && next.id) {
      await onApproveQuotation(order.id, next.id);
      return;
    }
    if (next.action === "dispatch") {
      onToggle();
    }
  }

  const itemsText = order.items.length
    ? order.items.map((it) => `${it.product_name} × ${it.quantity}`).join(", ")
    : "Items pending confirmation";

  const dueText = order.due_date ? `Due ${order.due_date}` : "Date needed";

  return (
    <article className="order-strip">
      <div className="order-strip-main">
        <div>
          <div className="order-id-row">
            <span className="order-num">{order.order_number}</span>
            <span className={`badge ${primaryBadgeTone}`}>{primaryBadgeText}</span>
            {order.customer.is_guest && <span className="badge guest">Guest</span>}
          </div>
          <div className="order-customer">{order.customer.name}</div>
          <div className="order-items-line">{itemsText}</div>
          <div className="order-meta-line">
            {order.delivery_city || "City needed"}
            {order.delivery_city_source === "assumed" ? " (assumed)" : ""} · {dueText}
          </div>
        </div>

        <ProgressLine
          index={progress.index}
          attention={progress.attention}
          note={progress.plainNote}
        />

        <div className="order-action-col">
          <div className="order-total">
            {order.items.length > 0 ? `INR ${order.total_amount}` : "Pending quote"}
          </div>
          <div className="order-action-btns">
            <button
              className={`btn ${next.tone === "amber" ? "amber" : next.tone === "primary" ? "primary" : "ghost"}`}
              disabled={Boolean(busyAction)}
              onClick={runNextAction}
            >
              {busyAction ? "Working…" : next.label}
            </button>
            <button className="btn ghost" onClick={onToggle}>
              {isOpen ? "Hide" : "Details"}
            </button>
          </div>
        </div>
      </div>

      {isOpen && (
        <div className="order-drawer">
          <OrderDetailsPanel
            order={order}
            fulfillment={fulfillment}
            loadingFulfillment={loadingFul}
            onGenerateDraft={onGenerateDraft}
            onApproveQuotation={onApproveQuotation}
            onRejectQuotation={onRejectQuotation}
            busyAction={busyAction}
            onOrderChanged={onOrderChanged}
            onRecheck={onRecheck}
            rechecking={rechecking}
            onOverrideSuppliers={onOverrideSuppliers}
            overriding={overriding}
          />
        </div>
      )}
    </article>
  );
}

export default function App() {
  const [route, setRoute] = useState(window.location.pathname || "/");
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  const [messages, setMessages] = useState([]);
  const [orders, setOrders] = useState([]);
  const [statusInfo, setStatusInfo] = useState(null);
  const [statusFilter, setStatusFilter] = useState("");
  const [orderTab, setOrderTab] = useState("all");
  const [autoRefresh, setAutoRefresh] = useState(true);
  const [retryingId, setRetryingId] = useState(null);
  const [pollingNow, setPollingNow] = useState(false);
  const [selectedOrderId, setSelectedOrderId] = useState(null);
  const [recheckingId, setRecheckingId] = useState(null);
  const [overridingId, setOverridingId] = useState(null);
  const [qtnBusy, setQtnBusy] = useState({});

  function navigate(path) {
    window.history.pushState({}, "", path);
    const url = new URL(path, window.location.origin);
    setRoute(url.pathname || "/");
    setMobileMenuOpen(false);
    const orderParam = url.searchParams.get("order");
    const statusParam = url.searchParams.get("status");
    if (orderParam) setSelectedOrderId(Number(orderParam));
    if (statusParam !== null) setStatusFilter(statusParam);
  }

  useEffect(() => {
    const syncFromUrl = () => {
      const url = new URL(window.location.href);
      setRoute(url.pathname || "/");
      const orderParam = url.searchParams.get("order");
      const statusParam = url.searchParams.get("status");
      if (orderParam) setSelectedOrderId(Number(orderParam));
      if (statusParam !== null) setStatusFilter(statusParam);
    };
    syncFromUrl();
    window.addEventListener("popstate", syncFromUrl);
    return () => window.removeEventListener("popstate", syncFromUrl);
  }, []);

  async function fetchAll() {
    try {
      const [sRes, mRes, oRes] = await Promise.all([
        fetch("/api/inbox/status"),
        fetch(`/api/inbox${statusFilter ? `?status=${encodeURIComponent(statusFilter)}` : ""}`),
        fetch("/api/orders"),
      ]);
      if (sRes.ok) setStatusInfo(await sRes.json());
      if (mRes.ok) setMessages(await mRes.json());
      if (oRes.ok) setOrders(await oRes.json());
    } catch {
      // Keep previous data on transient refresh errors
    }
  }

  useEffect(() => {
    fetchAll();
  }, [statusFilter, route]);

  useEffect(() => {
    if (!autoRefresh) return;
    const timer = setInterval(fetchAll, 5000);
    return () => clearInterval(timer);
  }, [autoRefresh, statusFilter]);

  async function handleRetry(messageId) {
    setRetryingId(messageId);
    try {
      await fetch(`/api/inbox/${messageId}/retry`, { method: "POST" });
      await fetchAll();
    } finally {
      setRetryingId(null);
    }
  }

  async function handleManualPoll() {
    setPollingNow(true);
    try {
      await fetch("/api/inbox/poll", { method: "POST" });
      await fetchAll();
    } finally {
      setPollingNow(false);
    }
  }

  async function handleRecheck(orderId) {
    setRecheckingId(orderId);
    try {
      await fetch(`/api/orders/${orderId}/feasibility/check`, { method: "POST" });
      await fetchAll();
    } finally {
      setRecheckingId(null);
    }
  }

  async function handleOverrideSuppliers(orderId, overrides) {
    setOverridingId(orderId);
    try {
      const res = await fetch(`/api/orders/${orderId}/suppliers/override`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ overrides }),
      });
      if (!res.ok) {
        const data = await res.json().catch(() => ({}));
        throw new Error(data.detail || `Override failed (${res.status})`);
      }
      await fetchAll();
    } finally {
      setOverridingId(null);
    }
  }

  async function handleGenerateDraft(orderId) {
    setQtnBusy((prev) => ({ ...prev, [orderId]: "draft" }));
    try {
      const res = await fetch(`/api/orders/${orderId}/quotations/draft`, { method: "POST" });
      if (!res.ok) {
        const data = await res.json().catch(() => ({}));
        throw new Error(data.detail || `Could not create quote (${res.status})`);
      }
      await fetchAll();
    } finally {
      setQtnBusy((prev) => ({ ...prev, [orderId]: null }));
    }
  }

  async function handleApproveQuotation(orderId, quotationId) {
    setQtnBusy((prev) => ({ ...prev, [orderId]: "approve" }));
    try {
      const res = await fetch(`/api/quotations/${quotationId}/approve`, { method: "POST" });
      if (!res.ok) {
        const data = await res.json().catch(() => ({}));
        throw new Error(data.detail || `Could not send quote (${res.status})`);
      }
      await fetchAll();
    } finally {
      setQtnBusy((prev) => ({ ...prev, [orderId]: null }));
    }
  }

  async function handleRejectQuotation(orderId, quotationId) {
    setQtnBusy((prev) => ({ ...prev, [orderId]: "reject" }));
    try {
      const res = await fetch(`/api/quotations/${quotationId}/reject`, { method: "POST" });
      if (!res.ok) {
        const data = await res.json().catch(() => ({}));
        throw new Error(data.detail || `Could not decline quote (${res.status})`);
      }
      await fetchAll();
    } finally {
      setQtnBusy((prev) => ({ ...prev, [orderId]: null }));
    }
  }

  const displayEmail = statusInfo?.order_email_address || "Set ORDER_ADDRESS in .env";
  const mailtoUri = statusInfo?.order_email_address
    ? `mailto:${statusInfo.order_email_address}?subject=${encodeURIComponent(SAMPLE_ORDER_SUBJECT)}&body=${encodeURIComponent(SAMPLE_ORDER_BODY)}`
    : `mailto:orders@example.com?subject=${encodeURIComponent(SAMPLE_ORDER_SUBJECT)}&body=${encodeURIComponent(SAMPLE_ORDER_BODY)}`;

  const navLinks = (
    <nav className="nav">
      <a href="/" className={route === "/" ? "active" : ""} onClick={(e) => { e.preventDefault(); navigate("/"); }}>
        <span>Overview</span>
      </a>
      <a href="/inbox" className={route === "/inbox" ? "active" : ""} onClick={(e) => { e.preventDefault(); navigate("/inbox"); }}>
        <span>Inbox</span>
        {messages.length > 0 && <span className="nav-count">{messages.length}</span>}
      </a>
      <a href="/orders" className={route === "/orders" ? "active" : ""} onClick={(e) => { e.preventDefault(); navigate("/orders"); }}>
        <span>Orders</span>
        <span className="nav-count">{orders.length}</span>
      </a>
      <a href="/inventory" className={route === "/inventory" ? "active" : ""} onClick={(e) => { e.preventDefault(); navigate("/inventory"); }}>
        <span>Inventory</span>
      </a>
      <a href="/demo" className={route === "/demo" ? "active" : ""} onClick={(e) => { e.preventDefault(); navigate("/demo"); }}>
        <span>Live Demo</span>
      </a>
    </nav>
  );

  const sidebarFooter = (
    <div className="sidebar-footer">
      <div className="status-line">
        <span className={`status-dot ${statusInfo?.imap_configured ? "" : "amber"}`} />
        <span>{statusInfo?.imap_configured ? "Email polling active" : "Email polling off"}</span>
      </div>
      {statusInfo?.demo_mode && <div style={{ color: "#90AB9D" }}>Guest demo mode on</div>}
    </div>
  );

  const sortedOrders = [...orders].sort((a, b) => {
    const tA = a.created_at ? new Date(a.created_at).getTime() : 0;
    const tB = b.created_at ? new Date(b.created_at).getTime() : 0;
    if (tB !== tA) return tB - tA;
    return b.id - a.id;
  });

  const bucketCounts = sortedOrders.reduce((acc, ord) => {
    const b = bucketForOrder(ord);
    acc[b] = (acc[b] || 0) + 1;
    return acc;
  }, {});

  const filteredOrders =
    orderTab === "all" ? sortedOrders : sortedOrders.filter((ord) => bucketForOrder(ord) === orderTab);

  return (
    <div className="app-shell">
      {/* Mobile Top Bar */}
      <header className="mobile-topbar">
        <div style={{ display: "flex", alignItems: "center", gap: "0.6rem" }}>
          <span className="brand-mark" style={{ width: 28, height: 28, fontSize: "0.7rem" }}>GL</span>
          <span style={{ fontWeight: 600, fontSize: "0.9rem" }}>GreenLeaf Wellness</span>
        </div>
        <button className="mobile-menu-btn" onClick={() => setMobileMenuOpen(true)}>Menu</button>
      </header>

      {/* Mobile Drawer */}
      {mobileMenuOpen && (
        <div className="mobile-drawer-backdrop" onClick={() => setMobileMenuOpen(false)}>
          <aside className="mobile-drawer" onClick={(e) => e.stopPropagation()}>
            <div>
              <div className="brand" style={{ justifyContent: "space-between" }}>
                <div style={{ display: "flex", alignItems: "center", gap: "0.65rem" }}>
                  <span className="brand-mark">GL</span>
                  <div>
                    <div className="brand-name">GreenLeaf Wellness</div>
                    <div className="brand-sub">Operations</div>
                  </div>
                </div>
                <button
                  onClick={() => setMobileMenuOpen(false)}
                  style={{ background: "none", border: "none", color: "#C7D7CE", cursor: "pointer", fontSize: "0.8rem" }}
                >
                  Close
                </button>
              </div>
              {navLinks}
            </div>
            {sidebarFooter}
          </aside>
        </div>
      )}

      {/* Desktop Left Sidebar */}
      <aside className="sidebar">
        <div>
          <div className="brand">
            <span className="brand-mark">GL</span>
            <div>
              <div className="brand-name">GreenLeaf Wellness</div>
              <div className="brand-sub">Operations</div>
            </div>
          </div>
          {navLinks}
        </div>
        {sidebarFooter}
      </aside>

      <main className="container">
        {route === "/" ? (
          <DashboardPage onNavigate={navigate} />
        ) : route === "/demo" ? (
          <>
            <div className="page-header">
              <div>
                <h1>Live Demo</h1>
                <p className="subtitle">Scan the code or send an email to watch an order flow through live.</p>
              </div>
              <div className="toolbar">
                {statusInfo?.imap_configured && (
                  <button className="btn primary" onClick={handleManualPoll} disabled={pollingNow}>
                    {pollingNow ? "Checking…" : "Check mail now"}
                  </button>
                )}
                <button className="btn ghost" onClick={() => setAutoRefresh((v) => !v)}>
                  {autoRefresh ? "Pause updates" : "Resume updates"}
                </button>
              </div>
            </div>

            <section className="demo-hero">
              <div>
                <div className="section-label">Send an order email to</div>
                <div className="demo-email">{displayEmail}</div>
                <p className="subtitle">
                  Sample message: <strong>“{SAMPLE_ORDER_BODY}”</strong>
                </p>
                <div className="chip-row" style={{ marginTop: "0.85rem" }}>
                  <span className="badge green">English, Hindi &amp; Hinglish</span>
                  <span className="badge neutral">{autoRefresh ? "Auto-refresh every 5s" : "Paused"}</span>
                  {statusInfo?.demo_mode && <span className="badge neutral">Guest senders accepted</span>}
                </div>
              </div>
              <div className="qr-card">
                <QRCodeSVG value={mailtoUri} size={164} fgColor="#1B4332" bgColor="#FBFAF7" />
                <div className="qr-caption">
                  {statusInfo?.order_email_address ? "Scan to send sample order" : "Set order email address"}
                </div>
              </div>
            </section>

            <div className="grid-2">
              <PasteEmailForm onSubmitted={fetchAll} />
              <div>
                <div className="section-heading">
                  <h2>Recent incoming mail</h2>
                  <button className="btn ghost" onClick={fetchAll}>Refresh</button>
                </div>
                <div className="message-list">
                  {messages.length === 0 ? (
                    <div className="card empty-state">Waiting for incoming emails…</div>
                  ) : (
                    messages.map((msg) => (
                      <MessageCard key={msg.id} msg={msg} onRetry={handleRetry} retryingId={retryingId} />
                    ))
                  )}
                </div>
              </div>
            </div>
          </>
        ) : route === "/orders" ? (
          <>
            <div className="page-header">
              <div>
                <h1>Orders</h1>
                <p className="subtitle">Each order shows where it stands and the single next step to move it forward.</p>
              </div>
              <button className="btn ghost" onClick={fetchAll}>Refresh</button>
            </div>

            <div className="status-tabs" role="tablist" aria-label="Filter orders">
              {ORDER_FILTER_TABS.map((tab) => {
                const count = tab.value === "all" ? sortedOrders.length : bucketCounts[tab.value] || 0;
                const active = orderTab === tab.value;
                return (
                  <button
                    key={tab.value}
                    type="button"
                    role="tab"
                    aria-selected={active}
                    className={`status-tab ${active ? "active" : ""}`}
                    onClick={() => setOrderTab(tab.value)}
                  >
                    {tab.label} <span className="tab-count">{count}</span>
                  </button>
                );
              })}
            </div>

            <div className="orders-stack">
              {filteredOrders.length === 0 ? (
                <div className="card empty-state">No orders in this view yet.</div>
              ) : (
                filteredOrders.map((ord) => (
                  <OrderRow
                    key={ord.id}
                    order={ord}
                    isOpen={selectedOrderId === ord.id}
                    onToggle={() => setSelectedOrderId(selectedOrderId === ord.id ? null : ord.id)}
                    onGenerateDraft={handleGenerateDraft}
                    onApproveQuotation={handleApproveQuotation}
                    onRejectQuotation={handleRejectQuotation}
                    busyAction={qtnBusy[ord.id] || null}
                    onOrderChanged={fetchAll}
                    onRecheck={handleRecheck}
                    rechecking={recheckingId === ord.id}
                    onOverrideSuppliers={handleOverrideSuppliers}
                    overriding={overridingId === ord.id}
                  />
                ))
              )}
            </div>
          </>
        ) : route === "/inventory" ? (
          <InventoryPage onInventoryChanged={fetchAll} />
        ) : (
          <>
            <div className="page-header">
              <div>
                <h1>Inbox</h1>
                <p className="subtitle">Incoming customer emails, read details, and replies sent automatically.</p>
              </div>
              <div className="toolbar">
                <select
                  value={statusFilter}
                  onChange={(e) => setStatusFilter(e.target.value)}
                  style={{ padding: "0.45rem 0.65rem", borderRadius: 8, border: "1px solid #E5E0D5", background: "#FFFFFF", fontFamily: "inherit", fontSize: "0.84rem" }}
                >
                  <option value="">All messages</option>
                  <option value="processed_order">Order created</option>
                  <option value="needs_clarification">Waiting for details</option>
                  <option value="merged_clarification">Reply added</option>
                  <option value="needs_human_review">Needs your review</option>
                  <option value="escalated">Needs your help</option>
                  <option value="ignored_non_order">Not an order</option>
                  <option value="ignored_auto">Automated mail</option>
                  <option value="extraction_failed">Could not read mail</option>
                  <option value="reply_failed">Reply failed</option>
                </select>
                {statusInfo?.imap_configured && (
                  <button className="btn primary" onClick={handleManualPoll} disabled={pollingNow}>
                    {pollingNow ? "Checking…" : "Check mail"}
                  </button>
                )}
                <button className="btn ghost" onClick={fetchAll}>Refresh</button>
                <button className="btn ghost" onClick={() => setAutoRefresh((v) => !v)}>
                  {autoRefresh ? "Pause" : "Resume"}
                </button>
              </div>
            </div>

            {statusInfo?.last_poll_error && (
              <div className="error-box" style={{ marginBottom: "1rem" }}>
                Mail check warning: {statusInfo.last_poll_error}
              </div>
            )}

            <div className="grid-2">
              <PasteEmailForm onSubmitted={fetchAll} />
              <div className="message-list">
                {messages.length === 0 ? (
                  <div className="card empty-state">No messages match this filter.</div>
                ) : (
                  messages.map((msg) => (
                    <MessageCard key={msg.id} msg={msg} onRetry={handleRetry} retryingId={retryingId} />
                  ))
                )}
              </div>
            </div>
          </>
        )}
      </main>
    </div>
  );
}
