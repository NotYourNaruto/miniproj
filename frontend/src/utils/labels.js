// Plain-word labels for every status, feasibility result, and supplier code.
// Internal codes remain in API payloads and database rows; users only see plain words.

export function feasibilityLabel(code) {
  const map = {
    FROM_STOCK: "Ready in stock",
    CAN_PRODUCE: "Ready to make",
    MATERIAL_SHORTAGE: "Need to buy material",
    CAPACITY_SHORTAGE: "Schedule delay",
  };
  return map[code] || "Not checked yet";
}

export function feasibilityTone(code) {
  if (code === "MATERIAL_SHORTAGE" || code === "CAPACITY_SHORTAGE") return "amber";
  if (code === "FROM_STOCK" || code === "CAN_PRODUCE") return "green";
  return "neutral";
}

export function orderStatusLabel(status) {
  const map = {
    received: "Received",
    needs_clarification: "Waiting for details",
    awaiting_approval: "Quote to approve",
    quoted: "Quote sent",
    accepted: "Confirmed",
    in_production: "Making",
    shipped: "Shipped",
    delivered: "Delivered",
    rejected: "Declined",
    cancelled: "Cancelled",
  };
  return map[status] || status.replaceAll("_", " ");
}

export function orderStatusTone(status) {
  if (["needs_clarification", "awaiting_approval", "rejected"].includes(status)) return "amber";
  if (["accepted", "in_production", "shipped", "delivered", "received"].includes(status)) return "green";
  return "neutral";
}

export function supplierStatusLabel(status) {
  const map = {
    RECOMMENDED: "Best supplier selected",
    OVERRIDDEN: "Custom supplier chosen",
    NO_SUPPLIER_IN_TIME: "No supplier in time",
  };
  return map[status] || status.replaceAll("_", " ");
}

export function messageStatusLabel(status) {
  const map = {
    processed_order: "Order created",
    needs_clarification: "Waiting for details",
    merged_clarification: "Reply added",
    needs_human_review: "Needs your review",
    escalated: "Needs your help",
    ignored_non_order: "Not an order",
    ignored_auto: "Automated mail",
    extraction_failed: "Could not read mail",
    reply_failed: "Reply failed",
    quotation_accepted: "Quote confirmed",
    quotation_rejected: "Quote declined",
    pending: "Received",
  };
  return map[status] || status.replaceAll("_", " ");
}

export function docStatusLabel(status) {
  const map = {
    draft: "Draft",
    sending: "Sending",
    sent: "Sent",
    simulated: "Demo preview",
    send_failed: "Email failed",
    issued: "Ready to send",
    received: "Received",
    cancellation_needed: "Needs cancellation",
    cancelled: "Cancelled",
    accepted: "Confirmed",
    rejected: "Declined",
    needs_human_review: "Needs your review",
    pending: "Scheduled",
    in_production: "Making",
    completed: "Made",
    active: "Reserved",
    released: "Released",
    consumed: "Used",
  };
  return map[status] || status.replaceAll("_", " ");
}

export function docStatusTone(status) {
  if (["send_failed", "cancellation_needed", "needs_human_review", "rejected", "cancelled"].includes(status)) {
    return "amber";
  }
  if (["sent", "received", "accepted", "completed", "consumed", "issued"].includes(status)) {
    return "green";
  }
  return "neutral";
}

export function stockStatusLabel(status) {
  const map = {
    out_of_stock: "Out of stock",
    low_stock: "Low stock",
    in_stock: "In stock",
  };
  return map[status] || status;
}

export function movementTypeLabel(type) {
  const map = {
    manual_add: "Added stock",
    manual_adjust: "Stock adjustment",
    po_received: "Supplier delivery",
    dispatch: "Shipped order",
  };
  return map[type] || type;
}

export function reasonCodeLabel(reason) {
  const map = {
    MATERIAL_SHORTAGE: "Need to buy material",
    CAPACITY_SHORTAGE: "Schedule delay",
    machine_offline: "Machine unavailable",
    capacity_full: "Machine schedule full",
    schedule_exceeds_due_date: "Finishes after due date",
    transit_time_exceeds_due_date: "Delivery takes longer than due date",
    due_date_in_past: "Due date has passed",
    missing_routing: "Production steps missing",
  };
  return map[reason] || reason.replaceAll("_", " ");
}

// Compute 5-step progress index (0..4) and attention flag for an order row
export const ORDER_PROGRESS_STEPS = ["Received", "Quoted", "Confirmed", "Made", "Shipped"];

export function getOrderProgress(order, fulfillment) {
  const s = order.status;
  const feas = order.feasibility?.result;
  const needsMaterial = feas === "MATERIAL_SHORTAGE";
  const hasCancelNeededPo = fulfillment?.purchase_orders?.some((p) => p.status === "cancellation_needed");
  const hasDraftPo = fulfillment?.purchase_orders?.some((p) => p.status === "draft" || p.status === "send_failed");
  const hasUnsentTax = fulfillment?.invoices?.some((i) => i.invoice_type === "tax" && ["issued", "draft", "send_failed"].includes(i.status));
  const hasDraftProforma = fulfillment?.invoices?.some((i) => i.invoice_type === "proforma" && ["draft", "send_failed"].includes(i.status));

  if (s === "needs_clarification") {
    return { index: 0, attention: true, plainNote: "Waiting on missing details from the customer." };
  }
  if (s === "received") {
    return {
      index: 0,
      attention: needsMaterial || feas === "CAPACITY_SHORTAGE",
      plainNote: needsMaterial
        ? "Short on ingredients or packaging. Quote ready to review."
        : feas === "CAPACITY_SHORTAGE"
        ? "Schedule runs past the requested date."
        : "Order logged and stock checked.",
    };
  }
  if (s === "awaiting_approval") {
    return {
      index: 1,
      attention: true,
      plainNote: needsMaterial
        ? "Quote drafted. Note: material purchase will be needed once confirmed."
        : "Quote is drafted and waiting for your approval before sending.",
    };
  }
  if (s === "quoted") {
    return { index: 1, attention: false, plainNote: "Quote sent to customer. Waiting for confirmation." };
  }
  if (s === "accepted") {
    if (hasCancelNeededPo) {
      return { index: 2, attention: true, plainNote: "A previous supplier order needs manual cancellation." };
    }
    if (hasDraftPo) {
      return { index: 2, attention: true, plainNote: "Material purchase order is ready to send." };
    }
    if (hasDraftProforma) {
      return { index: 2, attention: true, plainNote: "Advance invoice is ready to send to the customer." };
    }
    return {
      index: feas === "FROM_STOCK" ? 3 : 2,
      attention: needsMaterial,
      plainNote: feas === "FROM_STOCK" ? "Reserved in stock and ready to ship." : "Order confirmed and being prepared.",
    };
  }
  if (s === "in_production") {
    return { index: 3, attention: false, plainNote: "In making across mixing, filling, and packing." };
  }
  if (s === "shipped" || s === "delivered") {
    return {
      index: 4,
      attention: hasUnsentTax,
      plainNote: hasUnsentTax
        ? "Shipped. Final tax invoice is ready to send."
        : s === "delivered"
        ? "Delivered to the customer."
        : "Dispatched to the customer.",
    };
  }
  if (s === "rejected") {
    return { index: 1, attention: true, plainNote: "Order was declined." };
  }
  return { index: 0, attention: false, plainNote: "Order was cancelled." };
}

export function getOrderNextAction(order, fulfillment) {
  const s = order.status;
  const q = order.quotation;
  const hasDraftPo = fulfillment?.purchase_orders?.find((p) => p.status === "draft" || p.status === "send_failed");
  const hasCancelPo = fulfillment?.purchase_orders?.find((p) => p.status === "cancellation_needed");
  const hasUnsentTax = fulfillment?.invoices?.find((i) => i.invoice_type === "tax" && ["issued", "draft", "send_failed"].includes(i.status));
  const hasDraftProforma = fulfillment?.invoices?.find((i) => i.invoice_type === "proforma" && ["draft", "send_failed"].includes(i.status));

  if (s === "needs_clarification") {
    return { label: "View details", tone: "ghost", action: "expand" };
  }
  if (s === "received" && !q && order.items?.length > 0) {
    return { label: "Prepare quote", tone: "primary", action: "draft_quote" };
  }
  if (s === "awaiting_approval" && q && ["draft", "send_failed"].includes(q.status)) {
    return {
      label: q.status === "send_failed" ? "Retry quote mail" : "Approve quote",
      tone: "primary",
      action: "approve_quote",
      id: q.id,
    };
  }
  if (s === "quoted") {
    return { label: "View quote", tone: "ghost", action: "expand" };
  }
  if (s === "accepted") {
    if (hasCancelPo) {
      return { label: "Review supplier order", tone: "amber", action: "expand" };
    }
    if (hasDraftPo) {
      return { label: "Send purchase order", tone: "amber", action: "expand" };
    }
    if (hasDraftProforma) {
      return { label: "Send advance invoice", tone: "primary", action: "expand" };
    }
    return { label: "Mark dispatched", tone: "primary", action: "dispatch" };
  }
  if (s === "in_production") {
    return { label: "Mark dispatched", tone: "primary", action: "dispatch" };
  }
  if ((s === "shipped" || s === "delivered") && hasUnsentTax) {
    return { label: "Send tax invoice", tone: "ghost", action: "expand" };
  }
  return { label: "View details", tone: "ghost", action: "expand" };
}
