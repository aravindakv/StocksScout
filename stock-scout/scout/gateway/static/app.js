"use strict";
const $ = (s) => document.querySelector(s);
let strategies = [], fields = {}, me = { permissions: [] };

/** Builds an element. Text is always set as text, never as HTML, so data cannot inject markup. */
function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children.filter((c) => c != null));
  return node;
}

async function api(method, path, body, headers = {}) {
  const r = await fetch(`/api${path}`, {
    method,
    headers: { "content-type": "application/json", "x-requested-with": "stock-scout", ...headers },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await r.json().catch(() => ({}));
  if (r.status === 401 && path !== "/login") show("login");
  if (!r.ok) {
    const d = data.detail;
    throw Object.assign(new Error(Array.isArray(d) ? d.map((x) => `${x.loc.at(-1)}: ${x.msg}`).join("; ") : d || "Something went wrong. Try again."), { status: r.status });
  }
  return data;
}

function show(view) {
  if (view === "login") forgetScreens(); // the next person must not be able to go back to them
  $("#login").hidden = view !== "login";
  $("#app").hidden = view !== "app";
  $("#logout").hidden = view !== "app";
  if (view !== "app") $("#loader").hidden = true;
  // Hiding is a convenience. The gateway checks every request itself.
  document.querySelectorAll("[data-needs]").forEach((n) => { n.hidden = view !== "app" || !may(n.dataset.needs); });
}

const may = (permission) => me.permissions.includes(permission);

// ---------- screens and the way back ----------
// Every screen is kept as it was left, with its ticks and numbers. The button of the browser works too.
const screens = [{ nodes: [...$("#output").childNodes], y: 0 }];
let current = 0, working = false;
history.replaceState({ screen: 0 }, "");

function draw() {
  const back = current ? el("button", { type: "button", className: "quiet back", textContent: "← Back", onclick: () => history.back() }) : null;
  $("#output").replaceChildren(...[back, ...screens[current].nodes].filter(Boolean));
  refreshLive();
}

/** A new screen. */
function output(...nodes) {
  if (!working) screens[current].y = scrollY;
  working = false;
  screens.length = ++current;
  screens.push({ nodes: nodes.filter(Boolean), y: 0 });
  history.pushState({ screen: current }, "");
  draw();
  $("#output").scrollIntoView({ block: "start" }); // the form can be longer than the window
}

/** Shows new content on the same screen. */
function redraw(...nodes) { screens[current].nodes = nodes.filter(Boolean); draw(); }

/** What is seen while the work runs. It is not a screen of its own, so nobody comes back to it. */
function progress(...nodes) {
  if (!working) screens[current].y = scrollY;
  working = true;
  $("#output").replaceChildren(...nodes);
  $("#output").scrollIntoView({ block: "start" });
}

function forgetScreens() {
  screens.length = 1; current = 0;
  if ($("#graph-box").open) $("#graph-box").close();
  history.replaceState({ screen: 0 }, "");
  draw();
}

addEventListener("popstate", (e) => {
  if ($("#graph-box").open && !e.state?.graph) $("#graph-box").close();
  const wanted = screens[e.state?.screen] ? e.state.screen : 0;
  if (wanted === current && !working) return;
  if (!working) screens[current].y = scrollY;
  working = false;
  current = wanted;
  draw();
  scrollTo(0, screens[current].y);
});
const fail = (e) => output(el("p", { className: "error", role: "alert", textContent: e.message }));
const number = (v) => (v == null ? "–" : v.toLocaleString("en-IN", { maximumFractionDigits: 2 }));

/** Disables the button while the work runs, so that a double click does not run it twice. */
async function busy(button, work) {
  button.disabled = true;
  try { await work(); } catch (e) { fail(e); } finally { button.disabled = false; }
}

// ---------- settings ----------
async function load(selected) {
  [me, strategies, fields] = await Promise.all([api("GET", "/me"), api("GET", "/strategies"), api("GET", "/fields")]);
  $("#rank").replaceChildren(new Option("best fit, or the strategy's own order", ""), ...Object.keys(fields).map((f) => new Option(f, f)));
  $("#parts").replaceChildren();
  addPart(selected);
  show("app");
  await Promise.all([loadClasses(), askLoader()]);
}

/** The sectors and sizes to choose from. Without them the page works as before. */
async function loadClasses() {
  let found = { sector: {}, size: {} };
  try { found = await api("GET", "/classes"); } catch { /* no prices yet */ }
  const ticks = (place, counts, order) => {
    const before = ticked(place);
    $(place).replaceChildren(...order.map((name) => el("label", {}, el("input", { type: "checkbox", value: name, checked: before.includes(name) }), ` ${name} (${number(counts[name])})`)));
  };
  ticks("#sizes", found.size, ["Large", "Mid", "Small", "not known"].filter((s) => found.size[s]));
  ticks("#sectors", found.sector, Object.keys(found.sector).sort((a, b) => (a === "not known") - (b === "not known")));
  if (!$("#sizes").children.length) $("#sizes").replaceChildren(el("p", { className: "note", textContent: "Large, mid or small is not known yet. Run scripts/download.sh sizes." }));
  if (!$("#sectors").children.length) $("#sectors").replaceChildren(el("p", { className: "note", textContent: "The sectors are not known yet. They come from the column Industry in data/universe.csv." }));
}
const ticked = (place) => [...document.querySelectorAll(`${place} input:checked`)].map((i) => i.value);

const byId = (id) => strategies.find((s) => s.id === id);
const parts = () => [...document.querySelectorAll(".part")];

/** One strategy with its settings. The + button adds more of them. */
function addPart(selected) {
  const used = parts().map((p) => p.querySelector(".strategy").value);
  // A saved combination already consists of several strategies, so it can only stand first.
  const choices = strategies.filter((s) => !used.length || !s.parts.length);
  const select = el("select", { className: "strategy" }, ...choices.map((s) => new Option(s.name, s.id)));
  select.value = selected ?? choices.find((s) => !used.includes(s.id))?.id;
  const remove = el("button", { type: "button", className: "quiet remove", textContent: "×", ariaLabel: "Remove this strategy", onclick: () => { part.remove(); arrange(); } });
  const weight = el("label", { className: "weight" }, "Counts ", el("input", { type: "number", min: 0.1, max: 10, step: 0.1, value: 1 }), el("small", { textContent: "times as much as a strategy with 1" }));
  const about = el("details", {}, el("summary", { textContent: "Idea, settings and weight" }), el("p", { className: "idea" }), el("p", { className: "risk" }), el("div", { className: "params" }), weight);
  about.addEventListener("invalid", () => { about.open = true; }, true); // a wrong value must not hide in a closed box
  const part = el("div", { className: "part" }, el("div", { className: "choice" }, el("label", {}, "Strategy ", select), remove), about);
  select.onchange = () => { describe(part); arrange(); };
  $("#parts").append(part);
  parts().forEach((p) => { p.querySelector("details").open = false; });
  describe(part);
  arrange();
}

function describe(part) {
  const s = byId(part.querySelector(".strategy").value);
  part.querySelector(".idea").textContent = s.idea;
  part.querySelector(".risk").textContent = s.risk;
  part.querySelector(".params").replaceChildren(...Object.entries(s.params).map(([name, p]) =>
    el("label", { textContent: name.replaceAll("_", " ") },
      el("input", { type: "number", step: "any", name, value: p.default }),
      el("small", { textContent: p.description }))));
}

/** Shows what only makes sense with several strategies, and keeps the "must match" choice in step. */
function arrange() {
  const n = parts().length, before = Number($("#need").value) || 1;
  parts().forEach((p) => {
    for (const only of [".weight", ".remove", "summary"]) p.querySelector(only).hidden = n < 2;
    if (n < 2) p.querySelector("details").open = true;
  });
  $("#need-row").hidden = n < 2;
  $("#need").replaceChildren(...Array.from({ length: n }, (_, i) => i + 1).map((k) =>
    new Option(k === 1 ? "at least one, best fit first" : k === n ? `all ${n}` : `at least ${k} of ${n}`, k)));
  $("#need").value = Math.min(before, n);
  $("#add-part").disabled = n >= 8;
  $("#delete").hidden = n > 1 || !byId(parts()[0].querySelector(".strategy").value).custom || !may("strategies:write");
}

function addRule() {
  const row = el("div", { className: "rule" },
    el("select", { ariaLabel: "Field" }, ...Object.entries(fields).map(([k, v]) => el("option", { value: k, textContent: k, title: v }))),
    el("select", { ariaLabel: "Comparison" }, ...["<", "<=", ">", ">="].map((o) => new Option(o, o))),
    el("input", { type: "number", step: "any", required: true, ariaLabel: "Value" }),
    el("button", { type: "button", className: "quiet", textContent: "×", ariaLabel: "Remove criterion" }));
  row.lastChild.onclick = () => row.remove();
  $("#rules").append(row);
}

function readForm() {
  const [first, ...more] = parts().map((p) => ({
    strategy_id: p.querySelector(".strategy").value,
    params: Object.fromEntries([...p.querySelectorAll(".params input")].map((i) => [i.name, Number(i.value)])),
    weight: Number(p.querySelector(".weight input").value),
  }));
  const extra_rules = [...document.querySelectorAll(".rule")].map((r) => ({
    field: r.children[0].value, op: r.children[1].value, value: Number(r.children[2].value) }));
  const form = { ...first, more, extra_rules, min_turnover_cr: Number($("#turnover").value), limit: Number($("#limit").value),
    sectors: ticked("#sectors"), sizes: ticked("#sizes") };
  if ($("#per-sector").value) form.per_sector = Number($("#per-sector").value);
  if (more.length) form.need = Number($("#need").value); // a saved combination alone keeps its own number
  return form;
}

// ---------- results ----------
const label = (field) => ({ fit: "Fit, 0 to 100", strategies_matched: "Strategies matched" }[field] ?? field.replaceAll("_", " "));

/** What a company does and how large it is, in one line. */
const kind = (r) => [r.sector, r.size ? `${r.size} cap` : ""].filter(Boolean).join(", ");

/** "Healthcare 4, Power 2": how the stocks of a list are spread. */
function counts(rows, key) {
  const n = {};
  for (const r of rows) n[r[key] || "not known"] = (n[r[key] || "not known"] ?? 0) + 1;
  return Object.entries(n).sort((a, b) => b[1] - a[1]).map(([k, v]) => `${k} ${v}`).join(", ");
}
const spreadNote = (rows) => (rows.some((r) => r.sector || r.size)
  ? el("p", { className: "note", textContent: `Spread of these ${rows.length}: ${counts(rows, "sector")}. By size: ${counts(rows, "size")}.` }) : null);

function heading(result) {
  $("#as-of").textContent = `Prices as of ${result.as_of}`;
  const several = result.parts.length > 1;
  return el("div", {},
    el("h2", { textContent: result.strategy_name }),
    el("p", { className: "note", textContent: `${result.matched} of ${result.universe_size} stocks matched. Sorted by ${label(result.rank_by)}, ${result.descending ? "highest" : "lowest"} first.` }),
    spreadNote(result.rows),
    several ? el("p", { className: "note", textContent: result.parts.map((p) => `${p.name}: ${p.matched}`).join(" · ") }) : null,
    ...result.notes.map((n) => el("p", { className: "warn", textContent: n })),
    result.stale ? el("p", { className: "warn", textContent: "Market data is unavailable right now. These figures come from the last copy." }) : null);
}

function table(result, asked) {
  if (!result.rows.length) return el("p", { className: "empty", textContent: "No stock matched. Loosen a criterion and run it again." });
  const columns = Object.keys(result.rows[0].metrics), several = result.parts.length > 1, plan = may("orders:plan"), test = may("backtests:run"), tick = plan || test;
  const names = Object.fromEntries(result.parts.map((p) => [p.strategy_id, p.name]));
  const boxes = [];
  const rows = result.rows.map((r) => {
    const box = el("input", { type: "checkbox", ariaLabel: `Choose ${r.symbol}` });
    boxes.push([box, r]);
    return el("tr", {}, tick ? el("td", {}, box) : null, el("td", { textContent: r.rank }), el("td", {}, stock(r.symbol, r.name)), el("td", { className: "left kind", textContent: r.sector || "–" }), el("td", { className: "left kind", textContent: r.size || "–" }), liveCell(r.symbol),
      several ? el("td", { className: "left", textContent: r.matched_by.map((id) => names[id]).join(", ") }) : null,
      ...columns.map((c) => el("td", { textContent: number(r.metrics[c]) })));
  });
  const heads = [...(tick ? [el("th", { textContent: "" })] : []), ...["#", "Stock"].map((t) => el("th", { textContent: t })), ...["Sector", "Size"].map((t) => el("th", { className: "left", textContent: t })), el("th", { className: "live", hidden: true, textContent: "Now, today" }), ...(several ? [el("th", { className: "left", textContent: "Matched by" })] : []),
    ...columns.map((c) => el("th", { textContent: label(c), title: fields[c] ?? "" }))];
  const view = el("div", {}, el("div", { className: "scroll" }, el("table", { className: tick ? "pick" : "" }, el("thead", {}, el("tr", {}, ...heads)), el("tbody", {}, ...rows))));
  const ticked = () => boxes.filter(([b]) => b.checked).map(([, r]) => r);
  if (test) view.append(testTicked(ticked, (symbols) => testStocks(asked, symbols), "Tick stocks to see how these settings worked on each of them in the past."));
  if (may("advice:read")) {
    const ask = el("button", { type: "button", className: "quiet", textContent: "Suggestions for these stocks" });
    ask.onclick = () => busy(ask, async () => output(...adviceView(await api("POST", "/advice", { symbols: result.rows.slice(0, 50).map((r) => r.symbol) }), "Suggestions for these stocks")));
    view.append(el("p", {}, ask));
  }
  if (plan) view.append(allocationForm(ticked, several));
  return view;
}

// ---------- testing chosen stocks on the past ----------
/** The settings of a screen as a test of chosen stocks. How to sort and how many to show do not matter for it. */
const testStocks = (asked, symbols) => {
  const { rank_by, limit, sectors, sizes, per_sector, ...settings } = asked;
  return api("POST", "/backtests/stocks", { ...settings, symbols });
};

function testTicked(ticked, run, note, name = "Test ticked stocks on the past") {
  const button = el("button", { type: "button", className: "quiet", textContent: name });
  const error = el("p", { className: "error", role: "alert" });
  button.onclick = () => busy(button, async () => {
    error.textContent = "";
    const symbols = ticked().map((r) => r.symbol);
    try {
      if (!symbols.length) throw new Error("Tick at least one stock first.");
      if (symbols.length > 20) throw new Error("At most 20 stocks in one test.");
      output(...stockTestView(await run(symbols)));
    } catch (x) { error.textContent = x.message; }
  });
  return el("div", {}, el("p", {}, button), el("p", { className: "note", textContent: note }), error);
}

const months = (n) => (n === 1 ? "1\u00a0month" : `${n}\u00a0months`);

function stockTestView(t) {
  const main = t.horizons.find((h) => h.months === t.main_months), one = t.stocks.length === 1;
  const names = t.stocks.map((s) => s.symbol).join(", ");
  return [
    el("h2", { textContent: `${t.strategy_name}, tested on ${names}` }),
    el("p", {}, el("strong", { textContent: t.reading })),
    main.matches ? el("p", { textContent: `It matched at ${main.matches} month ends that are at least ${months(t.main_months)} ago. In the ${months(t.main_months)} after them, ${one ? "the stock" : "the stocks"} returned ${signed(main.average_pct)} on average. Usually, ${one ? "it" : "they"} returned ${signed(main.usual_pct)} in ${months(t.main_months)}.` }) : null,
    main.luck_pct == null ? null : el("p", { textContent: `Luck check: the same pattern of purchases was moved to all other months. In ${number(main.luck_pct)}% of the positions the difference was at least as large.` }),
    ...t.not_tested.map((x) => el("p", { className: "warn", textContent: `${x.symbol} was not tested: ${x.reason}.` })),
    one ? priceChart(t) : null,
    el("h3", { textContent: "What followed the matches" }),
    grid(["After", "Matches", "Separate occasions", "Return after a match", "Usual return", "Average of all stocks, same months", "Ended with a gain", "Luck check"],
      t.horizons.map((h) => [months(h.months), h.matches, h.separate, signed(h.average_pct), signed(h.usual_pct), signed(h.market_pct), h.gained_pct == null ? null : `${h.gained_pct}%`, h.luck_pct == null ? null : `${number(h.luck_pct)}%`])),
    el("h3", { textContent: "In the stock only while it matched, or all the time" }),
    grid(["Stock", "Months invested", "Return by the rule", "The same after tax", "Return if held", "The same after tax", "Worst fall by the rule", "Worst fall if held", `Matches`, `${months(t.main_months)} after a match`, `Usual ${months(t.main_months)}`],
      t.stocks.map((s) => [stock(s.symbol, s.name), `${s.months_invested} of ${s.months_tested}`, signed(s.rule_total_pct), signed(s.rule_after_tax_pct), signed(s.hold_total_pct), signed(s.hold_after_tax_pct), signed(s.rule_worst_fall_pct), signed(s.hold_worst_fall_pct), s.matches, signed(s.average_pct), signed(s.usual_pct)])),
    el("p", { className: "note", textContent: `Decided once a month, from ${t.first} to ${t.last}. Costs of ${number(t.cost_pct)}% for buying and selling are taken off. Money that is not in the stock earns nothing here. Tax: ${t.tax_rules}, for ₹${number(t.amount)} in each stock, sold on the last day.` }),
    t.occasions.length ? el("details", {}, el("summary", { textContent: `All ${t.occasions.length} matches` }),
      grid(["Date", "Stock", "Price", "1 month later", "3 months later", "6 months later"], t.occasions.map((o) => [o.date, o.symbol, `₹${number(o.price)}`, ...["1", "3", "6"].map((h) => signed(o.after[h]))]))) : null,
    el("ul", {}, ...t.caveats.map((c) => el("li", { className: "note", textContent: c }))),
  ].filter(Boolean);
}

/** The price at each month end, with a dot where the strategy matched. */
function priceChart(t) {
  const p = t.prices, marks = p.flatMap((d, i) => (d.matched ? [i] : []));
  if (p.length < 2) return null;
  return el("div", {}, graph({ data: { t: p.map((d) => d.date), c: p.map((d) => d.close) }, marks, label: t.stocks[0].symbol }),
    el("p", { className: "note", textContent: "Price at each month end. A dot marks a month end on which the strategy matched." }));
}

// ---------- graphs ----------
function openGraph(symbol) {
  const load = async (range) => {
    const d = await api("GET", `/chart/${encodeURIComponent(symbol)}?range=${range}`);
    $("#graph-title").textContent = d.name && d.name !== symbol ? `${symbol}, ${d.name}` : symbol;
    return d;
  };
  $("#graph-title").textContent = symbol;
  if (!$("#graph-box").open) {
    history.pushState({ screen: current, graph: true }, "");
    $("#graph-box").showModal(); // first, because a hidden graph has no width
  }
  $("#graph-place").replaceChildren(graph({ load, range: "1y", label: `Price of ${symbol}` }));
}

/** The name of a stock, as a button that opens its graph. */
const stock = (symbol, name = "") => el("button", { type: "button", className: "stock-name", textContent: symbol, title: name ? `${name}: show the graph` : "Show the graph", onclick: () => openGraph(symbol) });

// ---------- the loader on the computer ----------
let wasBusy = false;

/** Says what is being loaded, or that Kite wants a sign-in. When a load ends, the choices are renewed. */
async function askLoader() {
  if (document.hidden || $("#app").hidden) return;
  let s = { text: "", login: false, busy: false };
  try { s = await api("GET", "/loader"); } catch { /* the page works without it */ }
  $("#loader").textContent = s.text;
  $("#loader").hidden = !s.text || $("#app").hidden;
  $("#loader").classList.toggle("login", s.login);
  if (wasBusy && !s.busy) {
    await loadClasses();
    setTimeout(loadClasses, 65_000); // the screener keeps its copy of the prices for a minute
  }
  wasBusy = s.busy;
}
setInterval(askLoader, 10_000);

// ---------- live prices ----------
const liveCell = (symbol) => { const c = el("td", { className: "live", hidden: true }); c.dataset.symbol = symbol; return c; };

/** Fills the live cells on the page. Without fresh prices they stay hidden, so an old price never looks live. */
async function refreshLive() {
  const cells = [...document.querySelectorAll("#output .live")];
  if (document.hidden || $("#app").hidden || !cells.length) return;
  let quotes;
  try { quotes = new Map((await api("GET", "/quotes")).map((q) => [q.symbol, q])); } catch { quotes = new Map(); }
  const any = cells.some((c) => quotes.has(c.dataset.symbol));
  for (const c of cells) {
    c.hidden = !any;
    if (!c.dataset.symbol) continue;
    const q = quotes.get(c.dataset.symbol), change = q && (q.price / q.previous_close - 1) * 100;
    c.textContent = q ? `${number(q.price)} (${change > 0 ? "+" : ""}${number(change)}%)` : "–";
    c.title = q ? `at ${new Date(q.at).toLocaleTimeString("en-IN")}` : "";
  }
}
setInterval(refreshLive, 30_000);

// ---------- suggestions ----------
const signed = (v) => (v == null ? "–" : `${v > 0 ? "+" : ""}${number(v)}%`);

/** Asks for an explanation and shows it below the button. The suggestion itself stays as the rules made it. */
function explainer(r) {
  if (!me.language_model) return null;
  const button = el("button", { type: "button", className: "quiet", textContent: "Explain in plain words" });
  const place = el("div", { className: "explained" });
  button.onclick = () => busy(button, async () => {
    place.replaceChildren(el("p", { className: "note", textContent: "Reading the facts…" }));
    try {
      const { job_id } = await api("POST", "/advice/explain", { symbol: r.symbol }, { "idempotency-key": crypto.randomUUID() });
      place.replaceChildren(...explanation(await finished(job_id)));
    } catch (x) { place.replaceChildren(el("p", { className: "error", role: "alert", textContent: x.message })); }
  });
  return el("div", {}, button, place);
}

function explanation(job) {
  const a = job.result, t = a?.text;
  if (!t) return [el("p", { className: "warn", textContent: a?.reason ?? `No explanation this time (${a.fallbacks.join("; ")}). The reasons of the rules above still count.` })];
  return [el("p", { textContent: t.summary }),
    el("dl", {}, ...[["Speaks most for it", t.strongest_for], ["Speaks most against it", t.strongest_against], ["What the rules may misjudge (general knowledge of the model, not checked)", t.blind_spot]]
      .flatMap(([k, v]) => [el("dt", { textContent: k }), el("dd", { textContent: v })])),
    el("h4", { textContent: "Look up before you decide" }), el("ul", {}, ...t.check_first.map((c) => el("li", { textContent: c }))),
    el("p", { className: "note", textContent: a.disclaimer })];
}

/** Waits for a job of the agents. `progress` is called while it runs. */
async function finished(job_id, progress = () => {}) {
  for (let i = 0; i < 300; i++) {
    const job = await api("GET", `/research/${job_id}`);
    if (!["queued", "running"].includes(job.status)) return job;
    progress(job);
    await new Promise((r) => setTimeout(r, 1000));
  }
  throw new Error("The agents did not finish in time. Try again.");
}

function reasons(r) {
  const list = (title, items) => (items.length ? el("div", {}, el("h4", { textContent: title }), el("ul", {}, ...items.map((t) => el("li", { textContent: t })))) : null);
  return el("div", { className: "reasons" }, list("For", r.for), list("Against", r.against),
    r.not_known.length ? el("p", { className: "note", textContent: `Not judged, because the figures are missing: ${r.not_known.join(", ")}.` }) : null,
    r.news.length ? el("div", {}, el("h4", { textContent: "Headlines" }), el("ul", {}, ...r.news.map((n) => el("li", {},
      el("a", { href: n.url, target: "_blank", rel: "noopener noreferrer", textContent: n.title }), ` (${[new Date(n.published).toLocaleDateString("en-IN"), n.source, n.kind].filter(Boolean).join(", ")})`, n.flag ? el("strong", { className: "flag", textContent: " Read this" }) : null)))) : null,
    explainer(r));
}

const testRules = (symbols) => api("POST", "/advice/backtest/stocks", { symbols });

function adviceView(a, title) {
  const boxes = [];
  const articles = a.rows.map((r) => {
    const box = el("input", { type: "checkbox", ariaLabel: `Choose ${r.symbol}` });
    boxes.push([box, r]);
    return el("article", { className: "stock" },
      el("h3", {}, r.held ? null : box, stock(r.symbol, r.name), `: ${r.suggestion}`),
      el("p", { className: "note", textContent: `${r.name}${kind(r) ? ` (${kind(r)})` : ""}, ₹${number(r.price)}${r.live ? " now" : ` on ${a.as_of}`}. Balance of the rules: ${r.score} on a scale from −100 to 100.` }), reasons(r));
  });
  const test = el("button", { type: "button", className: "quiet", textContent: "Check these rules on the past" });
  test.onclick = () => busy(test, async () => output(...backtestView(await api("POST", "/advice/backtest"))));
  return [el("h2", { textContent: title }), ...a.notes.map((n) => el("p", { className: "warn", textContent: n })), spreadNote(a.rows), el("p", {}, test),
    ...(articles.length ? articles : [el("p", { className: "empty", textContent: "No stock to judge." })]),
    articles.length ? testTicked(() => boxes.filter(([b]) => b.checked).map(([, r]) => r), testRules, "Tick stocks to see how the price rules behind these suggestions worked on them in the past. Accounts and headlines cannot be tested.") : null,
    articles.length ? allocationForm(() => boxes.filter(([b]) => b.checked).map(([, r]) => ({ symbol: r.symbol, metrics: {} })), false) : null].filter(Boolean);
}

/** Everything you hold, with the ways out: a sale, or a stop-loss. */
function holdingsView(a) {
  if (!a.rows.length) return [el("h2", { textContent: "Holdings" }), el("p", { className: "empty", textContent: "No holdings with known prices. Run scripts/sync.sh, and add your stocks to data/universe.csv." })];
  const error = el("p", { className: "error", role: "alert" });
  const lines = a.rows.map((r) => ({ r,
    sell: el("input", { type: "number", min: 0, max: r.held.quantity, step: 1, value: 0, ariaLabel: `Shares of ${r.symbol} to sell` }),
    stop: el("input", { type: "checkbox", ariaLabel: `Stop-loss for ${r.symbol}` }),
    distance: el("input", { type: "number", min: 1, max: 50, step: 0.5, value: r.stop_pct ?? 10, ariaLabel: `Stop-loss of ${r.symbol}, percent below the price` }) }));
  const send = (kind, label, make) => {
    const button = el("button", { type: "button", textContent: label }), keys = {};
    button.onclick = () => busy(button, async () => {
      error.textContent = "";
      try {
        const chosen = make();
        if (!chosen.length) throw new Error(kind === "sell" ? "Enter the number of shares to sell." : "Tick a stop-loss first.");
        const wish = JSON.stringify(chosen); // the same wish sent twice is one plan, a changed one is new
        const p = await api("POST", "/order-plans", { kind, lines: chosen, price_buffer_pct: kind === "stop" ? 2 : 0.5 }, { "idempotency-key": (keys[wish] ??= crypto.randomUUID()) });
        output(...ordersView(await api("GET", "/order-plans"), p.id));
      } catch (x) { error.textContent = x.message; }
    });
    return button;
  };
  const taxCell = Object.fromEntries(a.rows.map((r) => [r.symbol, el("td", { textContent: "…" })])), taxOfSale = el("div", { className: "tax" });
  const wish = () => lines.filter((l) => Number(l.sell.value) > 0).map((l) => ({ symbol: l.r.symbol, quantity: Number(l.sell.value) }));
  api("POST", "/tax", { lines: a.rows.filter((r) => r.held.quantity > 0).map((r) => ({ symbol: r.symbol, quantity: r.held.quantity })) }).then((t) => {
    for (const x of t.lines) taxCell[x.symbol].textContent = taxRange(x);
  }).catch(() => { for (const c of Object.values(taxCell)) c.textContent = "–"; });
  const askTax = el("button", { type: "button", className: "quiet", textContent: "Tax of this sale" });
  askTax.onclick = () => busy(askTax, async () => {
    try {
      if (!wish().length) throw new Error("Enter the number of shares to sell.");
      taxOfSale.replaceChildren(...taxView(await api("POST", "/tax", { lines: wish() })));
    } catch (x) { taxOfSale.replaceChildren(el("p", { className: "error", role: "alert", textContent: x.message })); }
  });
  return [el("h2", { textContent: "Holdings" }), ...a.notes.map((n) => el("p", { className: "warn", textContent: n })),
    el("div", { className: "scroll" }, el("table", { className: "text holdings" },
      el("thead", {}, el("tr", {}, ...["Stock", "Shares", "Paid", "Price", "Gain", "Tax if sold now", "Of all", "Suggestion", "Sell shares", "Stop-loss, % below"].map((t) => el("th", { textContent: t })))),
      el("tbody", {}, ...lines.map(({ r, sell, stop, distance }) => el("tr", {}, el("td", {}, stock(r.symbol, r.name), kind(r) ? el("small", { textContent: kind(r) }) : null), el("td", { textContent: number(r.held.quantity) }),
        el("td", { textContent: `₹${number(r.held.average_price)}` }), el("td", { textContent: `₹${number(r.price)}` }), el("td", { textContent: signed(r.held.gain_pct) }), taxCell[r.symbol],
        el("td", { textContent: `${number(r.held.share_pct)}%` }), el("td", { textContent: r.suggestion }), el("td", {}, sell), el("td", {}, el("span", { className: "stop" }, stop, distance))))))),
    el("div", { className: "actions" },
      askTax, send("sell", "Send sale to order desk", wish),
      send("stop", "Send stop-losses to order desk", () => lines.filter((l) => l.stop.checked).map((l) => ({ symbol: l.r.symbol, quantity: Math.floor(l.r.held.quantity), stop_pct: Number(l.distance.value) })))),
    error, taxOfSale, ...whereTheMoneyIs(a.rows),
    testTicked(() => a.rows.slice(0, 20), testRules, a.rows.length > 20 ? "Tests the price rules on the first 20 of your holdings." : "Tests the price rules behind these suggestions on all your holdings.", "Test my holdings on the past"),
    el("p", { className: "note", textContent: "Nothing is sold yet. The order desk on your computer shows the plan again and asks you to confirm. The proposed stop-loss distance is three average daily ranges, between 5% and 20%." }),
    el("h2", { textContent: "Why" }), ...a.rows.map((r) => el("article", { className: "stock" }, el("h3", {}, stock(r.symbol, r.name), `: ${r.suggestion}`), reasons(r)))];
}

/** "₹4,210", or both cases if the day of the purchase is not known. */
const taxRange = (x) => (x.tax_if_long == null || x.tax_if_long === x.tax ? `₹${number(x.tax)}` : `₹${number(x.tax_if_long)} to ₹${number(x.tax)}`);

function taxView(t) {
  const unknown = t.lines.filter((x) => !x.dates_known), saved = t.tax < 0;
  const day = (d) => new Date(d).toLocaleDateString("en-IN", { day: "numeric", month: "short", year: "numeric" });
  return [
    el("h3", { textContent: "Capital gains tax of this sale" }),
    el("p", {}, el("strong", { textContent: saved ? `This sale would lower your tax for ${t.year} by about ₹${number(-t.tax)}.` : `About ${taxRange(t)} for ${t.year}, on a gain of ₹${number(t.gain)}.` })),
    grid(["Stock", "Shares", "Gain", "Bought within 12 months", "Tax", "If you wait"], t.lines.map((x) => [stock(x.symbol), number(x.quantity), `₹${number(x.gain)}`,
      x.dates_known ? number(x.short_quantity) : "not known", taxRange(x), x.wait ? `₹${number(x.wait.saves)} less from ${day(x.wait.until)}, at the same price` : "–"])),
    unknown.length ? el("p", { className: "warn", textContent: `The day of the purchase is not known for ${unknown.map((x) => x.symbol).join(", ")}: the lower amount is for shares held longer than 12 months, the higher one for the others. ${t.trades_known ? "The imported trades do not add up to these holdings. Import all years; after a split or bonus they cannot match." : "Import your tradebook: scripts/import.sh trades FILE.csv."}` }) : null,
    el("p", { className: "note", textContent: `Rules: ${t.rules}. Gains made in ${t.year} so far, from your imported trades: ₹${number(t.made_this_year.short)} short-term, ₹${number(t.made_this_year.long)} long-term. Losses from earlier years are not known here. An estimate, not tax advice.` }),
  ].filter(Boolean);
}

/** How the value of the holdings is spread over sectors and sizes. */
function whereTheMoneyIs(rows) {
  if (!rows.some((r) => r.sector || r.size)) return [];
  const bars = (title, key) => {
    const sum = {};
    for (const r of rows) sum[r[key] || "not known"] = (sum[r[key] || "not known"] ?? 0) + r.held.share_pct;
    return el("div", {}, el("h3", { textContent: title }), el("dl", { className: "bars" }, ...Object.entries(sum).sort((a, b) => b[1] - a[1]).flatMap(([name, v]) => {
      const bar = el("span"); bar.style.width = `${Math.min(v, 100)}%`;
      return [el("dt", { textContent: name }), el("dd", {}, bar, `${number(v)}%`)];
    })));
  };
  return [el("div", { className: "row spread" }, bars("Your money by sector", "sector"), bars("Your money by size", "size"))];
}

// ---------- allocation and order plans ----------
function allocationForm(chosen, several) {
  const amount = el("input", { type: "number", min: 1, step: "any", required: true, placeholder: "50000" });
  const method = el("select", {}, new Option("the same amount for each", "equal"), new Option("more for calmer stocks", "calm"), ...(several ? [new Option("more for a better fit", "fit")] : []));
  const share = el("input", { type: "number", min: 1, max: 100, value: 25, required: true });
  const sector = el("input", { type: "number", min: 1, max: 100, value: 40, required: true });
  const buffer = el("input", { type: "number", min: 0, max: 5, step: 0.1, value: 0.5, required: true });
  const result = el("div");
  const form = el("form", { className: "allocate" }, el("h2", { textContent: "Prepare orders" }),
    el("p", { className: "note", textContent: "Tick stocks in the table, then divide an amount over them. This is arithmetic by the rule you choose." }),
    el("div", { className: "row" }, el("label", {}, "Amount, ₹ ", amount), el("label", {}, "Divide by ", method), el("label", {}, "Most for one stock, % ", share), el("label", {}, "Most for one sector, % ", sector), el("label", {}, "Limit above the price, % ", buffer)),
    el("button", { textContent: "Suggest allocation" }), result);
  form.onsubmit = (e) => {
    e.preventDefault();
    busy(e.submitter, async () => {
      result.replaceChildren();
      try {
        if (!chosen().length) throw new Error("Tick at least one stock in the table first.");
        const a = await api("POST", "/allocations", { picks: chosen().map((r) => ({ symbol: r.symbol, fit: r.metrics.fit ?? null })),
          amount: Number(amount.value), method: method.value, max_share_pct: Number(share.value), max_sector_pct: Number(sector.value), price_buffer_pct: Number(buffer.value) });
        result.replaceChildren(allocationView(a, Number(buffer.value)));
      } catch (x) { result.replaceChildren(el("p", { className: "error", role: "alert", textContent: x.message })); }
    });
  };
  return form;
}

function allocationView(a, buffer) {
  const inputs = a.lines.map((l) => [el("input", { type: "number", min: 0, step: 1, value: l.quantity, ariaLabel: `Shares of ${l.symbol}` }), l]);
  const values = a.lines.map(() => el("td")), total = el("p"), error = el("p", { className: "error", role: "alert" });
  const update = () => {
    let sum = 0;
    inputs.forEach(([i, l], n) => { const v = Number(i.value) * l.limit_price; sum += v; values[n].textContent = `₹${number(v)}`; });
    total.textContent = `At most ₹${number(sum)} of ₹${number(a.amount)}. Limits: ₹${number(Number(a.limits.order))} per order, ₹${number(Number(a.limits.plan))} per plan.`;
  };
  inputs.forEach(([i]) => (i.oninput = update));
  const send = el("button", { type: "button", textContent: "Send to order desk" });
  const key = crypto.randomUUID(); // one plan per suggestion, however often the button is pressed
  send.onclick = () => busy(send, async () => {
    error.textContent = "";
    try {
      const lines = inputs.filter(([i]) => Number(i.value) > 0).map(([i, l]) => ({ symbol: l.symbol, quantity: Number(i.value) }));
      if (!lines.length) throw new Error("Enter at least one share.");
      const p = await api("POST", "/order-plans", { lines, price_buffer_pct: buffer }, { "idempotency-key": key });
      output(...ordersView(await api("GET", "/order-plans"), p.id));
    } catch (x) { error.textContent = x.message; }
  });
  update();
  return el("div", {},
    el("div", { className: "scroll" }, el("table", { className: "text" }, el("thead", {}, el("tr", {}, ...["Stock", "Sector, size", "Price", "Limit price", "Shares", "At most", "Note"].map((t) => el("th", { textContent: t })))),
      el("tbody", {}, ...inputs.map(([i, l], n) => el("tr", {}, el("td", {}, stock(l.symbol, l.name)), el("td", { textContent: kind(l) || "–" }), el("td", { textContent: `₹${number(l.last_close)}` }),
        el("td", { textContent: `₹${number(l.limit_price)}` }), el("td", {}, i), values[n], el("td", { className: "note", textContent: l.note })))))),
    total, ...a.notes.map((n) => el("p", { className: "warn", textContent: n })), send,
    el("p", { className: "note", textContent: "Nothing is ordered yet. The order desk on your computer shows the plan again and asks you to confirm." }), error);
}

function ordersView(plans, fresh) {
  const views = plans.map((p) => {
    const cancel = el("button", { className: "quiet", textContent: "Cancel plan" });
    cancel.onclick = () => busy(cancel, async () => { await api("POST", `/order-plans/${p.id}/cancel`); redraw(...ordersView(await api("GET", "/order-plans"))); });
    return el("article", { className: "stock" },
      el("h3", { textContent: `${new Date(p.created_at).toLocaleString("en-IN")}: ${{ waiting: "waiting for the order desk", claimed: "used", cancelled: "cancelled", expired: "expired" }[p.status]}` }),
      el("p", { className: "note", textContent: { buy: `Buy for at most ₹${number(p.total)}`, sell: `Sell for at least ₹${number(p.total)}`, stop: "Stop-losses" }[p.kind] + `, prices of ${p.as_of}` }),
      grid(["Stock", "Shares", ...(p.kind === "stop" ? ["Trigger"] : []), "Limit", "State", "Number", "Message"], p.lines.map((l) => [l.symbol, l.quantity,
        ...(p.kind === "stop" ? [`₹${number(Number(l.trigger_price))}`] : []), `₹${number(Number(l.limit_price))}`, l.state, l.order_id, l.message])),
      p.status === "waiting" ? cancel : null);
  });
  return [el("h2", { textContent: "Order plans" }),
    fresh ? el("p", {}, "The plan is ready. Start the order desk in a terminal with ", el("code", { textContent: "scripts/desk.sh" }), ", review it there and confirm.") : null,
    ...(views.length ? views : [el("p", { className: "empty", textContent: "No plans yet. Tick stocks in a result to buy, or open Holdings to sell." })])];
}

/** The strategy before and after tax. `again` runs the test with another amount, because ₹1.25 lakh are free. */
function afterTaxView(b, again) {
  const t = b.after_tax;
  if (!t) return [];
  const row = (name, x) => [name, `₹${number(x.before.value)}`, signed(x.before.yearly_pct), `₹${number(x.after.value)}`, signed(x.after.yearly_pct)];
  const amount = el("input", { type: "number", min: 1000, step: "any", required: true, value: t.amount });
  const form = again && el("form", { className: "inline" }, el("label", {}, "Amount at the start, ₹ ", amount), el("button", { className: "quiet", textContent: "Calculate again" }));
  if (form) form.onsubmit = (e) => { e.preventDefault(); busy(e.submitter, async () => redraw(...backtestView(await again(Number(amount.value)), again))); };
  const behind = t.after.yearly_pct < t.held.after.yearly_pct;
  return [
    el("h3", { textContent: "After tax" }),
    el("p", {}, el("strong", { textContent: `₹${number(t.amount)} became ₹${number(t.after.value)} after ₹${number(t.tax)} of capital gains tax. ${behind ? "Simply holding the average stock left more." : "That is more than the average stock left."}` })),
    grid(["", "Before tax", "A year", "After tax", "A year"], [row("This strategy", t), row("The average stock, held all the time", t.held)]),
    t.sold_short_pct == null ? null : el("p", { textContent: `${number(t.sold_short_pct)}% of what was sold had been held for 12 months or less, so it was taxed at the higher rate.` }),
    form,
    t.years.length ? el("details", {}, el("summary", { textContent: "Gains and tax of each financial year" }),
      grid(["Year", "Short-term gains", "Long-term gains", "Tax"], t.years.map((y) => [y.year, `₹${number(y.short)}`, `₹${number(y.long)}`, `₹${number(y.tax)}`]))) : null,
    el("p", { className: "note", textContent: `Rules: ${t.rules}. Today's rates are used for all years. Losses reduce later gains. On the last day everything is sold.` }),
  ].filter(Boolean);
}

function backtestView(b, again) {
  const pct = (v) => (v == null ? "–" : `${v > 0 ? "+" : ""}${number(v)}%`);
  return [
    el("h2", { textContent: `Backtest: ${b.strategy_name}` }),
    el("p", {}, el("strong", { textContent: b.reading })),
    el("p", { textContent: `Over ${b.months} months, the screen found stocks in ${b.months_with_picks}. Its picks returned ${pct(b.average_monthly_excess_pct)} a month against the universe after costs, and were ahead in ${b.months_ahead_pct ?? "–"}% of those months (t = ${b.t_statistic ?? "–"}).` }),
    ...afterTaxView(b, again),
    el("ul", {}, ...b.caveats.map((c) => el("li", { className: "note", textContent: c }))),
    el("h3", { textContent: "Month by month, before tax" }),
    el("div", { className: "scroll" }, el("table", {},
      el("thead", {}, el("tr", {}, ...["Bought on", "Picks", "Picks return", "Universe return"].map((t) => el("th", { textContent: t })))),
      el("tbody", {}, ...b.periods.toReversed().map((p) => el("tr", {},
        ...[p.date, p.picks, pct(p.picks_return), pct(p.universe_return)].map((t) => el("td", { textContent: t }))))))),
  ];
}

function answerView(job) {
  const a = job.result;
  if (job.status !== "done") return [el("p", { className: "warn", textContent: a?.reason ?? "The question could not be answered." })];
  $("#as-of").textContent = `Prices as of ${a.screen.as_of}`;
  return [
    el("h2", { textContent: a.screen.strategy_name }),
    el("p", { className: "note", textContent: `Asked: ${job.question}` }),
    el("p", { textContent: a.summary }),
    el("p", { className: "note", textContent: a.why_this_strategy }),
    a.extra_conditions.length ? el("p", { className: "note", textContent: "Extra criteria: " + a.extra_conditions.map((c) => `${c.field} ${c.op} ${c.other ?? c.value ?? `${c.low} and ${c.high}`}`).join(", ") }) : null,
    ...a.stocks.map((s) => el("article", { className: "stock" },
      el("h3", {}, `${s.rank}. `, stock(s.symbol), " ", s.already_held ? el("span", { className: "held", textContent: "already in your holdings" }) : null),
      kind(s) ? el("p", { className: "note", textContent: kind(s) }) : null,
      s.suggestion ? el("p", {}, el("strong", { textContent: s.suggestion.suggestion }), ` (${s.suggestion.score} on a scale from −100 to 100)`) : null,
      el("p", { textContent: s.why_listed }),
      el("p", { className: "risk", textContent: s.watch_out }))),
    a.fallbacks.length ? el("p", { className: "note", textContent: `Written without the language model (${a.fallbacks.join("; ")}).` }) : null,
    el("p", { className: "note", textContent: a.disclaimer }),
  ].filter(Boolean);
}

const trail = (job) => el("ul", { className: "trail" }, ...job.messages.map((m) => el("li", { textContent: `${m.sender} → ${m.recipient}: ${m.kind}` })));

/** Sends a question. If the connection breaks, it is sent again with the same key, and the server
 *  recognises it: one click never pays for two answers. */
async function sendQuestion(question) {
  const key = { "idempotency-key": crypto.randomUUID() };
  for (let attempt = 1; ; attempt++) {
    try { return await api("POST", "/research", { question }, key); }
    catch (e) {
      if (attempt === 3 || (e.status && e.status < 500)) throw e;
      await new Promise((r) => setTimeout(r, attempt * 1000));
    }
  }
}

function grid(columns, rows) {
  return el("div", { className: "scroll" }, el("table", { className: "text" },
    el("thead", {}, el("tr", {}, ...columns.map((c) => el("th", { textContent: c })))),
    el("tbody", {}, ...rows.map((r) => el("tr", {}, ...r.map((c) => el("td", {}, c ?? "–")))))));
}

function systemView({ plugins, llm }) {
  const a = llm.answers, share = (n) => (a.questions ? `${n} of ${a.questions}` : "–");
  return [
    el("h2", { textContent: "Plug-ins" }),
    el("p", { className: "note", textContent: "Files in the plugins folder. Changes are picked up within about ten seconds." }),
    grid(["File", "State", "Provides", "Notes"], plugins.map((p) =>
      [p.file, p.state, p.provides.join(", "), [...p.problems, ...p.warnings].join("; ") || "–"])),
    el("h2", { textContent: `Agents, last ${llm.days} days` }),
    grid(["Questions", "Answered", "Refused", "Failed", "Used a fallback", "Text rejected by critic", "95% done within"],
      [[a.questions, a.answered, a.refused, a.failed, share(a.answered_with_fallback), share(a.text_rejected_by_critic),
        a.p95_seconds == null ? null : `${number(a.p95_seconds)} s`]]),
    el("h2", { textContent: "Language model calls" }),
    el("p", { className: llm.provider === "claude-plan" && !llm.claude_connected ? "warn" : "note", textContent: {
      stub: "Switched off. Everything runs with the fallbacks.",
      "claude-plan": llm.claude_connected ? `Your Claude subscription is connected. ${llm.claude_calls_today} of ${llm.claude_calls_per_day} calls used today.` : "Your Claude subscription is not connected. Start scripts/claude.sh on this computer.",
    }[llm.provider] ?? `Billed for each call. $${llm.spent_today_usd.toFixed(4)} spent today.` }),
    llm.calls.length
      ? grid(["Agent", "Model", "Prompt version", "Questions", "Answered from memory", "Failed", "Tokens in", "Tokens out", "Cost", "95% within"],
        llm.calls.map((c) => [c.agent, c.model, c.prompt_version, c.calls, c.remembered, c.failed, number(c.input_tokens), number(c.output_tokens),
          llm.provider === "claude-plan" ? "subscription" : `$${c.cost_usd.toFixed(4)}`, `${number(c.p95_ms / 1000)} s`]))
      : el("p", { className: "empty", textContent: "No calls yet." }),
  ];
}

// ---------- events ----------
$("#login-form").onsubmit = async (e) => {
  e.preventDefault();
  const error = e.target.querySelector(".error");
  error.textContent = "";
  try { await api("POST", "/login", Object.fromEntries(new FormData(e.target))); e.target.reset(); await load(); }
  catch (x) { error.textContent = x.message; }
};
$("#logout").onclick = async () => { await api("POST", "/logout"); show("login"); };
$("#system").onclick = (e) => busy(e.target, async () => output(...systemView(await api("GET", "/system"))));
$("#orders").onclick = (e) => busy(e.target, async () => output(...ordersView(await api("GET", "/order-plans"))));
$("#holdings").onclick = (e) => busy(e.target, async () => output(...holdingsView(await api("POST", "/advice", { scope: "holdings" }))));
$("#advice").onclick = (e) => busy(e.target, async () => output(...adviceView(await api("POST", "/advice", { scope: "best", min_turnover_cr: Number($("#turnover").value) }), "Best balance of the rules today")));
$("#add-part").onclick = () => addPart();
$("#add-rule").onclick = addRule;
$("#screen").onsubmit = (e) => {
  e.preventDefault();
  busy(e.submitter, async () => {
    const body = readForm();
    if ($("#rank").value) body.rank_by = $("#rank").value;
    const result = await api("POST", "/screens", body);
    output(heading(result), table(result, body));
  });
};
$("#backtest").onclick = (e) => busy(e.target, async () => {
  if (!$("#screen").reportValidity()) return;
  const form = readForm(), run = (amount) => api("POST", "/backtests", { ...form, amount });
  progress(el("p", { className: "empty", textContent: "Testing the screen on every past month…" }));
  output(...backtestView(await run(500_000), run));
});
const oneStock = () => {
  const symbol = $("#one-stock").value.trim().toUpperCase();
  if (!symbol) throw new Error("Enter the symbol of a stock, for example INFY.");
  return symbol;
};
$("#graph-one").onclick = (e) => busy(e.target, async () => openGraph(oneStock()));
$("#graph-close").onclick = () => $("#graph-box").close();
$("#graph-box").onclick = (e) => { if (e.target === e.currentTarget) e.currentTarget.close(); }; // a click beside it
$("#graph-box").onclose = () => { $("#graph-place").replaceChildren(); if (history.state?.graph) history.back(); };
$("#test-one").onclick = (e) => busy(e.target, async () => {
  const symbol = oneStock();
  if (!$("#screen").reportValidity()) return;
  progress(el("p", { className: "empty", textContent: `Testing these settings on every past month of ${symbol}…` }));
  output(...stockTestView(await testStocks(readForm(), [symbol])));
});
$("#one-stock").onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); $("#graph-one").click(); } };
$("#save").onclick = (e) => busy(e.target, async () => {
  if (!$("#screen").reportValidity()) return;
  const form = readForm(), strategyParts = [{ strategy_id: form.strategy_id, params: form.params, weight: form.weight }, ...form.more];
  if (byId(form.strategy_id).custom) throw new Error("This strategy is saved already. Start from a strategy that comes from a file.");
  const name = prompt("Name of the new strategy");
  if (!name) return;
  const body = { name, parts: strategyParts, need: form.need ?? 1, rules: form.extra_rules };
  if ($("#rank").value) body.rank_by = $("#rank").value;
  const { id } = await api("POST", "/custom-strategies", body);
  $("#rules").replaceChildren();
  await load(id);
  output(el("p", { textContent: `Saved “${name}” with its strategies, settings and criteria. It is now in the strategy list.` }));
});
$("#delete").onclick = (e) => busy(e.target, async () => {
  const s = byId(parts()[0].querySelector(".strategy").value);
  if (!confirm(`Delete the strategy “${s.name}”?`)) return;
  await api("DELETE", `/custom-strategies/${s.id}`);
  await load();
});
$("#ask").onsubmit = (e) => {
  e.preventDefault();
  busy(e.submitter, async () => {
    const { job_id } = await sendQuestion($("#question").value);
    const job = await finished(job_id, (now) => progress(el("p", { className: "empty", textContent: "The agents are working…" }), trail(now)));
    output(...answerView(job), el("h2", { textContent: "Agent messages" }), trail(job));
  });
};

load().catch(() => show("login"));
