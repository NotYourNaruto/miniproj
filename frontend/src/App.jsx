import React, { useEffect, useState } from "react";
import { QRCodeSVG } from "qrcode.react";
import PasteEmailForm from "./PasteEmailForm.jsx";
import FeasibilityCard from "./FeasibilityCard.jsx";
import QuotationCard from "./QuotationCard.jsx";
import FulfillmentPanel from "./FulfillmentPanel.jsx";
import InventoryPage from "./InventoryPage.jsx";
import DashboardPage from "./DashboardPage.jsx";
import { formatIST } from "./utils/time.js";

const SAMPLE_ORDER_BODY = "500 pizza box, 10 din mein, Nashik delivery";
const SAMPLE_ORDER_SUBJECT = "Order: 500 Pizza Boxes";

const ORDER_STATUS_TABS = [
  { value: "all", label: "All" },
  { value: "received", label: "Received" },
  { value: "needs_clarification", label: "Needs Clarification" },
  { value: "awaiting_approval", label: "Awaiting Approval" },
  { value: "quoted", label: "Quoted" },
  { value: "accepted", label: "Accepted" },
  { value: "in_production", label: "In Production" },
  { value: "shipped", label: "Shipped" },
  { value: "delivered", label: "Delivered" },
  { value: "rejected", label: "Rejected" },
  { value: "cancelled", label: "Cancelled" },
];

const HISTORY_ELIGIBLE_STATUSES = new Set([
  "awaiting_approval",
  "quoted",
  "accepted",
  "in_production",
  "shipped",
  "delivered",
]);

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

function OrderDetailsPanel({
  order,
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
  const needsFulfillmentProbe = !order.quotation && !order.feasibility;
  const [fulfillmentCheck, setFulfillmentCheck] = useState({
    loading: needsFulfillmentProbe,
    data: null,
    failed: false,
  });

  useEffect(() => {
    if (!needsFulfillmentProbe) {
      setFulfillmentCheck({ loading: false, data: null, failed: false });
      return;
    }
    let cancelled = false;
    setFulfillmentCheck({ loading: true, data: null, failed: false });
    fetch(`/api/orders/${order.id}/fulfillment`)
      .then((res) => (res.ok ? res.json() : Promise.reject(new Error("failed"))))
      .then((data) => {
        if (!cancelled) {
          setFulfillmentCheck({ loading: false, data, failed: false });
        }
      })
      .catch(() => {
        if (!cancelled) {
          setFulfillmentCheck({ loading: false, data: null, failed: true });
        }
      });
    return () => {
      cancelled = true;
    };
  }, [order.id, order.status, needsFulfillmentProbe]);

  if (needsFulfillmentProbe && fulfillmentCheck.loading) {
    return <div className="sample-history-note muted small">Loading order details…</div>;
  }

  const isSampleHistoryOrder =
    needsFulfillmentProbe &&
    !fulfillmentCheck.failed &&
    !hasFulfillmentData(fulfillmentCheck.data) &&
    HISTORY_ELIGIBLE_STATUSES.has(order.status);

  if (isSampleHistoryOrder) {
    return (
      <div className="sample-history-note">
        <strong>Sample history order</strong>
        <div className="small muted" style={{ marginTop: "0.2rem" }}>
          {order.notes
            ? `${order.notes} No quotation, feasibility, or fulfillment records are attached.`
            : "Seeded historical record with no quotation, feasibility, or fulfillment data."}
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
      <div style={{ height: "0.8rem" }} />
      <FulfillmentPanel order={order} onOrderChanged={onOrderChanged} />
      <div style={{ height: "0.8rem" }} />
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

function StageTracker({ stage, status }) {
  const isFinalOrder = stage === "order_created" || status === "processed_order";
  const isAsked = stage === "asked_customer" || status === "needs_clarification" || status === "merged_clarification";
  const isFailed = stage === "failed" || status === "extraction_failed" || status === "reply_failed";
  const isHuman = stage === "human_review" || stage === "escalated";
  const isIgnored = stage === "ignored";

  const reachedExtract = !isIgnored && !isHuman && stage !== "received";
  const reachedMatch = ["matched", "order_created", "asked_customer", "escalated"].includes(stage);

  let finalLabel = "Order created / Asked customer";
  let finalClass = "";
  if (isFinalOrder) {
    finalLabel = "Order created";
    finalClass = "final-ok";
  } else if (isAsked) {
    finalLabel = "Asked customer";
    finalClass = "final-ask";
  } else if (isFailed) {
    finalLabel = "Failed (retryable)";
    finalClass = "final-err";
  } else if (isHuman) {
    finalLabel = stage === "escalated" ? "Escalated to human" : "Human review";
    finalClass = "final-err";
  } else if (isIgnored) {
    finalLabel = status === "ignored_auto" ? "Auto-mail skipped" : "Non-order (no reply)";
    finalClass = "";
  }

  return (
    <div className="stage-bar">
      <span className="stage-step done">Received</span>
      <span className="muted">→</span>
      <span className={`stage-step ${reachedExtract ? "done" : ""}`}>Extracting</span>
      <span className="muted">→</span>
      <span className={`stage-step ${reachedMatch ? "done" : ""}`}>Matched</span>
      <span className="muted">→</span>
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

  return (
    <article className="card">
      <div className="msg-header">
        <div>
          <div style={{ display: "flex", gap: "0.45rem", alignItems: "center", flexWrap: "wrap" }}>
            <strong>{msg.subject || "(No Subject)"}</strong>
            <span className={`badge ${msg.status}`}>{msg.status.replaceAll("_", " ")}</span>
            {msg.customer?.is_guest && <span className="badge guest">Guest</span>}
            {msg.order_number && <span className="badge assumed">{msg.order_number}</span>}
          </div>
          <div className="msg-meta" style={{ marginTop: "0.2rem" }}>
            <span>From: <strong>{msg.sender_name || msg.sender_email || "unknown"}</strong></span>
            {msg.sender_email && <span>({msg.sender_email})</span>}
            <span>• {msg.channel}</span>
            <span>• {formatIST(msg.received_at || msg.created_at)} IST</span>
            {msg.order_clarification_count > 0 && (
              <span>• Clarifications: {msg.order_clarification_count}/2</span>
            )}
          </div>
        </div>
        {canRetry && (
          <button
            className="btn danger"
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
            <div className="lbl">Intent</div>
            <div>{parsed.intent || "—"}</div>
          </div>
          <div className="field-tile">
            <div className="lbl">Due Date</div>
            <div>{parsed.due_date || msg.extracted_json?.draft_state?.due_date || <span className="muted">missing</span>}</div>
          </div>
          <div className="field-tile">
            <div className="lbl">Delivery City</div>
            <div>
              {resolvedCity || parsed.delivery_city || <span className="muted">missing</span>}{" "}
              {citySource === "assumed" && <span className="badge assumed">assumed</span>}
            </div>
          </div>
          <div className="field-tile">
            <div className="lbl">Items</div>
            {matchedItems.length > 0 ? (
              matchedItems.map((it, idx) => (
                <div key={idx} className="small">
                  <strong>{it.product_sku || it.match_status}</strong>{" "}
                  {it.product_name ? `(${it.product_name})` : it.source_description || ""} — Qty:{" "}
                  {it.quantity ?? "?"}
                </div>
              ))
            ) : parsed.items?.length > 0 ? (
              parsed.items.map((it, idx) => (
                <div key={idx} className="small">
                  {it.product_description || "unspecified"} — Qty: {it.quantity ?? "?"}
                </div>
              ))
            ) : (
              <span className="muted">—</span>
            )}
          </div>
        </div>
      )}

      {(msg.missing_fields?.length > 0 || msg.flags?.length > 0) && (
        <div className="chip-row">
          {msg.missing_fields?.map((f) => (
            <span key={`m-${f}`} className="badge missing">Missing: {f}</span>
          ))}
          {msg.flags?.map((fl) => (
            <span key={`f-${fl}`} className="badge flag">Flag: {fl}</span>
          ))}
        </div>
      )}

      {msg.error_message && <div className="error-box">Error: {msg.error_message}</div>}

      {msg.reply_body && (
        <details style={{ marginTop: "0.5rem" }}>
          <summary className="small" style={{ cursor: "pointer", fontWeight: 600, color: "#047857" }}>
            {msg.reply_sent_at ? `Sent Reply (${formatIST(msg.reply_sent_at)} IST)` : "Prepared Reply (Demo / Pending SMTP)"}: {msg.reply_subject}
          </summary>
          <div className="reply-box">{msg.reply_body}</div>
        </details>
      )}
    </article>
  );
}

export default function App() {
  const [route, setRoute] = useState(window.location.pathname || "/");
  const [messages, setMessages] = useState([]);
  const [orders, setOrders] = useState([]);
  const [statusInfo, setStatusInfo] = useState(null);
  const [statusFilter, setStatusFilter] = useState("");
  const [orderStatusFilter, setOrderStatusFilter] = useState("all");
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
    const orderParam = url.searchParams.get("order");
    const statusParam = url.searchParams.get("status");
    if (orderParam) {
      setSelectedOrderId(Number(orderParam));
    }
    if (statusParam !== null) {
      setStatusFilter(statusParam);
    }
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
      const res = await fetch(`/api/orders/${orderId}/quotation/draft`, { method: "POST" });
      if (!res.ok) {
        const data = await res.json().catch(() => ({}));
        throw new Error(data.detail || `Draft failed (${res.status})`);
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
        throw new Error(data.detail || `Approve failed (${res.status})`);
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
        throw new Error(data.detail || `Reject failed (${res.status})`);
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

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="brand">
          <span className="brand-mark">BOX AI</span>
          <span>Corrugated Box Order Fulfillment</span>
        </div>
        <nav className="nav">
          <a href="/" className={route === "/" ? "active" : ""} onClick={(e) => { e.preventDefault(); navigate("/"); }}>
            Dashboard
          </a>
          <a href="/inbox" className={route === "/inbox" ? "active" : ""} onClick={(e) => { e.preventDefault(); navigate("/inbox"); }}>
            Inbox
          </a>
          <a href="/demo" className={route === "/demo" ? "active" : ""} onClick={(e) => { e.preventDefault(); navigate("/demo"); }}>
            Live Demo (/demo)
          </a>
          <a href="/orders" className={route === "/orders" ? "active" : ""} onClick={(e) => { e.preventDefault(); navigate("/orders"); }}>
            Orders ({orders.length})
          </a>
          <a href="/inventory" className={route === "/inventory" ? "active" : ""} onClick={(e) => { e.preventDefault(); navigate("/inventory"); }}>
            Inventory
          </a>
        </nav>
        <div className="status-pills">
          {statusInfo?.demo_mode && <span className="pill warn">DEMO_MODE: ON (Guests)</span>}
          <span className={`pill ${statusInfo?.gemini_configured ? "ok" : "warn"}`}>
            Gemini: {statusInfo?.gemini_configured ? statusInfo.gemini_model : "Key missing"}
          </span>
          <span className={`pill ${statusInfo?.imap_configured ? "ok" : ""}`}>
            IMAP: {statusInfo?.imap_configured ? (statusInfo.is_polling_loop_running ? "Polling" : "Ready") : "Off"}
          </span>
        </div>
      </header>

      <main className="container">
        {route === "/" ? (
          <DashboardPage onNavigate={navigate} />
        ) : route === "/demo" ? (
          <>
            <section className="demo-hero">
              <div>
                <div className="small" style={{ textTransform: "uppercase", letterSpacing: "0.08em", color: "#94a3b8", fontWeight: 700 }}>
                  Send an order email to:
                </div>
                <div className="demo-email">{displayEmail}</div>
                <div style={{ color: "#cbd5e1", fontSize: "0.95rem" }}>
                  Scan the QR code to pre-fill: <strong>“{SAMPLE_ORDER_BODY}”</strong>
                </div>
                <div style={{ marginTop: "0.75rem", display: "flex", gap: "0.5rem", flexWrap: "wrap", justifyContent: "flex-start" }}>
                  <span className="pill ok">English • हिंदी • Hinglish</span>
                  <span className="pill">Auto-refresh: {autoRefresh ? "5s" : "Paused"}</span>
                  {statusInfo?.demo_mode && <span className="pill warn">Unknown senders accepted as Guest</span>}
                </div>
              </div>
              <div className="qr-card">
                <QRCodeSVG value={mailtoUri} size={172} />
                <div className="qr-caption">
                  {statusInfo?.order_email_address ? "Scan to send sample order" : "Preview QR (configure ORDER_ADDRESS)"}
                </div>
              </div>
            </section>

            <div className="grid-2">
              <PasteEmailForm onSubmitted={fetchAll} />
              <div>
                <div className="page-header">
                  <div>
                    <h2 style={{ margin: 0, fontSize: "1.15rem" }}>Live Incoming Feed</h2>
                    <p className="subtitle">Received → Extracting → Matched → Order created / Asked customer</p>
                  </div>
                  <div className="toolbar">
                    <button className="btn" onClick={fetchAll}>Refresh</button>
                    {statusInfo?.imap_configured && (
                      <button className="btn accent" onClick={handleManualPoll} disabled={pollingNow}>
                        {pollingNow ? "Polling…" : "Poll Now"}
                      </button>
                    )}
                    <button className="btn" onClick={() => setAutoRefresh((v) => !v)}>
                      {autoRefresh ? "Pause" : "Resume"}
                    </button>
                  </div>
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
          (() => {
            const sortedOrders = [...orders].sort((a, b) => {
              const tA = a.created_at ? new Date(a.created_at).getTime() : 0;
              const tB = b.created_at ? new Date(b.created_at).getTime() : 0;
              if (tB !== tA) return tB - tA;
              return b.id - a.id;
            });
            const statusCounts = sortedOrders.reduce((acc, ord) => {
              acc[ord.status] = (acc[ord.status] || 0) + 1;
              return acc;
            }, {});
            const filteredOrders =
              orderStatusFilter === "all"
                ? sortedOrders
                : sortedOrders.filter((ord) => ord.status === orderStatusFilter);

            return (
              <>
                <div className="page-header">
                  <div>
                    <h1>Orders</h1>
                    <p className="subtitle">Totals and unit prices are computed strictly from the catalog database.</p>
                  </div>
                  <button className="btn" onClick={fetchAll}>Refresh</button>
                </div>

                <div className="status-tabs" role="tablist" aria-label="Filter orders by status">
                  {ORDER_STATUS_TABS.map((tab) => {
                    const count =
                      tab.value === "all" ? sortedOrders.length : statusCounts[tab.value] || 0;
                    const active = orderStatusFilter === tab.value;
                    return (
                      <button
                        key={tab.value}
                        type="button"
                        role="tab"
                        aria-selected={active}
                        className={`status-tab ${active ? "active" : ""}`}
                        onClick={() => setOrderStatusFilter(tab.value)}
                      >
                        {tab.label} <span className="tab-count">{count}</span>
                      </button>
                    );
                  })}
                </div>

                <div className="card" style={{ overflowX: "auto" }}>
                  <table>
                    <thead>
                      <tr>
                        <th>Order #</th>
                        <th>Customer</th>
                        <th>Status</th>
                        <th>Feasibility</th>
                        <th>Due Date</th>
                        <th>Delivery City</th>
                        <th>Items</th>
                        <th>Total (INR)</th>
                        <th></th>
                      </tr>
                    </thead>
                    <tbody>
                      {filteredOrders.length === 0 ? (
                        <tr>
                          <td colSpan={9} className="empty-state">
                            No orders match this status.
                          </td>
                        </tr>
                      ) : (
                        filteredOrders.map((ord) => {
                          const isOpen = selectedOrderId === ord.id;
                          return (
                            <React.Fragment key={ord.id}>
                              <tr
                                style={{ cursor: "pointer", background: isOpen ? "#f8fafc" : undefined }}
                                onClick={() => setSelectedOrderId(isOpen ? null : ord.id)}
                              >
                                <td><strong>{ord.order_number}</strong></td>
                                <td>
                                  {ord.customer.name}{" "}
                                  {ord.customer.is_guest && <span className="badge guest">Guest</span>}
                                  <div className="small muted">{ord.customer.email}</div>
                                </td>
                                <td><span className={`badge ${ord.status}`}>{ord.status.replaceAll("_", " ")}</span></td>
                                <td>
                                  {ord.feasibility ? (
                                    <span className={`badge feas-${ord.feasibility.result}`}>{ord.feasibility.result}</span>
                                  ) : (
                                    <span className="muted small">—</span>
                                  )}
                                </td>
                                <td>{ord.due_date || <span className="muted">Pending</span>}</td>
                                <td>
                                  {ord.delivery_city || <span className="muted">Pending</span>}{" "}
                                  {ord.delivery_city_source === "assumed" && <span className="badge assumed">assumed</span>}
                                </td>
                                <td>
                                  {ord.items.length === 0 ? (
                                    <span className="muted small">Draft (awaiting details)</span>
                                  ) : (
                                    ord.items.map((it) => (
                                      <div key={it.id} className="small">
                                        {it.product_sku} × {it.quantity}
                                      </div>
                                    ))
                                  )}
                                </td>
                                <td><strong>{ord.total_amount}</strong></td>
                                <td>
                                  <button
                                    className="btn"
                                    onClick={(e) => {
                                      e.stopPropagation();
                                      setSelectedOrderId(isOpen ? null : ord.id);
                                    }}
                                  >
                                    {isOpen ? "Hide" : "Details"}
                                  </button>
                                </td>
                              </tr>
                              {isOpen && (
                                <tr>
                                  <td colSpan={9} style={{ background: "#f8fafc", padding: "0.85rem" }}>
                                    <OrderDetailsPanel
                                      order={ord}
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
                                  </td>
                                </tr>
                              )}
                            </React.Fragment>
                          );
                        })
                      )}
                    </tbody>
                  </table>
                </div>
              </>
            );
          })()
        ) : route === "/inventory" ? (
          <InventoryPage onInventoryChanged={fetchAll} />
        ) : (
          <>
            <div className="page-header">
              <div>
                <h1>Email Intake Inbox</h1>
                <p className="subtitle">
                  Raw mails, extracted fields, missing fields, pipeline stage, and replies. Auto-refreshes every 5s.
                </p>
              </div>
              <div className="toolbar">
                <select value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)} style={{ padding: "0.42rem 0.6rem", borderRadius: 7, border: "1px solid #dfe4ec" }}>
                  <option value="">All statuses</option>
                  <option value="processed_order">Order created</option>
                  <option value="needs_clarification">Needs clarification</option>
                  <option value="merged_clarification">Merged clarification</option>
                  <option value="needs_human_review">Needs human review</option>
                  <option value="escalated">Escalated</option>
                  <option value="ignored_non_order">Non-order</option>
                  <option value="ignored_auto">Auto-generated</option>
                  <option value="extraction_failed">Extraction failed</option>
                  <option value="reply_failed">Reply failed</option>
                </select>
                {statusInfo?.imap_configured && (
                  <button className="btn accent" onClick={handleManualPoll} disabled={pollingNow}>
                    {pollingNow ? "Polling…" : "Poll Now"}
                  </button>
                )}
                <button className="btn" onClick={fetchAll}>Refresh</button>
                <button className="btn" onClick={() => setAutoRefresh((v) => !v)}>
                  {autoRefresh ? "Pause Auto" : "Resume Auto"}
                </button>
              </div>
            </div>

            {statusInfo?.last_poll_error && (
              <div className="error-box" style={{ marginBottom: "1rem" }}>
                Last poll warning: {statusInfo.last_poll_error}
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
