"use strict";
const $ = (s) => document.querySelector(s);
const token = location.hash.slice(1) || sessionStorage.getItem("desk") || "";
if (location.hash) { sessionStorage.setItem("desk", token); history.replaceState(null, "", "/"); }

function el(tag, props = {}, ...children) { // text is set as text, never as HTML
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children.filter((c) => c != null));
  return node;
}
const rupees = (v) => (v == null ? "–" : `₹${Number(v).toLocaleString("en-IN", { maximumFractionDigits: 2 })}`);
const say = (text) => { $("#message").textContent = text || ""; $("#message").hidden = !text; };

async function api(method, path, body) {
  const r = await fetch(`/api${path}`, { method, headers: { "content-type": "application/json", "x-desk-token": token },
    body: body && JSON.stringify(body) });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof data.detail === "string" ? data.detail : "The desk refused the request.");
  return data;
}
async function busy(button, work) {
  button.disabled = true; say("");
  try { await work(); } catch (e) { say(e.message); } finally { button.disabled = false; }
}
const KIND = {
  buy: { name: "Buy", text: "Buy for delivery on NSE, limit price, valid for one day.", most: "At most" },
  sell: { name: "Sell", text: "Sell shares that you hold, limit price, valid for one day.", most: "At least" },
  stop: { name: "Stop-loss", text: "Each stop-loss waits at Zerodha for up to a year. If the price falls to the trigger, Zerodha sends one sell order with the limit price. If the price jumps below the limit, that order may stay unfilled.", most: "Limit × shares" },
};
const table = (heads, rows) => el("div", { className: "scroll" }, el("table", {},
  el("thead", {}, el("tr", {}, ...heads.map((h) => el("th", { textContent: h })))), el("tbody", {}, ...rows)));

async function load() {
  const { live, plans, limits } = await api("GET", "/plans");
  document.body.classList.toggle("live", live);
  $("#mode").textContent = live ? "LIVE: orders you confirm are real" : "Practice mode: nothing is sent to the exchange";
  $("#plans").replaceChildren(el("h2", { textContent: "Waiting plans" }),
    plans.length ? table(["Created", "Kind", "Prices of", "Orders", "Value", ""], plans.map((p) => el("tr", {},
      el("td", { textContent: new Date(p.created_at).toLocaleString("en-IN") }), el("td", { textContent: KIND[p.kind].name }), el("td", { textContent: p.as_of }),
      el("td", { textContent: p.lines.map((l) => `${l.quantity} ${l.symbol}`).join(", ") }), el("td", { textContent: rupees(p.total) }),
      el("td", {}, el("button", { className: "quiet", textContent: "Review", onclick: (e) => busy(e.target, () => review(p.id)) })))))
      : el("p", { className: "soft", textContent: "No plan is waiting. Prepare one in Stock Scout: tick stocks in a result to buy, or open Holdings to sell or to set a stop-loss." }),
    el("p", { className: "soft", textContent: `Your limits: buy ${rupees(limits.order)} per order and ${rupees(limits.day)} a day; sell ${rupees(limits.sell_order)} per order and ${rupees(limits.sell_day)} a day.` }));
}

/** Closes the review. Nothing was sent, or it is already in the list of orders below. */
const back = () => el("button", { type: "button", className: "quiet back", textContent: "← Back to the plans",
  onclick: () => { $("#review").hidden = true; $("#review").replaceChildren(); say(""); scrollTo(0, 0); } });

async function review(id) {
  const r = await api("GET", `/plans/${id}`);
  const boxes = [], kind = KIND[r.kind], stop = r.kind === "stop";
  const rows = r.lines.map((x) => {
    const box = el("input", { type: "checkbox", checked: !x.blocked, disabled: Boolean(x.blocked || r.blocked), ariaLabel: `${kind.name} ${x.symbol}` });
    boxes.push([box, x]);
    return el("tr", {}, el("td", {}, box), el("td", { textContent: x.symbol, title: x.name }), el("td", { textContent: x.quantity }),
      ...(stop ? [el("td", { textContent: rupees(x.trigger) })] : []), el("td", { textContent: rupees(x.limit) }), el("td", { textContent: rupees(x.live) }), el("td", { textContent: rupees(x.value) }),
      el("td", { className: x.blocked ? "bad" : "warn", textContent: x.blocked || x.warning }));
  });
  const chosen = () => boxes.filter(([b]) => b.checked).map(([, x]) => x);
  const summary = el("p"), typed = el("input", { autocomplete: "off", ariaLabel: "Confirmation" }), hint = el("label");
  const go = el("button", { textContent: r.live ? "Place orders" : "Test orders" });
  const word = () => `${r.phrase} ${chosen().length}`;
  const update = () => {
    const total = chosen().reduce((s, x) => s + Number(x.value), 0);
    const fees = `Taxes and fees for the whole plan: about ${rupees(r.charges)}.`;
    summary.textContent = {
      buy: `${chosen().length} orders, at most ${rupees(total)}. Available: ${rupees(r.cash)}. ${fees} Bought today: ${rupees(r.spent_today)}.`,
      sell: `${chosen().length} orders, at least ${rupees(total)} if filled. ${fees} Sold today: ${rupees(r.spent_today)}.`,
      stop: `${chosen().length} stop-loss${chosen().length === 1 ? ". It costs nothing until it sells." : "es. They cost nothing until they sell."}`,
    }[r.kind];
    hint.textContent = `Type ${word()} to confirm`;
    go.disabled = Boolean(r.blocked) || !chosen().length || typed.value.trim().toUpperCase() !== word();
  };
  boxes.forEach(([b]) => (b.onchange = update));
  typed.oninput = update;
  hint.append(" ");
  go.onclick = () => busy(go, async () => {
    typed.disabled = true;
    const done = await api("POST", `/plans/${id}/place`, { lines: chosen().map((x) => x.line), digest: r.digest, typed: typed.value });
    $("#review").replaceChildren(back(), el("h2", { textContent: r.live ? "Sent" : "Test result" }),
      table(["Stock", "State", "Order number", ""], done.map((d) => el("tr", {}, ...[d.symbol, d.state, d.order_id ?? "–", d.message].map((t) => el("td", { textContent: t }))))));
    await load(); if (r.live) await journal();
  });
  const time = r.variety === "amo" ? "After-market orders: they go to the exchange at the next opening." : r.variety === "regular" ? "Orders go to the exchange at once." : "";
  $("#review").replaceChildren(back(), el("h2", { textContent: `Review: ${kind.name}` }),
    r.blocked ? el("p", { className: "bad", textContent: r.blocked }) : el("p", { textContent: `${kind.text} ${time}` }),
    table(["", "Stock", "Shares", ...(stop ? ["Trigger"] : []), "Limit", "Price now", kind.most, "Note"], rows), summary, el("div", { id: "confirm" }, hint, typed, go));
  $("#review").hidden = false;
  update();
}

async function journal() {
  const rows = await api("POST", "/refresh");
  $("#journal").replaceChildren(el("h2", { textContent: "Orders sent from here" }),
    rows.length ? table(["Day", "Kind", "Stock", "Shares", "Limit", "State", "Order number", ""], rows.map((o) => el("tr", {},
      ...[o.day, KIND[o.kind].name, o.symbol, o.quantity, rupees(o.limit_price), o.state, o.order_id ?? "–", o.message].map((t) => el("td", { textContent: t })))))
      : el("p", { className: "soft", textContent: "None yet." }));
}
$("#refresh").onclick = (e) => busy(e.target, async () => { await load(); await journal(); });
(async () => { try { await load(); await journal(); } catch (e) { say(e.message); } })();
