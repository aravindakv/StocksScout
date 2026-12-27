"use strict";
/* A price graph with a cursor, without any library.

   graph({ load, range })   with tabs: `load(range)` returns the data of one period, as GET /api/chart gives it
   graph({ data, marks })   one fixed graph: data = { t: [dates], c: [prices] }, marks = numbers of the points with a dot

   Move the mouse or a finger over the graph, or use the arrow keys. */
const RANGES = { "1d": "1 day", "5d": "5 days", "1m": "1 month", "6m": "6 months", "1y": "1 year", "5y": "5 years", all: "All time" };

function graph({ load, data, range = "1y", marks = [], label = "Price" }) {
  const HEIGHT = 300, TOP = 14, BOTTOM = 28, RIGHT = 74, MONTH = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(" ");
  const make = (tag, props = {}, ...children) => { const n = Object.assign(document.createElement(tag), props); n.append(...children); return n; };
  const svg = (tag, attributes = {}, text) => {
    const n = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [k, v] of Object.entries(attributes)) n.setAttribute(k, v);
    if (text != null) n.textContent = text;
    return n;
  };
  const money = (v) => v.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const change = (v) => `${v < 0 ? "▼ −" : "▲ +"}${Math.abs(v).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}%`;
  const mood = (v) => (v == null ? "" : v < 0 ? "down" : "up");
  // "2026-12-24T09:15" or "2026-12-24". Read as text, so that the time zone of the computer changes nothing.
  const part = (t) => ({ y: t.slice(0, 4), m: MONTH[Number(t.slice(5, 7)) - 1], d: String(Number(t.slice(8, 10))), time: t.slice(11, 16) });
  const when = (t) => { const p = part(t); return `${p.d} ${p.m} ${p.y}${p.time ? `, ${p.time}` : ""}`; };

  const now = make("p", { className: "graph-now" }), read = make("p", { className: "graph-read" }), note = make("p", { className: "note" });
  const plot = make("div", { className: "graph-plot", tabIndex: 0 }), tabs = make("div", { className: "graph-tabs" });
  const box = make("figure", { className: "graph" }, now, plot, read, tabs, note);
  plot.setAttribute("role", "img");
  read.setAttribute("role", "status"); // read aloud when the arrow keys move the cursor
  tabs.setAttribute("role", "tablist");
  tabs.setAttribute("aria-label", "Period");
  const known = new Map();
  let shown = null, at = null, cursor = null, x, y;

  // ---------- drawing ----------
  /** Round numbers for the price axis, at most `count`. */
  function steps(low, high, count) {
    const raw = (high - low) / count, power = 10 ** Math.floor(Math.log10(raw)), step = [1, 2, 2.5, 5, 10].map((f) => f * power).find((s) => s >= raw);
    return Array.from({ length: count + 2 }, (_, i) => (Math.ceil(low / step) + i) * step).filter((v) => v <= high);
  }

  /** Where the time axis gets a label: at each new hour, day, month or year, as far as there is room. */
  function dates(t, room) {
    const days = t.length < 40 ? "d" : null, hours = new Set(t.map((s) => s.slice(0, 10))).size === 1 && part(t[0]).time;
    const span = Number(t.at(-1).slice(0, 4)) - Number(t[0].slice(0, 4));
    const key = hours ? (s) => s.slice(11, 13) : part(t[0]).time || days ? (s) => s.slice(0, 10) : span > 2 ? (s) => s.slice(0, 4) : (s) => s.slice(0, 7);
    const text = (s) => { const p = part(s); return hours ? p.time : part(t[0]).time || days ? `${p.d} ${p.m}` : span > 2 ? p.y : p.m === "Jan" ? p.y : p.m; };
    const news = t.map((s, i) => i).filter((i) => i === 0 ? Boolean(part(t[0]).time) && !hours : key(t[i]) !== key(t[i - 1]));
    const skip = Math.max(1, Math.ceil(news.length / Math.max(1, Math.floor(room / 64))));
    return news.filter((_, n) => n % skip === 0).map((i) => [i, text(t[i])]);
  }

  function draw() {
    const width = Math.floor(plot.clientWidth);
    if (!shown || !width) return;
    const { t, c } = shown.points, right = width - RIGHT, bottom = HEIGHT - BOTTOM, oneDay = shown.range === "1d";
    const all = oneDay && shown.base ? [...c, shown.base] : c, pad = (Math.max(...all) - Math.min(...all)) * 0.07 || all[0] * 0.01;
    const low = Math.min(...all) - pad, high = Math.max(...all) + pad;
    const slots = oneDay ? Math.max(75, c.length - 1) : Math.max(1, c.length - 1); // a day that is not over leaves room for the rest
    x = (i) => 6 + (i / slots) * (right - 12);
    y = (v) => TOP + ((high - v) / (high - low)) * (bottom - TOP);
    const line = c.map((v, i) => `${x(i).toFixed(1)},${y(v).toFixed(1)}`).join("L");
    const decimals = high - low < 5 ? 2 : high - low < 50 ? 1 : 0;
    const picture = svg("svg", { width, height: HEIGHT, viewBox: `0 0 ${width} ${HEIGHT}`, class: shown.mood });
    for (const v of steps(low, high, 5)) {
      picture.append(svg("line", { class: "grid", x1: 0, x2: right, y1: y(v), y2: y(v) }),
        svg("text", { x: right + 8, y: y(v) + 4 }, v.toLocaleString("en-IN", { minimumFractionDigits: decimals, maximumFractionDigits: decimals })));
    }
    for (const [i, text] of dates(t, right)) {
      picture.append(svg("text", { x: Math.min(Math.max(x(i), 18), right - 18), y: HEIGHT - 8, "text-anchor": "middle" }, text));
    }
    picture.append(svg("path", { class: "area", d: `M${x(0)},${bottom}L${line}L${x(c.length - 1)},${bottom}Z` }), svg("path", { class: "line", d: `M${line}` }));
    if (oneDay && shown.base) picture.append(svg("line", { class: "base", x1: 0, x2: right, y1: y(shown.base), y2: y(shown.base) }));
    for (const i of marks) picture.append(svg("circle", { class: "mark", cx: x(i), cy: y(c[i]), r: 5 }));
    cursor = svg("g", { class: "cursor", visibility: "hidden" });
    const [down, across, dot] = [svg("line", { y1: TOP, y2: bottom }), svg("line", { x1: 0, x2: right }), svg("circle", { r: 5 })];
    const tag = () => [svg("rect", { rx: 3, height: 22 }), svg("text", { class: "tag" })], [priceBox, priceText] = tag(), [timeBox, timeText] = tag();
    cursor.append(down, across, dot, priceBox, priceText, timeBox, timeText);
    const place = (node, values) => { for (const [k, v] of Object.entries(values)) node.setAttribute(k, v); };
    cursor.move = (i) => {
      const px = x(i), py = y(c[i]), time = when(t[i]), wide = time.length * 7 + 14, from = Math.min(Math.max(px - wide / 2, 0), right - wide);
      place(down, { x1: px, x2: px }); place(across, { y1: py, y2: py }); place(dot, { cx: px, cy: py });
      place(priceBox, { x: right + 2, y: py - 11, width: RIGHT - 2 }); place(priceText, { x: right + 8, y: py + 4 });
      place(timeBox, { x: from, y: bottom + 3, width: wide }); place(timeText, { x: from + 7, y: bottom + 18 });
      priceText.textContent = money(c[i]); timeText.textContent = time;
      cursor.setAttribute("visibility", "visible");
    };
    picture.append(cursor);
    plot.replaceChildren(picture);
    point(at);
  }

  // ---------- cursor ----------
  function point(i) {
    at = i;
    if (!shown) return;
    const { t, o, h, l, c, v } = shown.points;
    if (i == null) {
      cursor?.setAttribute("visibility", "hidden");
      const top = Math.max(...(h?.length ? h : c)), bottom = Math.min(...(l?.length ? l : c));
      read.textContent = `Highest ₹${money(top)}, lowest ₹${money(bottom)} in this period`;
      return;
    }
    cursor?.move(i);
    const facts = o ? [`open ${money(o[i])}`, `high ${money(h[i])}`, `low ${money(l[i])}`, `close ${money(c[i])}`] : [`₹${money(c[i])}`];
    if (v?.[i]) facts.push(`volume ${v[i].toLocaleString("en-IN", { notation: "compact", maximumFractionDigits: 1 })}`);
    if (shown.base) facts.push(`${change((c[i] / shown.base - 1) * 100)} since the start`);
    if (marks.includes(i)) facts.push("matched");
    read.textContent = `${shown.unit === "week" ? "Week to " : ""}${when(t[i])}: ${facts.join(", ")}`;
  }
  const nearest = (e) => {
    const n = shown.points.c.length, step = n > 1 ? x(1) - x(0) : 1;
    return Math.min(n - 1, Math.max(0, Math.round((e.clientX - plot.getBoundingClientRect().left - x(0)) / step)));
  };
  plot.onpointermove = plot.onpointerdown = (e) => { if (shown && x) point(nearest(e)); };
  plot.onpointerleave = (e) => { if (e.pointerType === "mouse") point(null); }; // a finger leaves its mark, to be read
  plot.onblur = () => point(null);
  plot.onkeydown = (e) => {
    if (!shown) return;
    const last = shown.points.c.length - 1, from = at ?? last + 1;
    const to = { ArrowLeft: from - 1, ArrowRight: from + 1, PageUp: from - 10, PageDown: from + 10, Home: 0, End: last }[e.key];
    if (to != null) { e.preventDefault(); point(Math.min(last, Math.max(0, to))); }
    if (e.key === "Escape" && at != null) { e.stopPropagation(); e.preventDefault(); point(null); }
  };

  // ---------- periods ----------
  function show(d) {
    const points = d.points ?? d, { c } = points, moved = d.changes ? d.changes[d.range] : (c.at(-1) / c[0] - 1) * 100;
    at = null;
    if (!c.length) {
      shown = null;
      plot.replaceChildren(make("p", { className: "empty", textContent: "No prices within the day yet. They come with the next scripts/sync.sh." }));
      now.textContent = read.textContent = note.textContent = "";
    } else {
      shown = { ...d, points, base: d.base ?? c[0], mood: mood(moved) };
      now.replaceChildren(make("strong", { textContent: `₹${money(d.price ?? c.at(-1))}` }), " ", make("span", { className: mood(moved), textContent: change(moved) }),
        ` ${d.range === "all" ? "since the first price" : d.range ? `in ${RANGES[d.range]}` : `since ${when(points.t[0])}`}`);
      note.textContent = d.shorter ? `The prices begin on ${when(points.t[0])}, so this is less than ${RANGES[d.range]}.`
        : d.range === "1d" ? "The dotted line is the closing price of the day before." : "";
      draw();
      plot.setAttribute("aria-label", `${label}, ${when(points.t[0])} to ${when(points.t.at(-1))}. ${read.textContent} Use the arrow keys to read single prices.`);
    }
    for (const b of tabs.children) {
      const v = d.changes?.[b.dataset.range];
      b.setAttribute("aria-selected", b.dataset.range === d.range);
      b.tabIndex = b.dataset.range === d.range ? 0 : -1;
      b.lastChild.textContent = v == null ? "–" : change(v).slice(2);
      b.lastChild.className = mood(v);
    }
  }
  async function choose(r, again = false) {
    range = r;
    try {
      if (again || !known.has(r)) { box.setAttribute("aria-busy", "true"); known.set(r, await load(r)); }
      if (range === r) { const keep = again ? at : null; show(known.get(r)); if (keep != null && shown) point(Math.min(keep, shown.points.c.length - 1)); }
    } catch (e) {
      if (range === r && !again) { shown = null; plot.replaceChildren(make("p", { className: "error", textContent: e.message })); now.textContent = read.textContent = note.textContent = ""; }
    } finally { if (range === r) box.removeAttribute("aria-busy"); }
  }

  if (load) {
    for (const [r, name] of Object.entries(RANGES)) {
      const b = make("button", { type: "button", onclick: () => choose(r) }, make("span", { textContent: name }), make("small", { textContent: "–" }));
      b.dataset.range = r;
      b.setAttribute("role", "tab");
      tabs.append(b);
    }
    tabs.onkeydown = (e) => {
      const all = [...tabs.children], next = all.indexOf(document.activeElement) + { ArrowLeft: -1, ArrowRight: 1 }[e.key];
      if (all[next]) { all[next].focus(); all[next].click(); }
    };
    choose(range);
    // Prices within the day can still move. Nobody looks at a graph that has left the page.
    const timer = setInterval(() => {
      if (!box.isConnected) clearInterval(timer);
      else if (!document.hidden && ["1d", "5d"].includes(range)) choose(range, true);
    }, 60_000);
  } else {
    tabs.remove();
    show(data);
  }
  new ResizeObserver(draw).observe(plot);
  return box;
}
