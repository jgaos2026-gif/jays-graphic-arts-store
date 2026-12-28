/* Jay's Graphic Arts — public storefront app (v1.2). Talks to /api/*.
   PUBLIC SIDE ONLY: there is no owner login, link, or view anywhere
   in this file — the owner console lives at its own unguessable
   route (see server.py OWNER_PATH) and is not referenced here.
   Tokens in localStorage in v1; a packaged phone app must move them
   to secure storage. Payment links come from the server per Stripe
   mode; a link of "not_configured" is shown as unavailable, never
   replaced with a test link. Offline: the catalog renders from the
   last saved copy, marked STALE with its timestamp; orders, signups
   and proof approvals queue in the outbox (see outbox.js) and sync
   on reconnect — never claimed as done before the server confirms. */
const $ = (s) => document.querySelector(s);
function esc(s){ return String(s == null ? "" : s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;").replace(/'/g,"&#39;"); }
const money = (c) => "$" + (c / 100).toFixed(2);
/* Dollar amounts: accept "$1,000.50", "1,000.50" and "50" — strip
   "$", commas and spaces, then convert dollars to cents. Refuses
   anything that is not a number, with a plain-words error. */
function dollarsToCents(raw, label){
  const t = String(raw == null ? "" : raw).trim().replace(/\$/g, "").replace(/,/g, "").trim();
  if(!/^\d+(\.\d{1,2})?$/.test(t)) throw new Error((label || "Amount") + " must be a dollar amount, like 50.00 — no letters, no extra symbols.");
  return Math.round(parseFloat(t) * 100);
}
/* Every failure says what happened AND what to do next. */
function hintFor(msg){
  const m = String(msg || "");
  if(m.indexOf("already exists") !== -1) return m + " Sign in below instead of creating a second account.";
  if(m.indexOf("wrong password") !== -1) return m + " Check the password and try again.";
  if(m.indexOf("no account") !== -1) return m + " Create an account above first, or check the email spelling.";
  if(m.indexOf("unknown discount code") !== -1) return m + " Check the code and try again, or leave it blank for full price.";
  if(m.indexOf("tell us what you need") !== -1) return m + " Pick a package or a service above, or write a brief.";
  if(m.indexOf("sign in first") !== -1) return m + " Sign in on the Account tab first.";
  return m;
}
let CATALOG = null;
let CATALOG_STALE_AT = null;
let STRIPE_MODE = "not_configured";
let clientToken = localStorage.getItem("jga_client_token") || "";
let briefFileName = "";

async function api(path, body, token) {
  const r = await fetch(path, {
    method: body === undefined ? "GET" : "POST",
    headers: Object.assign({"Content-Type": "application/json"},
      token ? {"Authorization": "Bearer " + token} : {}),
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await r.json();
  if (!r.ok) throw new Error(data.error || ("request failed: " + r.status));
  return data;
}

function show(view) {
  ["store", "orders", "account"].forEach((v) => {
    document.getElementById("view-" + v).classList.toggle("hidden", v !== view);
    document.querySelector('nav button[data-view="' + v + '"]').classList.toggle("active", v === view);
  });
  if (view === "orders") renderOrders();
  if (view === "account") renderAccount();
}
document.querySelectorAll("nav button").forEach((b) =>
  b.addEventListener("click", () => show(b.dataset.view)));

async function refreshStripeNotice() {
  try {
    const h = await api("/api/health");
    STRIPE_MODE = h.stripe_mode;
    const el = $("#stripe-notice");
    if (h.stripe_mode === "live") {
      el.innerHTML = "<b>Stripe is LIVE.</b> Real payments — pay only through the links on this page.";
    } else if (h.stripe_mode === "test") {
      el.innerHTML = "<b>Stripe is in TEST MODE.</b> No real money moves.";
    } else {
      el.innerHTML = "<b>Stripe is not set up yet.</b> Payment links are unavailable until the owner finishes setup. You can still place an order — the owner will send a payment link.";
    }
  } catch (e) {
    $("#stripe-notice").innerHTML = "<b>Could not reach the store.</b> You are seeing the saved storefront — ordering and payments need a connection.";
  }
}

function payButtons(p) {
  const tag = STRIPE_MODE === "test" ? " (test)" : "";
  // A "not_configured" slot contributes no button; the notice below
  // is emitted ONCE per package, however many slots are unconfigured
  // (a project package has three — full / deposit / balance).
  let unconfigured = false;
  const link = (url, label) => {
    if (url === "not_configured") {
      unconfigured = true;
      return "";
    }
    if (!url) return "";
    return `<a class="btn" href="${url}" target="_blank" rel="noopener">${label}${tag}</a>`;
  };
  if (!p.full_link && !p.deposit_link && !p.balance_link) {
    return `<p class="muted">${p.stripe_note || "Order in-app; the owner bills this from the Stripe Dashboard."}</p>`;
  }
  const firstMonth = p.first_month_cents != null ? p.first_month_cents : Math.round(p.price_cents / 2);
  const depositLabel = p.billing === "monthly"
    ? "Pay first month " + money(firstMonth) + " — Stripe"
    : "Pay 35% deposit — Stripe";
  return link(p.full_link, "Pay in full — Stripe")
       + link(p.deposit_link, depositLabel)
       + link(p.balance_link, "Pay 65% balance — Stripe")
       + (unconfigured ? `<p class="muted">Payment link not set up yet — place your order and the owner will send a payment link.</p>` : "");
}

async function renderStore() {
  try {
    CATALOG = await api("/api/public");
    CATALOG_STALE_AT = null;
    try { localStorage.setItem("jga_catalog_cache", JSON.stringify({at: new Date().toISOString(), data: CATALOG})); } catch (e) {}
  } catch (e) {
    // Offline: render the last saved catalog, clearly marked STALE
    // with its timestamp, instead of a dead page. First-ever visit
    // with no cache has nothing to show — say so plainly.
    try {
      const saved = JSON.parse(localStorage.getItem("jga_catalog_cache") || "null");
      if (saved && saved.data) { CATALOG = saved.data; CATALOG_STALE_AT = saved.at; }
    } catch (e2) {}
    if (!CATALOG) {
      $("#view-store").innerHTML = `<div class="card"><h2>Store unavailable offline</h2>
      <p>We could not load the catalog — check your connection and reload. Your orders are safe on the server.</p></div>`;
      return;
    }
  }
  STRIPE_MODE = CATALOG.stripe.mode;
  const el = $("#view-store");
  const byFamily = {};
  CATALOG.services.forEach((s) => {
    (byFamily[s.family] = byFamily[s.family] || []).push(s);
  });
  let h = CATALOG_STALE_AT
    ? `<div class="card"><p style="color:#e8c85a"><b>Offline — STALE catalog, saved ${CATALOG_STALE_AT}.</b> Prices may be out of date; ordering is saved on this phone and sends when you are back online. Payments never complete offline.</p></div>`
    : ``;
  h += `<div class="card"><h2>How ordering works</h2>
    <p><b>1. Pick a package or service</b> — or just tell us what you need in your own words.</p>
    <p><b>2. Brief us by prompt or upload</b> — type a description, or attach a file (a sketch, a photo, an old logo) and add a few words.</p>
    <p><b>3. Pay to start</b> — project packages 35% deposit, monthly packages first month half off. Balance before final clean files (project packages only).</p>
    <p><b>4. We design, then send a MOCK-DRAFT proof.</b> Nothing is final until you approve it.</p>
    <p><b>5. Approve the proof + pay the balance, and the clean files are yours</b> — outright, no watermark, no strings.</p>
    <p class="muted">Terms: ${CATALOG.terms}</p></div>`;

  h += `<div class="card" id="packages"><h2>Packages</h2>`;
  CATALOG.packages.forEach((p) => {
    h += `<div class="pkg"><h3>${p.name}</h3><div class="price">${money(p.price_cents)}${p.billing === "monthly" ? " / month" : ""}</div>
      <p class="muted">${p.blurb}${p.revisions ? " " + p.revisions + " revision rounds." : ""}</p>
      ${p.billing === "monthly"
        ? `<p class="muted">First month <b>${money(p.first_month_cents != null ? p.first_month_cents : Math.round(p.price_cents / 2))}</b> (half off), then ${money(p.price_cents)}/month. No balance — the owner bills the subscription from the Stripe Dashboard.</p>`
        : `<p class="muted">Deposit 35%: <b>${money(Math.round(p.price_cents * 0.35))}</b> to start &middot; balance ${money(p.price_cents - Math.round(p.price_cents * 0.35))} before final clean files.</p>`}`;
    h += payButtons(p);
    h += `<button class="btn ghost" onclick="orderPackage('${p.id}')">Order this package</button></div>`;
  });
  h += `<p class="muted">Artists on Talent Agent Plus: Starter gets 30% off (code ARTIST30), Pro 40% off (ARTIST40), Full Label 50% off (ARTIST50) — enter your code when you order.</p></div>`;

  h += `<div class="card"><h2>Services</h2>`;
  Object.keys(byFamily).forEach((fam) => {
    h += `<h3>${fam}</h3>`;
    byFamily[fam].forEach((s) => {
      h += `<p><b>${s.name}</b> ${s.from_cents ? "&mdash; from " + money(s.from_cents) : "&mdash; quoted up front"}<br><span class="muted">${s.blurb}</span>
        <button class="btn ghost" onclick="orderService('${s.id}')">Order</button></p>`;
    });
  });
  h += `</div>`;

  h += `<div class="card"><h2>Print, by Vistaprint</h2>
    <p>Business cards, flyers, posters, event tickets, postcards, brochures — printed by Vistaprint and delivered to you.</p>
    <p class="muted"><b>Pricing:</b> ${CATALOG.vistaprint.formula}. ${CATALOG.vistaprint.note}</p>
    <label>Vistaprint cost (dollars, from the Vistaprint quote)</label>
    <input id="vp-cost" type="number" step="0.01" min="0" placeholder="e.g. 50.00">
    <label>Delivery (dollars, Vistaprint shipping)</label>
    <input id="vp-delivery" type="number" step="0.01" min="0" placeholder="e.g. 8.00">
    <button class="btn" onclick="vpQuote()">Calculate my price</button>
    <div id="vp-result"></div></div>`;

  h += `<div class="card"><h2>Place an order</h2><div id="order-form">
    <p class="muted">Sign in as a client first (Account tab), then pick a package or service above — or order here.</p>
    <label>Package</label><select id="ord-package"><option value="">— none —</option>${CATALOG.packages.map((p) => `<option value="${p.id}">${p.name} — ${money(p.price_cents)}${p.billing === "monthly" ? "/mo" : ""}</option>`).join("")}</select>
    <label>Service</label><select id="ord-service"><option value="">— none —</option>${CATALOG.services.map((s) => `<option value="${s.id}">${s.name}</option>`).join("")}</select>
    <label>Print product</label><select id="ord-print"><option value="">— none —</option>${CATALOG.print_products.map((p) => `<option value="${p.id}">${p.name}</option>`).join("")}</select>
    <label>Your brief — tell us what you need (prompt)</label>
    <textarea id="ord-brief" rows="3" placeholder="e.g. A logo for my barbershop, bold and clean, black and gold."></textarea>
    <label>Or upload a file with your brief (sketch, photo, old logo)</label>
    <input id="ord-file" type="file" onchange="briefFilePicked(this)">
    <div id="ord-file-note" class="muted"></div>
    <label>Discount code (artists: ARTIST30 / ARTIST40 / ARTIST50)</label>
    <input id="ord-discount" placeholder="Optional — leave blank for full price">
    <button class="btn" onclick="placeOrder()">Place order</button>
    <div id="ord-result"></div></div></div>`;
  el.innerHTML = h;
}

function briefFilePicked(input) {
  const f = input.files && input.files[0];
  if (!f) { briefFileName = ""; $("#ord-file-note").innerHTML = ""; return; }
  briefFileName = f.name;
  $("#ord-file-note").innerHTML = "Attached: <b>" + esc(f.name) + "</b> (" + Math.round(f.size / 1024) + " KB). The file name is recorded on your order — send the original file to the owner with your order number so it can be used in the design.";
}

async function vpQuote() {
  let cost, del;
  try {
    cost = dollarsToCents($("#vp-cost").value, "Vistaprint cost");
    del = dollarsToCents($("#vp-delivery").value, "Delivery");
  } catch (e) { $("#vp-result").innerHTML = `<p style="color:#e06c5a">${esc(e.message)}</p>`; return; }
  try {
    const q = await api("/api/vistaprint/quote", {vistaprint_cost_cents: cost, delivery_cents: del});
    $("#vp-result").innerHTML = `<table>
      <tr><td>Vistaprint cost</td><td>${money(q.vistaprint_cost_cents)}</td></tr>
      <tr><td>Product (+20%)</td><td>${money(q.product_cents)}</td></tr>
      <tr><td>Delivery (at cost)</td><td>${money(q.delivery_cents)}</td></tr>
      <tr><td>Subtotal</td><td>${money(q.subtotal_cents)}</td></tr>
      <tr><td>Final markup (+5%)</td><td>${money(q.final_markup_cents)}</td></tr>
      <tr><td><b>Your price</b></td><td><b>${money(q.total_cents)}</b></td></tr></table>`;
  } catch (e) { $("#vp-result").innerHTML = `<p style="color:#e06c5a">${esc(e.message)}</p>`; }
}

function orderPackage(id) {
  if (!clientToken) { show("account"); return; }
  $("#ord-package").value = id; $("#ord-service").value = ""; $("#ord-print").value = "";
  document.getElementById("order-form").scrollIntoView();
}
function orderService(id) {
  if (!clientToken) { show("account"); return; }
  $("#ord-service").value = id; $("#ord-package").value = ""; $("#ord-print").value = "";
  document.getElementById("order-form").scrollIntoView();
}

async function placeOrder() {
  if (!clientToken) { $("#ord-result").innerHTML = "<p>Sign in as a client first (Account tab).</p>"; return; }
  let brief = $("#ord-brief").value;
  if (briefFileName) {
    brief = (brief ? brief + "\n" : "") + "[uploaded file: " + briefFileName + "]";
  }
  const body = {
    package_id: $("#ord-package").value || undefined,
    service_id: $("#ord-service").value || undefined,
    print_product_id: $("#ord-print").value || undefined,
    brief: brief,
    discount_code: ($("#ord-discount").value || "").trim() || undefined,
  };
  try {
    const o = await JgaOutbox.sendOrQueue("order.create", "/api/orders", body, clientToken);
    const pricing = o.quote_pending
      ? "Your order is in. The owner will verify the supplier quote and send your price before work starts."
      : o.billing === "monthly"
        ? `First month ${money(o.price_cents)} (half off), then ${money(o.full_price_cents)}/month${o.discount_code ? " (discount " + o.discount_code + " applied)" : ""}. First month ${money(o.deposit_cents)} to start — no balance.`
        : `${money(o.price_cents)}${o.discount_code ? " (discount " + o.discount_code + " applied)" : ""}. Deposit 35%: ${money(o.deposit_cents)} to start.`;
    $("#ord-result").innerHTML = `<p>Order <b>${esc(o.order_id)}</b> placed — ${esc(o.title)}. ${pricing} We will send you a MOCK-DRAFT proof, and clean files release only after approval and cleared final payment.</p>`;
  } catch (e) {
    // Queued offline: the message says PENDING, never "placed".
    $("#ord-result").innerHTML = `<p style="color:#e8c85a">${esc(hintFor(e.message))}</p>`;
  }
}

function renderAccount() {
  const el = $("#view-account");
  el.innerHTML = `<div class="card"><h2>Client account</h2>
    ${clientToken ? `<p>Signed in as a client. <button class="btn ghost" onclick="clientLogout()">Sign out</button></p>` : `
    <h3>Create an account</h3>
    <p class="muted">One account per email. Your orders, proofs, and payments live here — and only you see them.</p>
    <label>Name</label><input id="su-name" placeholder="Your name">
    <label>Email</label><input id="su-email" placeholder="you@example.com">
    <label>Password (8+ characters)</label><input id="su-pass" type="password">
    <button class="btn" onclick="clientSignup()">Create account</button>
    <h3>Sign in</h3>
    <label>Email</label><input id="si-email" placeholder="you@example.com">
    <label>Password</label><input id="si-pass" type="password">
    <button class="btn" onclick="clientSignin()">Sign in</button>
    <div id="acct-msg"></div>`}</div>`;
}
async function clientSignup() {
  try {
    await JgaOutbox.sendOrQueue("client.signup", "/api/clients", {name: $("#su-name").value.trim(), email: $("#su-email").value.trim(), password: $("#su-pass").value}, "");
    $("#acct-msg").innerHTML = "<p>Account created — now sign in below.</p>";
  } catch (e) { $("#acct-msg").innerHTML = `<p style="color:${e.queued ? "#e8c85a" : "#e06c5a"}">${esc(hintFor(e.message))}</p>`; }
}
async function clientSignin() {
  try {
    const r = await api("/api/login-client", {email: $("#si-email").value.trim(), password: $("#si-pass").value});
    clientToken = r.token; localStorage.setItem("jga_client_token", clientToken);
    renderAccount(); show("orders");
  } catch (e) { $("#acct-msg").innerHTML = `<p style="color:#e06c5a">${esc(hintFor(e.message))}</p>`; }
}
function clientLogout() {
  if (clientToken) api("/api/logout", {}, clientToken).catch(() => {});
  clientToken = ""; localStorage.removeItem("jga_client_token"); renderAccount();
}

/* One order's price line. Monthly orders show the first-month
   half-off price and the regular monthly price, with no balance
   line (balance is 0); project orders show price / 35% deposit /
   balance, unchanged. */
function orderPricingLine(o) {
  if (o.price_cents == null) return `Price awaiting owner quote`;
  if (o.billing === "monthly") {
    return `First month ${money(o.price_cents)} (half off), then ${money(o.full_price_cents)}/month${o.discount_code ? " (discount " + o.discount_code + " applied)" : ""} &middot; first month ${o.deposit_cents == null ? "—" : money(o.deposit_cents)} ${o.deposit_paid ? "(paid)" : "(due)"}`;
  }
  return `Price ${money(o.price_cents)}${o.discount_code ? " (discount " + o.discount_code + " applied)" : ""} &middot; deposit ${o.deposit_cents == null ? "—" : money(o.deposit_cents)} ${o.deposit_paid ? "(paid)" : "(due)"} &middot; balance ${o.balance_cents == null ? "—" : money(o.balance_cents)} ${o.balance_paid ? "(paid)" : "(due)"}`;
}

async function renderOrders() {
  const el = $("#view-orders");
  if (!clientToken) { el.innerHTML = `<div class="card"><p>Sign in as a client first (Account tab) to see your orders. You only ever see your own orders.</p></div>`; return; }
  try {
    const orders = await api("/api/orders", undefined, clientToken);
    if (!orders.length) { el.innerHTML = `<div class="card"><h2>My Orders</h2><p>No orders yet. Pick a package or service on the Store tab.</p></div>`; return; }
    el.innerHTML = `<div class="card"><h2>My Orders</h2>` + orders.map((o) => `
      <div class="pkg"><h3>${esc(o.title)}</h3>
      <p><span class="tag">${esc(o.order_id)}</span> <span class="state ${esc(o.state)}">${esc(o.state)}</span> &middot; proof: <b>${o.proof === "sent" ? "MOCK-DRAFT proof waiting for your approval" : o.proof}</b></p>
      <p class="muted">${esc(o.brief || "")}</p>
      <p>${orderPricingLine(o)}</p>
      ${o.vistaprint ? `<p class="muted">Vistaprint cost ${money(o.vistaprint.vistaprint_cost_cents)} +20% = ${money(o.vistaprint.product_cents)}, delivery ${money(o.vistaprint.delivery_cents)}, +5% = ${money(o.vistaprint.final_markup_cents)}, total ${money(o.vistaprint.total_cents)}</p>` : ""}
      ${o.proof === "sent" ? `<button class="btn" onclick="approveProof('${o.order_id}')">Approve this MOCK-DRAFT proof</button>` : ""}
      ${o.clean_files_released ? `<p><b>Clean files released — thank you!</b></p>` : ""}
      </div>`).join("") + `</div>`;
  } catch (e) { el.innerHTML = `<div class="card"><p style="color:#e06c5a">${esc(e.message)}</p></div>`; }
}
async function approveProof(oid) {
  try { await JgaOutbox.sendOrQueue("order.approve-proof", "/api/orders/" + oid + "/approve-proof", {}, clientToken); renderOrders(); }
  catch (e) { alert(e.message); }
}

/* Offline outbox: show the queue, and sync it whenever we are back
   online. A synced offline signup hands us its token (the account
   only exists after the sync), so adopt it here. */
function adoptSyncedSignup() {
  const results = (JgaOutbox.lastResults && JgaOutbox.lastResults()) || [];
  results.forEach((res) => {
    if (res.status === "synced" && res.kind === "client.signup" && res.result && res.result.token) {
      clientToken = res.result.token;
      localStorage.setItem("jga_client_token", clientToken);
      renderAccount(); show("orders");
    }
  });
}
function syncOutbox() {
  if (!navigator.onLine) return;
  JgaOutbox.sync(clientToken).then(() => { adoptSyncedSignup(); renderOrders(); }).catch(() => {});
}
window.addEventListener("online", syncOutbox);

/* Ask AVA — public chat, no sign-in. AVA answers from the public
   store (local brain); action demands are refused by the server and
   recorded as Decision Records. Replies are added with textContent,
   never innerHTML, so a visitor's words can never run as markup. */
async function askAva() {
  const input = document.getElementById("ava-input");
  const log = document.getElementById("ava-log");
  const brain = document.getElementById("ava-brain");
  if (!input || !log) return;
  const q = (input.value || "").trim();
  if (!q) { if (brain) brain.textContent = "Type a question first."; return; }
  const qEl = document.createElement("p");
  qEl.textContent = "You: " + q;
  log.appendChild(qEl);
  input.value = "";
  if (brain) brain.textContent = "AVA is thinking…";
  try {
    const r = await api("/api/ava/chat", {message: q});
    const aEl = document.createElement("p");
    aEl.textContent = "AVA: " + r.reply;
    log.appendChild(aEl);
    if (brain) brain.textContent = "Answered by " + r.brain + " · Shared memory: " + r.shared_memory;
  } catch (e) {
    const aEl = document.createElement("p");
    aEl.textContent = "AVA: " + hintFor(e.message);
    log.appendChild(aEl);
    if (brain) brain.textContent = "";
  }
}
(function () {
  const input = document.getElementById("ava-input");
  if (input) input.addEventListener("keydown", (e) => { if (e.key === "Enter") askAva(); });
})();

refreshStripeNotice();
renderStore();
JgaOutbox.render();
syncOutbox();
