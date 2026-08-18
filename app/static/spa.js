"use strict";

const app = document.querySelector("#app");
const listCache = new Map();
let statsCache = null;
let invoicePartnerFilter = "";
let settingsCache = null;
let currentPushSubscription = null;
let currentDetail = null;
let renderToken = 0;

if ("scrollRestoration" in history) history.scrollRestoration = "manual";

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>'"]/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;",
  })[char]);
}

function formatAmount(value) {
  const number = Number.parseFloat(value);
  return Number.isFinite(number) ? `${number.toFixed(2)} €` : "–";
}

function formatCompactDate(value) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "–" : new Intl.DateTimeFormat("sl-SI", {
    day: "2-digit", month: "2-digit", year: "numeric",
  }).format(date);
}

function normalizeView(value) {
  return ["invoices", "unpaid", "stats"].includes(value) ? value : "other";
}

function routeFromLocation() {
  const match = location.pathname.match(/^\/emails\/(\d+)$/);
  if (match) return { page: "detail", id: Number(match[1]) };
  const params = new URLSearchParams(location.search);
  return {
    page: "list", view: normalizeView(params.get("view")),
    partnerKey: params.get("partner") || "",
  };
}

function restoreScroll(y) {
  requestAnimationFrame(() => requestAnimationFrame(() => window.scrollTo(0, Number(y) || 0)));
}

async function jsonFetch(url, options = {}) {
  const response = await fetch(url, { cache: "no-store", credentials: "same-origin", ...options });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.json();
}

function showError(retry, target) {
  target.innerHTML = `<div class="spa-error">Podatkov ni bilo mogoče naložiti.<button type="button">Poskusi znova</button></div>`;
  target.querySelector("button").addEventListener("click", retry);
}

function showToast(message, type = "error") {
  document.querySelector(".spa-toast")?.remove();
  const toast = document.createElement("div");
  toast.className = `spa-toast ${type}`;
  toast.textContent = message;
  document.body.appendChild(toast);
  window.setTimeout(() => toast.remove(), 2500);
}

function listMembership(view, item) {
  if (view === "other") return item.category === "other";
  if (view === "invoices") return item.category === "invoice";
  return item.category === "invoice" && item.payment_status === "unpaid" && !item.archived;
}

function setCountsEverywhere(counts) {
  if (!counts) return;
  listCache.forEach((data) => { data.counts = { ...counts }; });
  if (statsCache) statsCache.counts = { ...counts };
}

function updateItemEverywhere(item) {
  listCache.forEach((data, view) => {
    const oldIndex = data.items.findIndex((candidate) => candidate.id === item.id);
    if (oldIndex >= 0) data.items.splice(oldIndex, 1);
    if (listMembership(view, item)) {
      data.items.push({ ...item });
      data.items.sort((a, b) => String(b.received_at).localeCompare(String(a.received_at)));
    }
  });
}

function sameItems(first, second) {
  return JSON.stringify(first?.items || []) === JSON.stringify(second?.items || []);
}

function adjustCountsForChange(before, after) {
  const source = [...listCache.values()][0]?.counts;
  if (!source) return;
  const counts = { ...source };
  const wasUnreadOther = before.category === "other" && !before.is_read;
  const isUnreadOther = after.category === "other" && !after.is_read;
  const wasUnpaid = before.category === "invoice" && before.payment_status === "unpaid" && !before.archived;
  const isUnpaid = after.category === "invoice" && after.payment_status === "unpaid" && !after.archived;
  counts.unread_other = Math.max(0, counts.unread_other + Number(isUnreadOther) - Number(wasUnreadOther));
  counts.unpaid = Math.max(0, counts.unpaid + Number(isUnpaid) - Number(wasUnpaid));
  setCountsEverywhere(counts);
}

function optimisticallySetRead(id, isRead) {
  let changed = false;
  listCache.forEach((data) => {
    const item = data.items.find((candidate) => candidate.id === id);
    if (item && item.is_read !== isRead) {
      item.is_read = isRead;
      changed = true;
    }
  });
  if (changed) {
    listCache.forEach((data) => {
      data.counts.unread_other = Math.max(0, data.counts.unread_other + (isRead ? -1 : 1));
    });
  }
}

async function setReadRemote(id, isRead) {
  const body = new FormData();
  body.set("is_read", String(isRead));
  const result = await jsonFetch(`/api/emails/${id}/read`, { method: "POST", body });
  setCountsEverywhere(result.counts);
  return result;
}

function ensureSpaViews() {
  if (app.querySelector("#spa-list-view")) return;
  app.innerHTML = `<nav id="spa-tabs" class="tabs">
    <button data-view="other">Ostalo <span data-count="unread_other" hidden></span></button>
    <button data-view="invoices">Računi</button>
    <button data-view="unpaid">Neplačani <span data-count="unpaid" hidden></span></button>
    <button data-view="stats">Stats</button>
  </nav>
  <section id="spa-list-view">
    <section class="invoice-filter" hidden>
      <label for="invoice-partner-filter">Partner</label>
      <select id="invoice-partner-filter"><option value="">-- vsi --</option></select>
    </section>
    <section class="list"><div class="spa-loading">Nalagam …</div></section>
  </section>
  <section id="spa-stats-view" class="stats-view" hidden></section>
  <section id="spa-detail-view" hidden></section>`;
  app.querySelectorAll("[data-view]").forEach((button) => button.addEventListener("click", () => {
    const currentView = history.state?.page === "list" ? history.state.view : null;
    if (button.dataset.view !== currentView) navigateList(button.dataset.view);
  }));
  app.querySelector("#invoice-partner-filter").addEventListener("change", (event) => {
    invoicePartnerFilter = event.currentTarget.value;
    const state = { ...history.state, partnerKey: invoicePartnerFilter, scrollY: 0 };
    const query = invoicePartnerFilter ? `&partner=${encodeURIComponent(invoicePartnerFilter)}` : "";
    history.replaceState(state, "", `/?view=invoices${query}`);
    const data = listCache.get("invoices");
    if (data) renderListData(data, 0);
  });
}

function updateListChrome(view, counts, sync) {
  ensureSpaViews();
  const listView = app.querySelector("#spa-list-view");
  listView.dataset.view = view;
  app.querySelectorAll("#spa-tabs [data-view]").forEach((button) => {
    button.classList.toggle("active", button.dataset.view === view);
  });
  app.querySelectorAll("#spa-tabs [data-count]").forEach((badge) => {
    const value = Number(counts?.[badge.dataset.count] || 0);
    badge.textContent = String(value);
    badge.hidden = value === 0;
  });
  listView.querySelector(".invoice-filter").hidden = view !== "invoices";
}

function updatePartnerFilter(items) {
  const select = app.querySelector("#invoice-partner-filter");
  const partners = new Map();
  items.forEach((item) => {
    if (item.invoice_partner_key && item.invoice_partner) partners.set(item.invoice_partner_key, item.invoice_partner);
  });
  const options = [...partners.entries()].sort((first, second) => first[1].localeCompare(second[1], "sl"));
  select.innerHTML = `<option value="">-- vsi --</option>${options.map(([key, name]) =>
    `<option value="${escapeHtml(key)}">${escapeHtml(name)}</option>`
  ).join("")}`;
  if (!partners.has(invoicePartnerFilter)) invoicePartnerFilter = "";
  select.value = invoicePartnerFilter;
}

function statusBadge(item) {
  if (item.archived) return `<span class="badge archived">Arhivirano</span>`;
  if (item.payment_status === "paid") return `<span class="badge paid">Plačano${item.paid_at_display ? ` · ${escapeHtml(item.paid_at_display)}` : ""}</span>`;
  return `<span class="badge unpaid">Neplačano</span>`;
}

function cardHtml(item, view) {
  const other = view === "other";
  const invoice = item.category === "invoice";
  const receivedDate = escapeHtml(String(item.received_at).slice(0, 10));
  return `<article class="mail-card" data-email-id="${item.id}">
    <div class="mail" data-open-email tabindex="0" role="link">
      ${other ? `<div class="mail-top"><strong>${escapeHtml(item.subject)}</strong></div><div class="sender">${escapeHtml(item.sender)}</div>` : ""}
      ${invoice ? `<div class="invoice-summary"><strong>${escapeHtml(item.invoice_partner)}</strong><span>${formatAmount(item.invoice_amount)}</span></div>
        <div class="invoice-meta">Rok plačila: ${escapeHtml(item.invoice_due_date || "ni podatka")}</div>
        <div class="invoice-purpose">${escapeHtml(item.invoice_purpose)}</div>` : ""}
      ${!other ? `<div class="badges invoice-badges"><time>${receivedDate}</time><span class="badge invoice">Račun</span>${statusBadge(item)}</div>` : ""}
    </div>
    ${other ? `<div class="other-footer"><div><time>${receivedDate}</time><span class="badge other">Ostalo</span></div>
      <button type="button" class="read-button ${item.is_read ? "is-read" : ""}" data-read>${item.is_read ? "Prebrano" : "Neprebrano"}</button></div>` : ""}
    ${view === "unpaid" ? `<div class="qr-actions">
      <button class="qr-button ${item.qr_viewed_at ? "is-used" : ""}" data-qr-view type="button">▦ <span>QR koda</span></button>
      <button class="qr-button ${item.qr_downloaded_at ? "is-used" : ""}" data-qr-download type="button">↓ <span>QR koda</span></button>
    </div>${item.latest_partner_payment ? `<button type="button" class="partner-payment-tag" data-partner-payments title="Zadnje plačilo temu partnerju">
      ${formatAmount(item.latest_partner_payment.amount)} · ${escapeHtml(formatCompactDate(item.latest_partner_payment.transaction_at))}
    </button>` : ""}` : ""}
  </article>`;
}

function renderListData(data, restoreY = null) {
  const view = data.view;
  ensureSpaViews();
  const listView = app.querySelector("#spa-list-view");
  const tabs = app.querySelector("#spa-tabs");
  const statsView = app.querySelector("#spa-stats-view");
  const detailView = app.querySelector("#spa-detail-view");
  updateListChrome(view, data.counts, data.sync);
  if (view === "invoices") updatePartnerFilter(data.items);
  const visibleItems = view === "invoices" && invoicePartnerFilter
    ? data.items.filter((item) => item.invoice_partner_key === invoicePartnerFilter)
    : data.items;
  listView.querySelector(".list").innerHTML = visibleItems.length
    ? visibleItems.map((item) => cardHtml(item, view)).join("")
    : `<div class="empty">${view === "invoices" && invoicePartnerFilter ? "Za izbranega partnerja ni računov." : "Ni sporočil."}</div>`;
  tabs.hidden = false;
  listView.hidden = false;
  statsView.hidden = true;
  detailView.hidden = true;
  document.title = view === "other" ? "Ostalo · Moji eRačuni" : view === "invoices" ? "Računi · Moji eRačuni" : "Neplačani · Moji eRačuni";
  bindListEvents(view);
  if (restoreY !== null) restoreScroll(restoreY);
}

async function fetchList(view) {
  const data = await jsonFetch(`/api/emails?view=${encodeURIComponent(view)}`);
  listCache.set(view, data);
  setCountsEverywhere(data.counts);
  return data;
}

async function renderList(view, { preferCache = false, restoreY = 0, partnerKey = "" } = {}) {
  view = normalizeView(view);
  invoicePartnerFilter = view === "invoices" ? partnerKey : "";
  if (view === "stats") {
    await renderStats({ preferCache, restoreY });
    return;
  }
  ensureSpaViews();
  const token = ++renderToken;
  const cached = listCache.get(view);
  if (preferCache && cached) renderListData(cached, restoreY);
  else {
    const fallback = [...listCache.values()][0];
    updateListChrome(view, fallback?.counts, fallback?.sync);
    app.querySelector("#spa-tabs").hidden = false;
    app.querySelector("#spa-stats-view").hidden = true;
    app.querySelector("#spa-detail-view").hidden = true;
    app.querySelector("#spa-list-view").hidden = false;
    app.querySelector("#spa-list-view .list").innerHTML = `<div class="spa-loading">Nalagam …</div>`;
  }
  try {
    const data = await fetchList(view);
    if (token !== renderToken || history.state?.page !== "list" || history.state?.view !== view) return;
    if (preferCache && cached && sameItems(cached, data)) {
      updateListChrome(view, data.counts, data.sync);
      restoreScroll(restoreY);
      return;
    }
    const currentY = preferCache && cached ? restoreY : 0;
    renderListData(data, currentY);
  } catch (_) {
    if (!cached) showError(
      () => renderList(view, { restoreY, partnerKey: invoicePartnerFilter }),
      app.querySelector("#spa-list-view .list"),
    );
  }
}

function saveListScroll() {
  if (history.state?.page === "list") history.replaceState({ ...history.state, scrollY: window.scrollY }, "", location.href);
}

function navigateList(view) {
  saveListScroll();
  view = normalizeView(view);
  history.pushState({ page: "list", view, scrollY: 0 }, "", `/?view=${view}`);
  renderList(view, { preferCache: true, partnerKey: "" });
}

function navigateDetail(id) {
  const fromView = history.state?.view || "other";
  saveListScroll();
  optimisticallySetRead(id, true);
  const card = app.querySelector(`.mail-card[data-email-id="${id}"]`);
  const readButton = card?.querySelector("[data-read]");
  if (readButton) {
    readButton.classList.add("is-read");
    readButton.textContent = "Prebrano";
  }
  const cached = listCache.get(fromView);
  if (cached) updateListChrome(fromView, cached.counts, cached.sync);
  void setReadRemote(id, true).catch(() => {});
  history.pushState({ page: "detail", id, fromView }, "", `/emails/${id}`);
  renderDetail(id);
}

function bindListEvents(view) {
  app.querySelectorAll(".mail-card").forEach((card) => {
    const id = Number(card.dataset.emailId);
    card.addEventListener("click", (event) => {
      if (event.target.closest("button")) return;
      navigateDetail(id);
    });
    card.querySelector("[data-open-email]")?.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") { event.preventDefault(); navigateDetail(id); }
    });
    card.querySelector("[data-read]")?.addEventListener("click", async (event) => {
      event.stopPropagation();
      const item = listCache.get(view)?.items.find((candidate) => candidate.id === id);
      if (!item) return;
      const next = !item.is_read;
      optimisticallySetRead(id, next);
      event.currentTarget.classList.toggle("is-read", next);
      event.currentTarget.textContent = next ? "Prebrano" : "Neprebrano";
      const cached = listCache.get(view);
      if (cached) updateListChrome(view, cached.counts, cached.sync);
      try { await setReadRemote(id, next); } catch (_) { showToast("Stanja ni bilo mogoče shraniti."); }
    });
    card.querySelector("[data-qr-view]")?.addEventListener("click", (event) => openQr(id, event.currentTarget, itemTitle(id, view)));
    card.querySelector("[data-qr-download]")?.addEventListener("click", (event) => downloadQr(id, event.currentTarget));
    card.querySelector("[data-partner-payments]")?.addEventListener("click", () => openPartnerPayments(id));
  });
}

function itemTitle(id, view) {
  const item = listCache.get(view)?.items.find((candidate) => candidate.id === id);
  return item ? `${item.invoice_partner} · ${formatAmount(item.invoice_amount)}` : "UPN QR";
}

function partnerPaymentHtml(item) {
  const isInvoice = item.source === "invoice";
  return `<article class="partner-payment-item">
    <div><time>${escapeHtml(item.transaction_at_display)}</time><span>${isInvoice ? "Račun" : "Webhook"}</span></div>
    <strong>${formatAmount(item.amount)}</strong>
    ${isInvoice ? `<dl><dt>Datum zapadlosti</dt><dd>${escapeHtml(item.due_date || "–")}</dd><dt>Namen</dt><dd>${escapeHtml(item.purpose || "–")}</dd></dl>` : ""}
  </article>`;
}

async function openPartnerPayments(id) {
  const modal = document.querySelector("#partner-payments-modal");
  const title = modal.querySelector("[data-partner-payments-title]");
  const list = modal.querySelector("[data-partner-payments-list]");
  const currentView = history.state?.view || "unpaid";
  const item = listCache.get(currentView)?.items.find((candidate) => candidate.id === id);
  title.textContent = item?.invoice_partner ? `Plačila · ${item.invoice_partner}` : "Zadnja plačila";
  list.innerHTML = `<div class="spa-loading">Nalagam …</div>`;
  if (!modal.open) modal.showModal();
  try {
    const data = await jsonFetch(`/api/emails/${id}/partner-payments`);
    title.textContent = data.partner ? `Plačila · ${data.partner}` : "Zadnja plačila";
    list.innerHTML = data.items.length
      ? data.items.map(partnerPaymentHtml).join("")
      : `<div class="stats-empty">Za tega partnerja še ni plačil.</div>`;
  } catch (_) {
    list.innerHTML = `<div class="spa-error">Zgodovine ni bilo mogoče naložiti.</div>`;
  }
}

function monthLabel(value) {
  const match = String(value || "").match(/^(\d{4})-(\d{2})$/);
  if (!match) return value || "–";
  const label = new Intl.DateTimeFormat("sl-SI", { month: "long", year: "numeric" })
    .format(new Date(Number(match[1]), Number(match[2]) - 1, 1));
  return label.charAt(0).toUpperCase() + label.slice(1);
}

function statsHtml(data) {
  const summary = data.summary || {};
  const byMonth = data.by_month || [];
  const byPartner = data.by_partner_month || [];
  const recent = data.recent_paid || [];
  const payments = data.payments || [];
  return `<div class="stats-summary">
      <article class="stat-tile"><span>Plačani računi</span><strong>${Number(summary.paid_count || 0)}</strong></article>
      <article class="stat-tile"><span>Skupaj plačano</span><strong>${formatAmount(summary.paid_total)}</strong></article>
      <article class="stat-tile"><span>Webhook plačila</span><strong>${Number(summary.payment_count || 0)}</strong></article>
      <article class="stat-tile"><span>Brez računa</span><strong>${Number(summary.unmatched_count || 0)}</strong></article>
    </div>
    <section class="stats-section">
      <h2>Plačila po mesecih</h2>
      ${byMonth.length ? `<div class="stats-table-wrap"><table class="stats-table"><thead><tr><th>Mesec</th><th>Računi</th><th>Skupaj</th></tr></thead><tbody>${byMonth.map((item) =>
        `<tr><td>${escapeHtml(monthLabel(item.month))}</td><td>${Number(item.count)}</td><td>${formatAmount(item.amount)}</td></tr>`
      ).join("")}</tbody></table></div>` : `<div class="stats-empty">Plačanih računov še ni.</div>`}
    </section>
    <section class="stats-section">
      <h2>Po partnerju in mesecu</h2>
      ${byPartner.length ? `<div class="stats-table-wrap"><table class="stats-table"><thead><tr><th>Partner</th><th>Mesec</th><th>Računi</th><th>Skupaj</th></tr></thead><tbody>${byPartner.map((item) =>
        `<tr><td>${escapeHtml(item.partner)}</td><td>${escapeHtml(monthLabel(item.month))}</td><td>${Number(item.count)}</td><td>${formatAmount(item.amount)}</td></tr>`
      ).join("")}</tbody></table></div>` : `<div class="stats-empty">Podatkov še ni.</div>`}
    </section>
    <section class="stats-section">
      <h2>Zadnji plačani računi</h2>
      ${recent.length ? `<div class="recent-paid-list">${recent.map((item) => `<button type="button" class="stats-invoice-card" data-stats-email="${item.id}">
        <span><strong>${escapeHtml(item.invoice_partner || "Neznan partner")}</strong><small>${escapeHtml(item.paid_at_display || "")}</small></span>
        <b>${formatAmount(item.invoice_amount)}</b>
      </button>`).join("")}</div>` : `<div class="stats-empty">Plačanih računov še ni.</div>`}
    </section>
    <section class="stats-section">
      <h2>Webhook plačila</h2>
      ${payments.length ? `<div class="webhook-payments">${payments.map((item) => {
        const label = item.status === "matched" ? "Povezano" : item.status === "invalid" ? "Neveljavno" : "Brez računa";
        return `<article class="webhook-payment">
          <div class="webhook-payment-head"><time>${escapeHtml(item.received_at_display)}</time><span class="payment-status ${escapeHtml(item.status)}">${label}</span></div>
          <div class="webhook-payment-main"><strong>${escapeHtml(item.partner || "Nerazpoznano plačilo")}</strong><b>${item.amount === null ? "–" : formatAmount(item.amount)}</b></div>
          <p>${escapeHtml(item.raw_text)}</p>
          ${item.parse_error ? `<small class="payment-error">${escapeHtml(item.parse_error)}</small>` : ""}
          ${item.matched_email_id ? `<button type="button" class="matched-invoice-link" data-stats-email="${item.matched_email_id}">Odpri račun · ${escapeHtml(item.matched_partner || item.matched_subject || `#${item.matched_email_id}`)}</button>` : ""}
        </article>`;
      }).join("")}</div>` : `<div class="stats-empty">Webhook plačil še ni.</div>`}
    </section>`;
}

function renderStatsData(data, restoreY = null) {
  ensureSpaViews();
  statsCache = data;
  setCountsEverywhere(data.counts);
  updateListChrome("stats", data.counts, data.sync);
  const tabs = app.querySelector("#spa-tabs");
  const listView = app.querySelector("#spa-list-view");
  const statsView = app.querySelector("#spa-stats-view");
  const detailView = app.querySelector("#spa-detail-view");
  statsView.innerHTML = statsHtml(data);
  tabs.hidden = false;
  listView.hidden = true;
  statsView.hidden = false;
  detailView.hidden = true;
  document.title = "Stats · Moji eRačuni";
  statsView.querySelectorAll("[data-stats-email]").forEach((button) => {
    button.addEventListener("click", () => navigateDetail(Number(button.dataset.statsEmail)));
  });
  if (restoreY !== null) restoreScroll(restoreY);
}

async function fetchStats() {
  const data = await jsonFetch("/api/stats");
  statsCache = data;
  setCountsEverywhere(data.counts);
  return data;
}

async function renderStats({ preferCache = false, restoreY = 0 } = {}) {
  ensureSpaViews();
  const token = ++renderToken;
  const cached = statsCache;
  if (preferCache && cached) renderStatsData(cached, restoreY);
  else {
    const fallback = [...listCache.values()][0];
    updateListChrome("stats", fallback?.counts, fallback?.sync);
    app.querySelector("#spa-tabs").hidden = false;
    app.querySelector("#spa-list-view").hidden = true;
    app.querySelector("#spa-detail-view").hidden = true;
    const statsView = app.querySelector("#spa-stats-view");
    statsView.hidden = false;
    statsView.innerHTML = `<div class="spa-loading">Nalagam …</div>`;
  }
  try {
    const data = await fetchStats();
    if (token !== renderToken || history.state?.page !== "list" || history.state?.view !== "stats") return;
    renderStatsData(data, preferCache && cached ? restoreY : 0);
  } catch (_) {
    if (!cached) showError(() => renderStats({ restoreY }), app.querySelector("#spa-stats-view"));
  }
}

async function syncNow() {
  const button = document.querySelector("[data-global-sync]");
  if (button) button.disabled = true;
  try {
    const result = await jsonFetch("/api/sync", { method: "POST" });
    if (history.state?.page === "list") {
      const view = history.state.view || "other";
      const y = window.scrollY;
      if (view === "stats") {
        const data = await fetchStats();
        renderStatsData(data, y);
        return;
      }
      const previous = listCache.get(view);
      const data = await fetchList(view);
      if (sameItems(previous, data)) updateListChrome(view, data.counts, data.sync);
      else renderListData(data, y);
    } else {
      showToast(result.message || "Sinhronizacija je končana.");
    }
  } catch (_) { showToast("Sinhronizacija ni uspela."); }
  finally { if (button?.isConnected) button.disabled = false; }
}

function logEntryHtml(item) {
  const level = String(item.level || "INFO").toLowerCase();
  return `<article class="log-entry level-${escapeHtml(level)}">
    <div class="log-meta"><time>${escapeHtml(item.created_at_display)}</time><span>${escapeHtml(item.level)}</span><small>${escapeHtml(item.source)}</small></div>
    <p>${escapeHtml(item.message)}</p>
    ${item.details ? `<details><summary>Podrobnosti napake</summary><pre>${escapeHtml(item.details)}</pre></details>` : ""}
  </article>`;
}

async function loadLogs(reset = false) {
  const modal = document.querySelector("#log-modal");
  const list = modal.querySelector("[data-log-list]");
  const button = modal.querySelector("[data-load-more-logs]");
  if (button.disabled) return;
  if (reset) {
    modal.dataset.beforeId = "";
    list.innerHTML = `<div class="spa-loading">Nalagam …</div>`;
  }
  button.disabled = true;
  try {
    const before = modal.dataset.beforeId;
    const data = await jsonFetch(`/api/logs${before ? `?before_id=${encodeURIComponent(before)}` : ""}`);
    if (reset) list.innerHTML = "";
    if (!data.items.length && reset) list.innerHTML = `<div class="empty">Dnevnik je prazen.</div>`;
    else list.insertAdjacentHTML("beforeend", data.items.map(logEntryHtml).join(""));
    modal.dataset.beforeId = data.next_before_id || "";
    button.hidden = !data.has_more;
  } catch (_) {
    if (reset) list.innerHTML = `<div class="spa-error">Dnevnika ni bilo mogoče naložiti.</div>`;
  } finally {
    button.disabled = false;
  }
}

function openLog() {
  const modal = document.querySelector("#log-modal");
  if (!modal.open) modal.showModal();
  loadLogs(true);
}

function urlBase64ToUint8Array(value) {
  const padding = "=".repeat((4 - (value.length % 4)) % 4);
  const base64 = (value + padding).replace(/-/g, "+").replace(/_/g, "/");
  const raw = atob(base64);
  return Uint8Array.from([...raw].map((character) => character.charCodeAt(0)));
}

function pushIsSupported() {
  return window.isSecureContext && "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
}

async function refreshPushStatus() {
  const modal = document.querySelector("#settings-modal");
  const status = modal.querySelector("[data-push-status]");
  const toggle = modal.querySelector("[data-toggle-push]");
  const test = modal.querySelector("[data-test-push]");
  if (!pushIsSupported()) {
    status.textContent = window.isSecureContext
      ? "Ta brskalnik ne podpira Push obvestil."
      : "Za Push obvestila odpri PWA prek HTTPS naslova.";
    toggle.disabled = true;
    test.hidden = true;
    return;
  }
  const registration = await navigator.serviceWorker.ready;
  currentPushSubscription = await registration.pushManager.getSubscription();
  toggle.disabled = Notification.permission === "denied";
  if (currentPushSubscription) {
    status.textContent = "Obvestila so vključena na tej napravi.";
    toggle.textContent = "Izključi obvestila";
    toggle.dataset.enabled = "true";
    test.hidden = false;
  } else if (Notification.permission === "denied") {
    status.textContent = "Dovoljenje je blokirano v nastavitvah brskalnika.";
    toggle.textContent = "Obvestila so blokirana";
    toggle.dataset.enabled = "false";
    test.hidden = true;
  } else {
    status.textContent = "Obvestila na tej napravi še niso vključena.";
    toggle.textContent = "Vključi obvestila";
    toggle.dataset.enabled = "false";
    test.hidden = true;
  }
}

async function openSettings() {
  const modal = document.querySelector("#settings-modal");
  const form = modal.querySelector("[data-settings-form]");
  if (!modal.open) modal.showModal();
  form.classList.add("saving");
  try {
    settingsCache = await jsonFetch("/api/settings");
    form.elements.sync_interval_minutes.value = settingsCache.sync_interval_minutes;
    ["notify_other", "notify_invoice", "notify_payment_unmatched", "notify_payment_matched"].forEach((name) => {
      form.elements[name].checked = Boolean(settingsCache[name]);
    });
    await refreshPushStatus();
  } catch (_) {
    showToast("Nastavitev ni bilo mogoče naložiti.");
  } finally {
    form.classList.remove("saving");
  }
}

async function saveSettings(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const button = form.querySelector(".settings-save");
  button.disabled = true;
  const payload = {
    sync_interval_minutes: Number(form.elements.sync_interval_minutes.value),
    notify_other: form.elements.notify_other.checked,
    notify_invoice: form.elements.notify_invoice.checked,
    notify_payment_unmatched: form.elements.notify_payment_unmatched.checked,
    notify_payment_matched: form.elements.notify_payment_matched.checked,
  };
  try {
    settingsCache = await jsonFetch("/api/settings", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
    });
    document.querySelector("#settings-modal").close();
    showToast("Nastavitve so shranjene.", "success");
  } catch (_) {
    showToast("Nastavitev ni bilo mogoče shraniti.");
  } finally {
    button.disabled = false;
  }
}

async function sendPushTest() {
  if (!currentPushSubscription) return;
  const result = await jsonFetch("/api/push/test", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ endpoint: currentPushSubscription.endpoint }),
  });
  if (!result.ok) showToast("Testnega obvestila ni bilo mogoče poslati.");
}

async function togglePushSubscription(event) {
  const button = event.currentTarget;
  button.disabled = true;
  try {
    const registration = await navigator.serviceWorker.ready;
    currentPushSubscription = await registration.pushManager.getSubscription();
    if (currentPushSubscription) {
      await jsonFetch("/api/push/subscribe", {
        method: "DELETE", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ endpoint: currentPushSubscription.endpoint }),
      });
      await currentPushSubscription.unsubscribe();
      currentPushSubscription = null;
      showToast("Obvestila na tej napravi so izključena.");
    } else {
      const permission = await Notification.requestPermission();
      if (permission !== "granted") {
        showToast("Dovoljenje za obvestila ni bilo odobreno.");
        return;
      }
      currentPushSubscription = await registration.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlBase64ToUint8Array(settingsCache.vapid_public_key),
      });
      await jsonFetch("/api/push/subscribe", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(currentPushSubscription.toJSON()),
      });
      await sendPushTest();
    }
  } catch (_) {
    showToast("Nastavitve obvestil ni bilo mogoče spremeniti.");
  } finally {
    button.disabled = false;
    await refreshPushStatus();
  }
}

function detailHtml(item) {
  const payment = item.archived ? "archived" : item.payment_status;
  const attachments = item.attachments || [];
  const partnerPayments = item.partner_payments || [];
  return `<article class="detail">
    <h1 class="detail-title">${escapeHtml(item.subject)}</h1>
    <dl><dt>Od</dt><dd>${escapeHtml(item.original_sender || "Pošiljatelja ni mogoče razbrati.")}</dd><dt>Datum</dt><dd>${escapeHtml(String(item.received_at).slice(0, 16).replace("T", " "))}</dd></dl>
    <form class="status-form autosave" data-status-form>
      <label>Vrsta<select name="category"><option value="other" ${item.category === "other" ? "selected" : ""}>Ostalo</option><option value="invoice" ${item.category === "invoice" ? "selected" : ""}>Račun</option></select></label>
      <label>Plačilo<select name="payment_status"><option value="unpaid" ${payment === "unpaid" ? "selected" : ""}>Neplačano</option><option value="paid" ${payment === "paid" ? "selected" : ""}>Plačano</option><option value="archived" ${payment === "archived" ? "selected" : ""}>Arhiv</option></select></label>
    </form>
    <div class="paid-time" ${payment !== "paid" || !item.paid_at_display ? "hidden" : ""}>Plačano ${escapeHtml(item.paid_at_display)}</div>
    <section class="invoice-data" ${item.category !== "invoice" ? "hidden" : ""}>
      <h2>Podatki računa</h2><div class="amount">${formatAmount(item.invoice_amount)}</div>
      <dl><dt>Partner</dt><dd>${escapeHtml(item.invoice_partner)}</dd><dt>Naslov</dt><dd>${escapeHtml([item.invoice_partner_street, item.invoice_partner_city].filter(Boolean).join(", "))}</dd>
      <dt>Rok</dt><dd>${escapeHtml(item.invoice_due_date || "–")}</dd><dt>Namen</dt><dd>${escapeHtml(item.invoice_purpose || "–")}</dd>
      <dt>Sklic</dt><dd>${escapeHtml(item.invoice_reference || "–")}</dd><dt>IBAN</dt><dd>${escapeHtml(item.invoice_iban || "–")}</dd><dt>Vir</dt><dd>${escapeHtml(item.invoice_source || "–")}</dd></dl>
      <div class="detail-qr-actions">
        <button class="qr-button ${item.qr_viewed_at ? "is-used" : ""}" data-qr-view type="button">▦ <span>QR koda</span></button>
        <button class="qr-button ${item.qr_downloaded_at ? "is-used" : ""}" data-qr-download type="button">↓ <span>QR koda</span></button>
      </div>
    </section>
    ${attachments.length ? `<div class="attachment-heading"><h2>Priloge</h2><fieldset class="attachment-mode"><label><input type="radio" name="attachment-mode" value="view" checked><span>Odpri</span></label><label><input type="radio" name="attachment-mode" value="download"><span>Prenesi</span></label></fieldset></div>
      <div class="attachments">${attachments.map((attachment) => `<a href="/attachments/${attachment.id}?mode=view" data-attachment-id="${attachment.id}" data-attachment-name="${escapeHtml(attachment.original_name)}" data-viewable="${attachment.viewable}">📎 ${escapeHtml(attachment.original_name)} <small>(${Math.round(attachment.size / 1024)} KB)</small></a>`).join("")}</div>` : ""}
    <section class="detail-partner-history" data-detail-partner-history ${item.category !== "invoice" ? "hidden" : ""}>
      <h2>Zadnje 3 transakcije</h2>
      <div data-detail-partner-history-list>${partnerPayments.length
        ? partnerPayments.map(partnerPaymentHtml).join("")
        : `<div class="stats-empty">Za tega partnerja še ni plačil.</div>`}</div>
    </section>
    <section class="email-content"><h2>Vsebina</h2>${item.has_html_body ? `<iframe class="email-frame" sandbox="allow-same-origin" scrolling="no" src="/emails/${item.id}/html" title="Vsebina e-pošte"></iframe>` : `<pre>${escapeHtml(item.text_body || "Sporočilo nima prikazljive vsebine.")}</pre>`}</section>
  </article>`;
}

async function renderDetail(id) {
  ensureSpaViews();
  const token = ++renderToken;
  const tabs = app.querySelector("#spa-tabs");
  const listView = app.querySelector("#spa-list-view");
  const statsView = app.querySelector("#spa-stats-view");
  const detailView = app.querySelector("#spa-detail-view");
  tabs.hidden = false;
  listView.hidden = true;
  statsView.hidden = true;
  detailView.hidden = false;
  detailView.innerHTML = `<div class="spa-loading">Nalagam …</div>`;
  window.scrollTo(0, 0);
  try {
    const item = await jsonFetch(`/api/emails/${id}`);
    if (token !== renderToken || history.state?.page !== "detail" || history.state?.id !== id) return;
    currentDetail = item;
    setCountsEverywhere(item.counts);
    updateListChrome("detail", item.counts, null);
    optimisticallySetRead(id, true);
    updateItemEverywhere(item);
    detailView.innerHTML = detailHtml(item);
    document.title = `${item.subject} · Moji eRačuni`;
    bindDetailEvents(item);
  } catch (_) { showError(() => renderDetail(id), detailView); }
}

function bindDetailEvents(item) {
  const form = app.querySelector("[data-status-form]");
  form?.querySelectorAll("select").forEach((select) => select.addEventListener("change", () => saveStatus(item, form)));
  const qrTitle = `${item.invoice_partner || "Račun"} · ${formatAmount(item.invoice_amount)}`;
  app.querySelector("#spa-detail-view [data-qr-view]")?.addEventListener("click", (event) => {
    openQr(item.id, event.currentTarget, qrTitle);
  });
  app.querySelector("#spa-detail-view [data-qr-download]")?.addEventListener("click", (event) => {
    downloadQr(item.id, event.currentTarget);
  });
  setupDetailAttachments();
  setupEmailFrame();
}

async function refreshDetailPartnerHistory(item) {
  const section = app.querySelector("[data-detail-partner-history]");
  const list = section?.querySelector("[data-detail-partner-history-list]");
  if (!section || !list) return;
  section.hidden = item.category !== "invoice";
  if (section.hidden) return;
  try {
    const data = await jsonFetch(`/api/emails/${item.id}/partner-payments`);
    item.partner_payments = data.items;
    list.innerHTML = data.items.length
      ? data.items.map(partnerPaymentHtml).join("")
      : `<div class="stats-empty">Za tega partnerja še ni plačil.</div>`;
  } catch (_) {}
}

async function saveStatus(item, form) {
  const previous = { ...item };
  const values = new FormData(form);
  const selectedPayment = values.get("payment_status");
  item.category = String(values.get("category"));
  item.archived = selectedPayment === "archived";
  if (!item.archived) item.payment_status = String(selectedPayment);
  if (selectedPayment === "unpaid") item.paid_at_display = "";
  adjustCountsForChange(previous, item);
  updateItemEverywhere(item);
  form.classList.add("saving");
  form.classList.remove("saved", "save-error");
  try {
    const response = await jsonFetch(`/emails/${item.id}/update`, {
      method: "POST", body: new FormData(form), headers: { "X-Requested-With": "fetch" },
    });
    Object.assign(item, response.item || {
      category: response.category,
      payment_status: response.payment_status === "archived" ? item.payment_status : response.payment_status,
      archived: response.archived,
      paid_at_display: response.paid_at,
    });
    setCountsEverywhere(response.counts);
    updateItemEverywhere(item);
    form.classList.remove("saving"); form.classList.add("saved");
    window.setTimeout(() => form.classList.remove("saved"), 900);
    const invoiceData = app.querySelector(".invoice-data");
    if (invoiceData) invoiceData.hidden = item.category !== "invoice";
    void refreshDetailPartnerHistory(item);
    const paidTime = app.querySelector(".paid-time");
    if (paidTime) { paidTime.hidden = item.archived || item.payment_status !== "paid" || !item.paid_at_display; paidTime.textContent = item.paid_at_display ? `Plačano ${item.paid_at_display}` : ""; }
  } catch (_) {
    const failed = { ...item };
    Object.assign(item, previous);
    adjustCountsForChange(failed, item);
    updateItemEverywhere(item);
    form.classList.remove("saving"); form.classList.add("save-error"); showToast("Spremembe ni bilo mogoče shraniti.");
  }
}

function setupDetailAttachments() {
  const saved = localStorage.getItem("attachment-mode");
  const savedRadio = app.querySelector(`input[name="attachment-mode"][value="${saved}"]`);
  if (savedRadio) savedRadio.checked = true;
  app.querySelectorAll('input[name="attachment-mode"]').forEach((radio) => radio.addEventListener("change", () => {
    if (radio.checked) localStorage.setItem("attachment-mode", radio.value);
  }));
  app.querySelectorAll("[data-attachment-id]").forEach((link) => link.addEventListener("click", (event) => {
    const mode = app.querySelector('input[name="attachment-mode"]:checked')?.value || "view";
    const id = link.dataset.attachmentId;
    if (mode === "download") { event.preventDefault(); triggerDownload(`/attachments/${id}?mode=download`); return; }
    if (link.dataset.viewable !== "true") {
      event.preventDefault(); const modal = document.querySelector("#attachment-modal");
      modal.querySelector(".download-attachment").href = `/attachments/${id}?mode=download`; modal.showModal();
      return;
    }
    event.preventDefault();
    showAttachmentViewer({ id, name: link.dataset.attachmentName || "Priloga" });
  }));
}

function showAttachmentViewer(attachment, addHistory = true) {
  const viewer = document.querySelector("#attachment-viewer");
  viewer.querySelector("strong").textContent = attachment.name || "Priloga";
  viewer.querySelector("[data-viewer-download]").href = `/attachments/${attachment.id}?mode=download`;
  if (!viewer.open) viewer.showModal();
  if (addHistory) {
    history.pushState(
      { ...history.state, overlay: "attachment", attachment },
      "",
      `${location.pathname}${location.search}#attachment`,
    );
  }
  viewer.querySelector("iframe").contentWindow.location.replace(`/attachments/${attachment.id}/preview`);
}

function closeAttachmentViewer(useHistory = true) {
  const viewer = document.querySelector("#attachment-viewer");
  if (!viewer.open) return;
  if (useHistory && history.state?.overlay === "attachment") {
    history.back();
    return;
  }
  viewer.close();
}

function setupAttachmentViewer() {
  const viewer = document.querySelector("#attachment-viewer");
  viewer.querySelector("[data-viewer-close]").addEventListener("click", () => closeAttachmentViewer());
  viewer.addEventListener("cancel", (event) => {
    event.preventDefault();
    closeAttachmentViewer();
  });
}

function setupEmailFrame() {
  const frame = app.querySelector(".email-frame"); if (!frame) return;
  const resize = () => { try { const doc = frame.contentDocument; const height = Math.max(doc?.body?.scrollHeight || 0, doc?.documentElement?.scrollHeight || 0); if (height) frame.style.height = `${height + 4}px`; } catch (_) {} };
  frame.addEventListener("load", () => { resize(); [300, 1000, 2500].forEach((delay) => setTimeout(resize, delay)); });
  window.addEventListener("resize", resize, { once: true });
}

function triggerDownload(url) {
  const link = document.createElement("a"); link.href = url; link.download = ""; document.body.appendChild(link); link.click(); link.remove();
}

async function markQr(id, action, button) {
  button.classList.add("is-used");
  listCache.forEach((data) => { const item = data.items.find((candidate) => candidate.id === id); if (item) item[action === "view" ? "qr_viewed_at" : "qr_downloaded_at"] = new Date().toISOString(); });
  try { await jsonFetch(`/emails/${id}/qr-action/${action}`, { method: "POST" }); } catch (_) {}
}

function openQr(id, button, title) {
  markQr(id, "view", button); const modal = document.querySelector("#qr-modal"); const image = modal.querySelector("#qr-image"); const loader = modal.querySelector(".qr-loader");
  modal.querySelector("#qr-title").textContent = title; loader.hidden = false; image.hidden = true;
  image.onload = () => { loader.hidden = true; image.hidden = false; }; image.onerror = () => { loader.textContent = "QR kode ni bilo mogoče pripraviti."; };
  image.src = `/emails/${id}/qr.png?t=${Date.now()}`; modal.showModal();
}

function downloadQr(id, button) { markQr(id, "download", button); triggerDownload(`/emails/${id}/qr-download.png`); }

function closeDialogsOnBackdrop() {
  document.querySelectorAll("dialog").forEach((modal) => {
    if (modal.id === "attachment-viewer") return;
    modal.querySelector(".modal-close")?.addEventListener("click", () => modal.close());
    modal.addEventListener("click", (event) => { if (event.target === modal) modal.close(); });
  });
}

function renderRoute(route, options = {}) {
  if (route.page === "detail") renderDetail(route.id);
  else renderList(route.view, {
    preferCache: options.preferCache, restoreY: route.scrollY || 0, partnerKey: route.partnerKey || "",
  });
}

function navigateFromNotification(rawUrl) {
  const url = new URL(rawUrl || "/", location.origin);
  if (url.origin !== location.origin) return;
  const target = `${url.pathname}${url.search}`;
  const current = `${location.pathname}${location.search}`;
  if (target !== current) history.pushState({}, "", target);
  const route = routeFromLocation();
  history.replaceState({ ...route, scrollY: 0 }, "", target);
  renderRoute(route);
}

if ("serviceWorker" in navigator) {
  navigator.serviceWorker.addEventListener("message", (event) => {
    if (event.data?.type === "notification-navigation") navigateFromNotification(event.data.url);
  });
}

window.addEventListener("popstate", (event) => {
  const route = event.state || routeFromLocation();
  const viewer = document.querySelector("#attachment-viewer");
  if (route.overlay === "attachment" && route.attachment) {
    showAttachmentViewer(route.attachment, false);
    return;
  }
  if (viewer.open) {
    closeAttachmentViewer(false);
    return;
  }
  renderRoute(route, { preferCache: route.page === "list" });
});

document.querySelector("[data-home]").addEventListener("click", () => navigateList("other"));
document.querySelector("[data-global-sync]").addEventListener("click", syncNow);
document.querySelector("[data-open-log]").addEventListener("click", openLog);
document.querySelector("[data-open-settings]").addEventListener("click", openSettings);
document.querySelector("[data-settings-form]").addEventListener("submit", saveSettings);
document.querySelector("[data-toggle-push]").addEventListener("click", togglePushSubscription);
document.querySelector("[data-test-push]").addEventListener("click", () => {
  void sendPushTest().catch(() => showToast("Testnega obvestila ni bilo mogoče poslati."));
});
document.querySelector("[data-load-more-logs]").addEventListener("click", () => loadLogs(false));
closeDialogsOnBackdrop();
setupAttachmentViewer();

const initialRoute = routeFromLocation();
history.replaceState({ ...initialRoute, scrollY: 0 }, "", location.href);
renderRoute(history.state);

window.setInterval(async () => {
  if (document.hidden || history.state?.page !== "list") return;
  const view = history.state.view; const y = window.scrollY;
  if (view === "stats") {
    try {
      const data = await fetchStats();
      if (history.state?.page === "list" && history.state.view === "stats") renderStatsData(data, y);
    } catch (_) {}
    return;
  }
  const previous = listCache.get(view);
  try {
    const data = await fetchList(view);
    if (history.state?.page === "list" && history.state.view === view) {
      if (sameItems(previous, data)) updateListChrome(view, data.counts, data.sync);
      else renderListData(data, y);
    }
  } catch (_) {}
}, 30000);

if ("serviceWorker" in navigator) window.addEventListener("load", () => navigator.serviceWorker.register("/service-worker.js").catch(() => {}));
