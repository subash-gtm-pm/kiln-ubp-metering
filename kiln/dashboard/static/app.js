const root = document.querySelector("#app");
const mode = root.dataset.mode;
const version = root.dataset.version;
const state = {
  customers: [],
  selected: null,
  billing: null,
  events: [],
  recon: null,
  error: "",
  loading: true,
  armed: false,
  notice: "",
};

function el(tag, props = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value == null ? "" : String(value);
    else if (key.startsWith("on") && typeof value === "function") node.addEventListener(key.slice(2), value);
    else if (value != null) node.setAttribute(key, value);
  }
  for (const child of children) {
    if (child) node.append(child);
  }
  return node;
}

function money(cents) {
  if (cents == null) return "—";
  const sign = cents < 0 ? "-" : "";
  const abs = Math.abs(cents);
  return `${sign}$${(abs / 100).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

function qty(value) {
  const number = Number(value || 0);
  return number.toLocaleString("en-US", { maximumFractionDigits: 2 });
}

function unit(decimalCents) {
  const dollars = Number(decimalCents) / 100;
  return dollars.toLocaleString("en-US", { style: "currency", currency: "USD", maximumFractionDigits: 4 });
}

function percent(ratio) {
  if (ratio == null) return "—";
  return `${Math.round(Number(ratio) * 100)}%`;
}

async function api(path, options) {
  const response = await fetch(path, options);
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    const message = body.error?.message || response.statusText;
    throw new Error(message);
  }
  return body;
}

async function boot() {
  state.loading = true;
  state.error = "";
  render();
  try {
    const listed = await api("/v1/customers?cohort=story");
    state.customers = listed.customers;
    state.recon = await api("/v1/reconciliation/latest");
    const preferred = state.customers.find((row) => row.alert_code === "commit_100") || state.customers[0];
    if (preferred) await openCustomer(preferred.external_id);
    else state.loading = false;
  } catch (error) {
    state.loading = false;
    state.error = error.message;
  }
  render();
}

async function openCustomer(externalId) {
  state.loading = true;
  state.selected = externalId;
  state.armed = false;
  state.error = "";
  render();
  try {
    const [billing, events] = await Promise.all([
      api(`/v1/customers/${externalId}/billing`),
      api(`/v1/customers/${externalId}/events?limit=24`),
    ]);
    state.billing = billing;
    state.events = events.events;
    state.loading = false;
    const listed = await api("/v1/customers?cohort=story");
    state.customers = listed.customers;
  } catch (error) {
    state.loading = false;
    state.error = error.message;
  }
  render();
}

function render() {
  root.replaceChildren();
  if (state.loading && !state.billing) {
    root.append(el("p", { class: "main", text: "Loading the Aperture book…" }));
    return;
  }
  if (state.error && !state.billing) {
    root.append(el("div", { class: "error", role: "alert" }, [
      el("h2", { text: "The desk could not load." }),
      el("p", { text: state.error }),
      el("p", { text: "If this database is empty, run make demo from the repo root." }),
    ]));
    return;
  }
  root.append(shell());
}

function shell() {
  return el("div", { class: "shell" }, [rail(), main()]);
}

function rail() {
  const buttons = state.customers.map((customer) => {
    const dotClass = customer.alert_code === "commit_100" ? "dot over" : customer.alert_code === "commit_80" ? "dot warn" : "dot";
    return el("button", {
      class: "customer",
      type: "button",
      "aria-pressed": customer.external_id === state.selected ? "true" : "false",
      onclick: () => openCustomer(customer.external_id),
    }, [
      el("strong", { text: customer.name }),
      el("span", { class: dotClass, "aria-hidden": "true" }),
      el("span", { text: `${customer.plan_id} · ${money(customer.amount_due_cents)}` }),
      el("span", { text: customer.city }),
    ]);
  });
  return el("aside", { class: "rail" }, [
    el("div", { class: "brand" }, [
      mark(),
      el("div", {}, [
        el("h1", { text: "Kiln" }),
        el("p", { text: "Aperture billing" }),
      ]),
    ]),
    el("div", { class: "customers" }, buttons.length ? buttons : [el("p", { text: "No synthetic customers yet." })]),
    el("p", { class: "rail-foot", text: `Kiln ${version} · ${mode} stripe · charge for the outcome` }),
  ]);
}

function mark() {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("width", "36");
  svg.setAttribute("height", "36");
  svg.setAttribute("viewBox", "0 0 36 36");
  svg.innerHTML = '<rect width="36" height="36" rx="8" fill="#241c17"/><path d="M9 25V16a9 9 0 0 1 18 0v9" fill="none" stroke="#e4572e" stroke-width="2"/><path d="M12 25h12" stroke="#e3b15a" stroke-width="2"/>';
  return svg;
}

function main() {
  const billing = state.billing;
  if (!billing) {
    return el("main", { class: "main" }, [
      el("div", { class: "empty" }, [
        el("h2", { text: "This ledger is empty." }),
        el("p", { text: "Run make demo to load the synthetic Aperture book. Kiln will not invent customers." }),
      ]),
    ]);
  }
  const customer = billing.customer;
  const invoice = billing.invoice;
  return el("main", { class: "main" }, [
    header(customer, billing),
    state.error ? el("div", { class: "error", role: "alert", text: state.error }) : null,
    state.notice ? el("p", { class: "note", text: state.notice }) : null,
    banner(billing),
    kpis(billing),
    actions(customer.external_id),
    el("div", { class: "layout" }, [
      sheet(billing),
      el("div", { class: "side" }, [credits(billing), charts(billing), recon()]),
    ]),
    eventsTable(),
    el("p", { class: "note", text: invoice.warnings.join(" ") }),
  ]);
}

function header(customer, billing) {
  const period = `${billing.period.start.slice(0, 10)} to ${billing.period.end.slice(0, 10)}`;
  return el("div", { class: "top" }, [
    el("div", {}, [
      el("p", { class: "eyebrow", text: "Projected invoice · usage to date" }),
      el("h2", { text: customer.name }),
      el("p", { class: "sub", text: `${customer.segment} · ${customer.city} · ${customer.plan_name}. ${customer.plan_tagline} Period ${period}.` }),
    ]),
    customer.synthetic ? el("div", { class: "stamp", text: "Synthetic" }) : null,
  ]);
}

function banner(billing) {
  if (!billing.alert) return null;
  const over = billing.alert.code === "commit_100";
  return el("div", { class: over ? "banner over" : "banner", role: "status", text: billing.alert.message });
}

function kpis(billing) {
  const invoice = billing.invoice;
  const ratio = invoice.commit_ratio;
  return el("section", { class: "kpis" }, [
    kpi("Usage to date", money(invoice.usage_subtotal_cents), "Rated with the plan snapshot"),
    kpi("Amount due if closed", money(invoice.amount_due_cents), invoice.true_up_cents ? `Includes ${money(invoice.true_up_cents)} commit true-up` : "No minimum true-up"),
    kpi("Commit used", percent(ratio), invoice.commit_cents ? `of ${money(invoice.commit_cents)}` : "No commit on this plan"),
    kpi("Month-end run rate", billing.run_rate_cents == null ? "—" : money(billing.run_rate_cents), "Estimate, not an invoice"),
  ]);
}

function kpi(label, value, hint) {
  return el("article", { class: "kpi" }, [
    el("div", { class: "label", text: label }),
    el("div", { class: "value", text: value }),
    el("div", { class: "hint", text: hint }),
  ]);
}

function actions(externalId) {
  const finalize = el("button", {
    class: state.armed ? "btn armed" : "btn",
    type: "button",
    text: state.armed ? "Confirm mock finalize" : "Simulate invoice.finalized",
    onclick: () => finalizeInvoice(externalId),
  });
  return el("div", { class: "actions" }, [
    el("button", { class: "btn", type: "button", text: "Flush outbox", onclick: () => runPost("/v1/outbox/flush", "Outbox flushed.") }),
    el("button", { class: "btn", type: "button", text: "Reconcile", onclick: () => runPost("/v1/reconciliation", "Reconciliation stored.") }),
    finalize,
    mode === "mock" ? el("span", { class: "note", text: "Mock Stripe. No network call." }) : el("span", { class: "note", text: "Live test mode." }),
  ]);
}

async function runPost(path, notice) {
  try {
    const body = await api(path, { method: "POST" });
    state.notice = notice;
    if (path.endsWith("reconciliation")) state.recon = body;
    await openCustomer(state.selected);
    state.notice = notice;
    render();
  } catch (error) {
    state.error = error.message;
    render();
  }
}

async function finalizeInvoice(externalId) {
  if (mode !== "mock") {
    state.error = "Invoice simulation is only available in mock mode.";
    render();
    return;
  }
  if (!state.armed) {
    state.armed = true;
    state.notice = "This writes the credit burn and expires unused commit for the open period.";
    render();
    return;
  }
  try {
    await api(`/v1/admin/simulate-invoice?external_id=${externalId}`, { method: "POST" });
    state.armed = false;
    state.notice = "Mock invoice.finalized accepted. Unused commit credits expired.";
    await openCustomer(externalId);
    state.notice = "Mock invoice.finalized accepted. Unused commit credits expired.";
    render();
  } catch (error) {
    state.error = error.message;
    render();
  }
}

function sheet(billing) {
  const invoice = billing.invoice;
  const rows = invoice.lines.filter((line) => Number(line.quantity) !== 0 || line.amount_cents !== 0).map(meterRow);
  rows.push(totalRow("Usage subtotal", invoice.usage_subtotal_cents, billing.stripe.usage_subtotal_cents));
  if (invoice.true_up_cents) rows.push(labelRow("Commit true-up", money(invoice.true_up_cents), "—"));
  if (invoice.promo_applied_cents) rows.push(labelRow("Promotional credit", money(-invoice.promo_applied_cents), "—"));
  rows.push(dueRow(invoice.amount_due_cents));
  const match = billing.stripe.match;
  const matchClass = match === "match" ? "match ok" : "match bad";
  return el("article", { class: "sheet" }, [
    el("div", { class: "sheet-head" }, [
      el("h3", { text: "Invoice preview" }),
      el("div", { text: billing.customer.plan_name }),
    ]),
    el("p", { class: "meta", text: "Kiln rates the ledger. The Stripe column rates meter-event summaries with the same price. A commit true-up is commercial policy on top of the meter price." }),
    el("table", {}, [
      el("caption", { class: "desc", text: `Stripe match: ${matchLabel(match)}. Dollar delta on usage ${money(billing.stripe.delta_cents)}.` }),
      el("thead", {}, [el("tr", {}, [
        el("th", { text: "Meter" }),
        el("th", { class: "num", text: "Ledger qty" }),
        el("th", { class: "num", text: "Stripe qty" }),
        el("th", { class: "num", text: "Kiln" }),
        el("th", { class: "num", text: "Stripe" }),
      ])]),
      el("tbody", {}, rows),
    ]),
    el("p", { class: matchClass, text: matchDetail(billing) }),
  ]);
}

function meterRow(line) {
  const bits = line.components.map((component) => {
    const label = component.included
      ? `${qty(component.quantity)} included`
      : `${qty(component.quantity)} × ${unit(component.unit_amount_decimal)}${component.flat_amount_cents ? ` + ${money(component.flat_amount_cents)} flat` : ""}`;
    return el("div", { class: "component", text: label });
  });
  const modeNote = line.tiers_mode ? ` · ${line.tiers_mode}` : "";
  return el("tr", {}, [
    el("td", {}, [
      el("div", { class: "meter-name", text: line.display_name }),
      el("div", { class: "desc", text: `${line.description}${modeNote}` }),
      ...bits,
    ]),
    el("td", { class: "num", text: qty(line.quantity) }),
    el("td", { class: "num", text: qty(line.stripe_quantity) }),
    el("td", { class: "num", text: money(line.amount_cents) }),
    el("td", { class: "num", text: money(line.stripe_amount_cents) }),
  ]);
}

function totalRow(label, kilnCents, stripeCents) {
  return el("tr", { class: "total" }, [
    el("td", { text: label }),
    el("td", {}),
    el("td", {}),
    el("td", { class: "num", text: money(kilnCents) }),
    el("td", { class: "num", text: money(stripeCents) }),
  ]);
}

function labelRow(label, kilnText, stripeText) {
  return el("tr", {}, [
    el("td", { text: label }),
    el("td", {}),
    el("td", {}),
    el("td", { class: "num", text: kilnText }),
    el("td", { class: "num", text: stripeText }),
  ]);
}

function dueRow(cents) {
  return el("tr", { class: "due" }, [
    el("td", { text: "Amount due" }),
    el("td", {}),
    el("td", {}),
    el("td", { class: "num", text: money(cents) }),
    el("td", { class: "num", text: "" }),
  ]);
}

function matchLabel(match) {
  return {
    match: "quantities match",
    pending_push: "outbox still pushing",
    drift: "drift",
    explained_held: "held usage explains the gap",
    action_required: "correction needs a credit note",
  }[match] || match;
}

function matchDetail(billing) {
  const stripe = billing.stripe;
  if (stripe.live_invoice && !stripe.live_invoice.error) {
    return `Stripe Invoice.create_preview amount due ${money(stripe.live_invoice.amount_due_cents)}. Meter summaries are eventually consistent.`;
  }
  if (stripe.pending_outbox) return `${stripe.pending_outbox} meter events are still in the outbox.`;
  if (stripe.match === "match") return "Ledger quantity and Stripe meter summary agree. Usage dollars use the same tier rules.";
  return `Pending ${stripe.pending_outbox}, failed ${stripe.failed_outbox}, cancellations outside 24h ${stripe.held_expired}.`;
}

function credits(billing) {
  const invoice = billing.invoice;
  const children = [el("h3", { text: "Credits and allowances" })];
  if (invoice.commit_balance_cents > 0 || invoice.commit_cents > 0 && billing.customer.plan_id === "scale") {
    const granted = Math.max(invoice.commit_balance_cents, invoice.commit_burn_cents + invoice.commit_remaining_cents);
    const used = granted === 0 ? 0 : Math.min(100, Math.round((invoice.commit_burn_cents / granted) * 100));
    children.push(el("div", { class: "allow" }, [
      el("span", { text: "Commit burn-down" }),
      el("span", { text: `${money(invoice.commit_remaining_cents)} left` }),
    ]));
    const fill = el("div", { class: "bar-fill" });
    fill.style.width = `${used}%`;
    children.push(el("div", { class: "bar-track", "aria-hidden": "true" }, [fill]));
    children.push(el("p", { class: "caption", text: `${money(invoice.commit_burn_cents)} of the commit is consumed by rated usage. Unused commit expires when the invoice is finalized.` }));
  }
  for (const item of billing.allowances) {
    children.push(el("div", { class: "allow" }, [
      el("span", { text: item.display_name }),
      el("span", { text: `${qty(item.remaining)} of ${qty(item.included)} left` }),
    ]));
  }
  if (!billing.allowances.length && invoice.commit_balance_cents === 0) {
    children.push(el("p", { class: "note", text: "No prepaid wallet. The minimum, if any, is a true-up under the usage lines." }));
  }
  children.push(creditForm(billing.customer.external_id));
  if (billing.latest_invoice) {
    children.push(el("p", { class: "caption", text: `Latest webhook ${billing.latest_invoice.event_type} · ${money(billing.latest_invoice.amount_due_cents)} · ${billing.latest_invoice.received_at}` }));
  }
  return el("section", { class: "panel" }, children);
}

function creditForm(externalId) {
  const amount = el("input", { type: "number", min: "1", step: "1", name: "dollars", "aria-label": "Goodwill credit in whole dollars", placeholder: "Dollars" });
  const reason = el("input", { name: "reason", "aria-label": "Reason", placeholder: "Reason" });
  const form = el("form", { class: "credit" }, [
    amount,
    reason,
    el("button", { class: "btn primary", type: "submit", text: "Issue credit" }),
  ]);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const dollars = Number(amount.value);
    if (!Number.isInteger(dollars) || dollars <= 0 || !reason.value.trim()) {
      state.error = "Enter a whole dollar amount and a reason.";
      render();
      return;
    }
    try {
      await api(`/v1/customers/${externalId}/credits`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          idempotency_key: `goodwill.${externalId}.${Date.now()}`,
          amount_cents: dollars * 100,
          reason: reason.value.trim(),
          kind: "promo_grant",
        }),
      });
      state.notice = `Issued ${money(dollars * 100)} promotional credit.`;
      state.error = "";
      await openCustomer(externalId);
      state.notice = `Issued ${money(dollars * 100)} promotional credit.`;
      render();
    } catch (error) {
      state.error = error.message;
      render();
    }
  });
  return form;
}

function charts(billing) {
  const calls = series(billing.daily, "api_call");
  const runs = series(billing.daily, "agent_outcome");
  return el("section", { class: "panel" }, [
    el("h3", { text: "Daily quantity" }),
    el("div", { class: "days", title: "API calls by day" }, bars(calls)),
    el("p", { class: "caption", text: "API calls" }),
    el("div", { class: "days runs", title: "Successful agent runs by day" }, bars(runs)),
    el("p", { class: "caption", text: "Successful agent runs. Model is a dimension, not a price." }),
    ...billing.model_mix.map((row) => el("div", { class: "allow" }, [
      el("span", { text: row.label }),
      el("span", { text: `${qty(row.quantities.agent_outcome || 0)} outcomes` }),
    ])),
  ]);
}

function series(daily, meter) {
  return daily.map((day) => Number(day.quantities[meter] || 0));
}

function bars(values) {
  const max = Math.max(1, ...values);
  return values.map((value) => {
    const node = el("i");
    node.style.height = `${Math.max(4, Math.round((value / max) * 100))}%`;
    node.title = String(value);
    return node;
  });
}

function recon() {
  const report = state.recon;
  if (!report || report.status === "never_run") {
    return el("section", { class: "panel" }, [
      el("h3", { text: "Reconciliation" }),
      el("p", { text: "No run stored yet." }),
    ]);
  }
  const rows = (report.customers || []).map((item) => el("div", { class: "allow" }, [
    el("span", { text: item.name }),
    el("span", { text: item.match }),
  ]));
  return el("section", { class: "panel" }, [
    el("h3", { text: "Reconciliation" }),
    el("p", { text: `${report.status} · absolute quantity drift ${report.drift_quantity}` }),
    ...rows,
  ]);
}

function eventsTable() {
  const rows = state.events.map((event) => {
    const flags = [];
    if (event.late) flags.push(el("span", { class: "flag", text: "late" }));
    if (event.origin === "correction") flags.push(el("span", { class: "flag", text: "correction" }));
    if (event.disposition === "post_close_adjustment") flags.push(el("span", { class: "flag", text: "post-close" }));
    if (event.disposition === "held_outside_window") flags.push(el("span", { class: "flag", text: "held" }));
    const outcome = event.dimensions?.outcome;
    return el("tr", {}, [
      el("td", { text: event.occurred_at.replace("T", " ").replace("Z", "") }),
      el("td", { text: event.ingested_at.replace("T", " ").replace("Z", "") }),
      el("td", { text: outcome ? `${event.event_name} · ${outcome}` : event.event_name }),
      el("td", { text: event.dimensions?.model || "" }),
      el("td", { class: "num", text: qty(event.quantity) }),
      el("td", {}, flags),
    ]);
  });
  return el("section", { class: "events panel" }, [
    el("h3", { text: "Ledger" }),
    el("p", { class: "caption", text: "Append-only. Ingested order is not occurred order. Corrections are new rows." }),
    el("table", {}, [
      el("thead", {}, [el("tr", {}, ["Occurred", "Ingested", "Event", "Model", "Qty", "Flags"].map((label) => el("th", { text: label })))]),
      el("tbody", {}, rows),
    ]),
  ]);
}

boot();
