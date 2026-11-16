/* Jay's Graphic Arts — owner console (v1.2). Served ONLY at the
   unguessable owner route; never linked from any public page.
   Owner-only: order management, cleared-payment recording, BCT
   Prove-it panel, 11VT reference rates. Tokens in localStorage in
   v1; a packaged phone app must move them to secure storage.
   Offline: the last successful dashboard payload is kept in
   sessionStorage and shown, clearly marked STALE with a timestamp,
   when the server cannot be reached. Order state changes queue in
   the outbox and sync on reconnect; a payment recorded offline
   queues as PENDING — never paid — and waits for owner review
   after reconnect (see outbox.js). */
const $ = (s) => document.querySelector(s);
const money = (c) => "$" + (c / 100).toFixed(2);
let ownerToken = localStorage.getItem("jga_owner_token") || "";
let STRIPE_MODE = "not_configured";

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

async function refreshStripeNotice() {
  try {
    const h = await api("/api/health");
    STRIPE_MODE = h.stripe_mode;
    const el = $("#stripe-notice");
    if (h.stripe_mode === "live") {
      el.innerHTML = "<b>Stripe is LIVE.</b> Record only payments made in live mode. A test-mode payment will be refused.";
    } else if (h.stripe_mode === "test") {
      el.innerHTML = "<b>Stripe is in TEST MODE.</b> Record only test-mode payments. A live-mode payment will be refused.";
    } else {
      el.innerHTML = "<b>Stripe is not configured.</b> Set STRIPE_SECRET_KEY in Render before recording payments — recording is refused until then.";
    }
  } catch (e) {
    $("#stripe-notice").innerHTML = "<b>Could not reach the server.</b> Showing saved data, if any — changes need a connection.";
  }
}

function renderOwner() {
  const el = $("#view-owner");
  el.innerHTML = `<div class="card"><h2>Owner</h2>
    ${ownerToken ? `<p>Signed in as owner. <button class="btn ghost" onclick="ownerLogout()">Sign out</button></p>
    <div id="owner-dash"><p>Loading&hellip;</p></div>
    <div id="owner-bct"><p>Loading proof-of-braid panel&hellip;</p></div>
    <div id="owner-rates"><p>Loading reference rates&hellip;</p></div>` : `
    <h3>First time? Set the owner password</h3>
    <label>Owner bootstrap token (from JGA_OWNER_SETUP_TOKEN in Render)</label><input id="ow-setup-token" type="password">
    <label>Owner password (8+ characters)</label><input id="ow-setup" type="password">
    <button class="btn" onclick="ownerSetup()">Set owner password</button>
    <h3>Sign in as owner</h3>
    <label>Owner password</label><input id="ow-pass" type="password">
    <button class="btn" onclick="ownerSignin()">Sign in</button>
    <div id="owner-msg"></div>`}`;
  if (ownerToken) { renderOwnerDash(); renderBctPanel(); renderRates(); }
}
async function ownerSetup() {
  try { await api("/api/setup-owner", {password: $("#ow-setup").value, setup_token: $("#ow-setup-token").value}); $("#owner-msg").innerHTML = "<p>Owner set — now sign in.</p>"; }
  catch (e) { $("#owner-msg").innerHTML = `<p style="color:#e06c5a">${e.message}</p>`; }
}
async function ownerSignin() {
  try {
    const r = await api("/api/login-owner", {password: $("#ow-pass").value});
    ownerToken = r.token; localStorage.setItem("jga_owner_token", ownerToken); renderOwner();
  } catch (e) { $("#owner-msg").innerHTML = `<p style="color:#e06c5a">${e.message}</p>`; }
}
function ownerLogout() {
  if (ownerToken) api("/api/logout", {}, ownerToken).catch(() => {});
  ownerToken = ""; localStorage.removeItem("jga_owner_token");
  sessionStorage.removeItem("jga_owner_dash");
  renderOwner();
}

function orderCard(o) {
  return `<div class="pkg"><h3>${o.title}</h3>
    <p><span class="tag">${o.order_id}</span> <span class="state ${o.state}">${o.state}</span> &middot; proof: <b>${o.proof}</b> &middot; client ${o.client_id}</p>
    <p class="muted">${o.brief || ""}</p>
    <p>Price ${o.price_cents == null ? "awaiting owner quote" : money(o.price_cents)}${o.discount_code ? " (discount " + o.discount_code + ", was " + money(o.full_price_cents) + ")" : ""} &middot; deposit ${o.deposit_paid ? "paid" : "due"} &middot; balance ${o.balance_paid ? "paid" : "due"} &middot; paid in full: ${o.paid_in_full ? "yes" : "no"}</p>
    <p class="muted">Payments: ${o.payments.length ? o.payments.map((p) => p.kind + " " + money(p.amount_cents) + " (" + p.stripe_object_id + ", " + (p.stripe_mode || "?") + " mode)").join("; ") : "none recorded"}</p>
    ${o.quote_pending ? `<div style="margin:8px 0"><label>Verified Vistaprint cost (dollars)</label><input id="vp-cost-${o.order_id}" type="number" step="0.01" min="0"><label>Delivery (dollars)</label><input id="vp-delivery-${o.order_id}" type="number" step="0.01" min="0"><button class="btn" onclick="setPrintQuote('${o.order_id}')">Set owner quote</button></div>` : ""}
    <button class="btn ghost" onclick="setState('${o.order_id}','IN_DESIGN')">Start design</button>
    <button class="btn ghost" onclick="setState('${o.order_id}','PROOF_SENT')">Send MOCK-DRAFT proof</button>
    <button class="btn ghost" onclick="setState('${o.order_id}','DELIVERED')">Deliver clean files</button>
    <button class="btn ghost" onclick="setState('${o.order_id}','CANCELLED')">Cancel</button>
    <div style="margin-top:8px"><label>Record a CLEARED Stripe payment — verified Stripe PaymentIntent ID (pi_ only; metadata order_id must match)</label>
    <input id="pay-id-${o.order_id}" placeholder="e.g. pi_...">
    <label>Amount (dollars)</label><input id="pay-amt-${o.order_id}" type="number" step="0.01" min="0">
    <label>Kind</label><select id="pay-kind-${o.order_id}"><option value="deposit">Deposit 35%</option><option value="balance">Balance 65%</option><option value="full">Full payment</option></select>
    <button class="btn" onclick="recordPay('${o.order_id}')">Record cleared payment</button>
    <p class="muted">The server retrieves the PaymentIntent from Stripe and verifies it (succeeded, USD, exact amount, bound to this order, mode matching the configured key) before anything is recorded. A PaymentIntent already recorded on any order is refused.</p></div>
    </div>`;
}

async function renderOwnerDash() {
  const el = $("#owner-dash");
  try {
    const orders = await api("/api/orders", undefined, ownerToken);
    sessionStorage.setItem("jga_owner_dash", JSON.stringify({at: new Date().toISOString(), orders}));
    el.innerHTML = `<h3>All orders (${orders.length})</h3>` + (orders.length ? orders.map(orderCard).join("") : "<p>No orders yet.</p>");
  } catch (e) {
    const saved = sessionStorage.getItem("jga_owner_dash");
    if (saved) {
      const data = JSON.parse(saved);
    el.innerHTML = `<p style="color:#e8c85a"><b>Offline — STALE, showing orders saved at ${data.at}.</b> They may be out of date; changes need a connection.</p><h3>All orders (${data.orders.length}) — saved copy</h3>` + (data.orders.length ? data.orders.map(orderCard).join("") : "<p>No orders yet.</p>");
    } else {
      el.innerHTML = `<p style="color:#e06c5a">${e.message}</p><p class="muted">No saved copy available — connect and reload.</p>`;
    }
  }
}
async function setPrintQuote(oid) {
  const cost = Math.round(parseFloat(document.getElementById("vp-cost-" + oid).value || "0") * 100);
  const delivery = Math.round(parseFloat(document.getElementById("vp-delivery-" + oid).value || "0") * 100);
  try {
    await api("/api/orders/" + oid + "/vistaprint-quote",
      {vistaprint_cost_cents: cost, delivery_cents: delivery}, ownerToken);
    renderOwnerDash();
  } catch (e) { alert(e.message); }
}
async function setState(oid, state) {
  try { await JgaOutbox.sendOrQueue("order.state", "/api/orders/" + oid + "/state", {state}, ownerToken); renderOwnerDash(); renderBctPanel(); }
  catch (e) { alert(e.message); }
}
async function recordPay(oid) {
  const amt = Math.round(parseFloat(document.getElementById("pay-amt-" + oid).value || "0") * 100);
  try {
    await JgaOutbox.sendOrQueue("payment.record", "/api/orders/" + oid + "/record-payment", {
      stripe_object_id: document.getElementById("pay-id-" + oid).value,
      amount_cents: amt, kind: document.getElementById("pay-kind-" + oid).value}, ownerToken);
    renderOwnerDash();
  } catch (e) { alert(e.message); }
}

async function renderBctPanel() {
  const el = $("#owner-bct");
  try {
    const data = await api("/api/owner/bct", undefined, ownerToken);
    let verdict = "";
    try {
      const v = await api("/api/owner/bct/verify", undefined, ownerToken);
      verdict = `<p><b>BCT verdict: ${v.all_verified ? "ALL VERIFIED" : "INVESTIGATE — something does not verify"}</b> — ${v.orders_checked} orders checked (${v.chained} chained, ${v.unchained} not yet chained), ${v.rejections.length} rejections. ${v.note}.</p>`
        + (v.unverified.length ? `<p style="color:#e06c5a"><b>Unverified orders:</b> ${v.unverified.join(", ")}</p>` : "");
    } catch (e) {
      verdict = `<p class="muted">BCT verdict unavailable (${e.message}) — the per-order table below still stands on its own.</p>`;
    }
    let h = `<div class="card"><h2>Proof of braid (BCT)</h2>${verdict}
      <p class="muted">Every order state change is hash-chained and certified. Verified means the recorded chain head equals the hash of the order's current state. An order with no chain yet has had no state change since it was placed — its first transition certifies it.</p>`;
    h += `<table><tr><td><b>Order</b></td><td><b>State</b></td><td><b>Chain head</b></td><td><b>Verified</b></td></tr>`;
    data.orders.forEach((o) => {
      h += `<tr><td>${o.order_id}</td><td>${o.state}</td><td>${o.chain_head ? o.chain_head.slice(0, 20) + "&hellip;" : "no chain yet"}</td><td>${o.verified ? "yes" : (o.has_chain ? "<b style='color:#e06c5a'>NO — investigate</b>" : "not yet chained")}</td></tr>`;
    });
    h += `</table>`;
    if (data.rejections.length) {
      h += `<p style="color:#e06c5a"><b>BCT rejections (${data.rejections.length}):</b> ${data.rejections.map((r) => r.order_id + " " + r.from_state + " → " + r.to_state + ": " + r.reason).join("; ")}</p>`;
    } else {
      h += `<p class="muted">No BCT rejections recorded.</p>`;
    }
    try {
      const v = await api("/api/store/verify", undefined, ownerToken);
      h += `<p class="muted">Evidence ledger: store is <b>${v.store}</b>${v.evidence_chain_valid === null ? " — in-memory, nothing to verify" : (v.evidence_chain_valid ? " — chain valid" : " — <b style='color:#e06c5a'>CHAIN INVALID</b>")}</p>`;
    } catch (e) {
      h += `<p class="muted">Evidence ledger check unavailable (${e.message}) — the chain heads above still stand on their own.</p>`;
    }
    h += `</div>`;
    el.innerHTML = h;
  } catch (e) {
    el.innerHTML = `<div class="card"><h2>Proof of braid (BCT)</h2><p style="color:#e06c5a">${e.message}</p></div>`;
  }
}

async function renderRates() {
  const el = $("#owner-rates");
  try {
    const data = await api("/api/owner/eleven-vt", undefined, ownerToken);
    let h = `<div class="card"><h2>11VT records — reference rates</h2>
      <p class="muted">${data.note}</p><table>`;
    Object.keys(data.rates).forEach((k) => {
      h += `<tr><td>${k}</td><td>${data.rates[k]}%</td></tr>`;
    });
    h += `</table><h3>Artist tier discounts (JGA orders)</h3><table>`;
    Object.keys(data.tier_discounts).forEach((t) => {
      h += `<tr><td>${t}</td><td>${data.tier_discounts[t].pct}% off</td><td>${data.tier_discounts[t].code}</td></tr>`;
    });
    h += `</table><p class="muted">7-day free trial, one time per email ever, is a Talent Agent Plus tier rule — this store has no trial product, so nothing to enforce here.</p></div>`;
    el.innerHTML = h;
  } catch (e) {
    el.innerHTML = `<div class="card"><h2>11VT records — reference rates</h2><p style="color:#e06c5a">${e.message}</p></div>`;
  }
}

refreshStripeNotice();
renderOwner();

/* Offline outbox: show the queue, and sync it whenever we are back
   online. A queued payment stays PENDING — never paid — until the
   owner reviews it after reconnect (see outbox.js). */
JgaOutbox.render();
function syncOutbox() {
  if (!navigator.onLine || !ownerToken) return;
  JgaOutbox.sync(ownerToken).then(() => { renderOwnerDash(); renderBctPanel(); }).catch(() => {});
}
window.addEventListener("online", syncOutbox);
syncOutbox();
