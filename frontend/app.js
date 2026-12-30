import { PriceChart, dayOf, describe, group } from "./chart.js";

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const num = (n, d = 2) => n.toLocaleString("en-IN", { minimumFractionDigits: d, maximumFractionDigits: d });
const inr = (n) => (n < 0 ? "−₹" : "₹") + num(Math.abs(n));
const when = (ts) => new Intl.DateTimeFormat("en-IN", { timeZone: "Asia/Kolkata", day: "numeric",
  month: "short", hour: "numeric", minute: "2-digit" }).format(ts * 1000);
const tone = (n) => (n > 0 ? "up" : n < 0 ? "down" : "");
const arrow = (n) => (n > 0 ? "▲ " : n < 0 ? "▼ " : "");
const signed = (n) => (n > 0 ? "+" : "") + inr(n);
const pct = (n) => `${arrow(n)}${num(Math.abs(n))}%`;

const store = {
  prefix: "",
  get(key, fallback) { try { return JSON.parse(localStorage.getItem(this.prefix + key)) ?? fallback; } catch { return fallback; } },
  set(key, value) { localStorage.setItem(this.prefix + key, JSON.stringify(value)); },
};
const state = {
  quotes: new Map(), status: null, portfolio: null, orders: null, symbol: "RELIANCE",
  filter: "all", range: "1D", kind: "candles", side: "BUY", type: "MARKET",
  stars: new Set(), bars: [],
};

async function api(path, options = {}) {
  if (options.body) options = { ...options, body: JSON.stringify(options.body), headers: { "Content-Type": "application/json" } };
  let res;
  try { res = await fetch("/api" + path, options); }
  catch { throw new Error("Can't reach the simulator. Check that the server is running, then try again."); }
  const data = await res.json().catch(() => null);
  if (res.status === 401 && document.body.dataset.user) { // the session ended elsewhere or expired
    sessionStorage.setItem("ended", "1");
    location.reload();
  }
  if (!res.ok) throw Object.assign(new Error(typeof data?.detail === "string" ? data.detail : "Check the values you entered and try again."), { status: res.status });
  return data;
}

function toast(text) {
  const el = document.createElement("div");
  el.className = "toast";
  el.textContent = text;
  $("toasts").append(el);
  setTimeout(() => el.remove(), 5000);
}

/** Replace markup only when it changed, keeping keyboard focus on the same control. */
function setHTML(el, html) {
  if (el._html === html) return;
  const key = el.contains(document.activeElement) ? document.activeElement.dataset.key : null;
  el.innerHTML = el._html = html;
  if (key) el.querySelector(`[data-key="${CSS.escape(key)}"]`)?.focus();
}

function segmented(id, value, onPick) {
  const root = typeof id === "string" ? $(id) : id;
  const paint = (v) => root.querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", b.dataset.v === v));
  root.addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (b) { paint(b.dataset.v); onPick(b.dataset.v); }
  });
  paint(value);
  return paint;
}

// --- header and stock list ------------------------------------------------
function renderStatus() {
  const s = state.status;
  setHTML($("status"), `<b>${s.open ? "● Market open" : "○ Market closed"}</b> · Replaying ${esc(when(s.replay_ts))}`);
}

function renderIndices() {
  setHTML($("indices"), [...state.quotes.values()].filter((q) => !q.tradable).map((q) =>
    `<a href="#/stock/${q.symbol}" data-key="${q.symbol}">${esc(q.name)}<b>${num(q.price)}</b><span class="${tone(q.change)}">${pct(q.change_pct)}</span></a>`).join(""));
}

const rows = new Map();
function row(q) {
  if (rows.has(q.symbol)) return rows.get(q.symbol);
  const li = document.createElement("li");
  li.innerHTML = `<button class="star" aria-label="Keep ${esc(q.name)} in watchlist"><svg><use href="#i-star"/></svg></button>
    <a href="#/stock/${q.symbol}"><b>${q.symbol}</b><b></b><small>${esc(q.name)}</small><span></span></a>`;
  const [star, link] = li.children;
  star.onclick = () => {
    state.stars.has(q.symbol) ? state.stars.delete(q.symbol) : state.stars.add(q.symbol);
    store.set("stars", [...state.stars]);
    renderList();
  };
  rows.set(q.symbol, li);
  return Object.assign(li, { star, link, priceEl: link.children[1], changeEl: link.children[3] });
}

function renderList() {
  const text = $("search").value.trim().toLowerCase();
  let list = [...state.quotes.values()].filter((q) => q.tradable
    && `${q.symbol} ${q.name} ${q.sector}`.toLowerCase().includes(text));
  if (state.filter === "starred") list = list.filter((q) => state.stars.has(q.symbol));
  if (state.filter === "up") list = list.filter((q) => q.change > 0).sort((a, b) => b.change_pct - a.change_pct);
  if (state.filter === "down") list = list.filter((q) => q.change < 0).sort((a, b) => a.change_pct - b.change_pct);
  const items = list.map((q) => {
    const li = row(q);
    li.priceEl.textContent = num(q.price);
    li.changeEl.textContent = pct(q.change_pct);
    li.changeEl.className = tone(q.change);
    li.star.setAttribute("aria-pressed", state.stars.has(q.symbol));
    li.link.toggleAttribute("aria-current", q.symbol === state.symbol);
    return li;
  });
  const ul = $("stocks");
  const same = items.length === ul.children.length && items.every((li, i) => li === ul.children[i]);
  // Prices reshuffle gainers and losers; don't move rows out from under the keyboard.
  if (!same && !(ul.contains(document.activeElement) && items.length === ul.children.length)) ul.replaceChildren(...items);
  const empty = $("stocks-empty");
  empty.hidden = items.length > 0;
  empty.textContent = !state.quotes.size ? "Loading prices…"
    : text ? "No stocks match your search."
    : state.filter === "starred" ? "Your watchlist is empty. Tap the star next to a stock to add it."
    : "None right now.";
}

// --- quote and chart ------------------------------------------------------
const chart = new PriceChart($("chart"), (b) => {
  if (!b) return ($("readout").textContent = "");
  const d = describe(b, state.range);
  $("readout").textContent = state.kind === "table" ? ""
    : `${d.when}  ·  Open ${d.open}  ·  High ${d.high}  ·  Low ${d.low}  ·  Close ${d.close}  ·  Volume ${d.volume}`;
});

function renderQuote() {
  const q = state.quotes.get(state.symbol);
  if (!q) return;
  $("q-name").textContent = q.name;
  $("q-meta").textContent = q.tradable ? `${q.symbol} · NSE · ${q.sector}` : "Index";
  $("q-price").textContent = num(q.price);
  $("q-change").textContent = `${arrow(q.change)}${num(Math.abs(q.change))} (${num(Math.abs(q.change_pct))}%)`;
  $("q-change").className = tone(q.change);
  setHTML($("q-stats"), [["Open", num(q.open)], ["Day high", num(q.high)], ["Day low", num(q.low)],
    ["Previous close", num(q.prev_close)], ["Volume", q.volume ? num(q.volume, 0) : "–"]]
    .map(([k, v]) => `<div><dt>${k}</dt><dd>${v}</dd></div>`).join(""));
}

let chartRequest = 0;
async function loadChart(fresh = false) {
  const id = ++chartRequest, { symbol, range } = state;
  if (fresh) {
    state.bars = [];
    renderChart("Loading prices…");
  }
  const intraday = range === "1D" || range === "1W";
  const count = { "1D": 200, "1W": 1000, "1M": 22, "6M": 125, "1Y": 250 }[range];
  try {
    let bars = await api(`/stocks/${symbol}/candles?interval=${intraday ? "2m" : "1d"}&limit=${count}`);
    if (id !== chartRequest) return;
    if (intraday && bars.length) {
      const days = [...new Set(bars.map((b) => dayOf(b.time)))].slice(range === "1D" ? -1 : -5);
      bars = bars.filter((b) => dayOf(b.time) >= days[0]);
    }
    state.bars = bars;
    renderChart("No prices for this period yet.");
  } catch (e) {
    if (id === chartRequest && !state.bars.length) renderChart(e.message);
  }
}

function renderChart(emptyText = "") {
  const { bars, range, kind } = state, table = kind === "table";
  $("plot").hidden = table;
  $("chart-table").hidden = !table;
  $("chart-empty").textContent = emptyText;
  $("chart-empty").hidden = bars.length > 0;
  chart.set(bars, range, kind);
  const name = state.quotes.get(state.symbol)?.name ?? state.symbol;
  if (bars.length) {
    const first = bars[0].open, last = bars.at(-1).close;
    $("chart").setAttribute("aria-label", `${name}, ${range} price chart. From ${num(first)} to ${num(last)}, `
      + `low ${num(Math.min(...bars.map((b) => b.low)))}, high ${num(Math.max(...bars.map((b) => b.high)))}. Use the left and right arrow keys to read candles.`);
  }
  if (table) {
    $("readout").textContent = "";
    const list = group(bars, { "1D": 5, "1W": 15 }[range] ?? 1, range === "1D" || range === "1W").toReversed();
    setHTML($("chart-table"), list.length ? `<table><thead><tr><th>Time</th><th>Open</th><th>High</th><th>Low</th><th>Close</th><th>Volume</th></tr></thead><tbody>${
      list.map((b) => { const d = describe(b, range);
        return `<tr><td>${d.when}</td><td>${d.open}</td><td>${d.high}</td><td>${d.low}</td><td>${d.close}</td><td>${d.volume}</td></tr>`; }).join("")
    }</tbody></table>` : `<p class="empty">${esc(emptyText)}</p>`);
  }
}

// --- order ticket ---------------------------------------------------------
const HINTS = {
  MARKET: "Trades straight away at the current price.",
  LIMIT: { BUY: "Buys only if the price falls to your limit or lower.", SELL: "Sells only if the price rises to your limit or higher." },
};

function sellable(symbol) {
  const held = state.portfolio?.holdings.find((h) => h.symbol === symbol)?.quantity ?? 0;
  const waiting = (state.orders ?? []).filter((o) => o.symbol === symbol && o.side === "SELL" && o.status === "OPEN")
    .reduce((n, o) => n + o.quantity, 0);
  return { held, free: held - waiting };
}

function renderTicket() {
  const q = state.quotes.get(state.symbol);
  if (!q) return;
  $("t-title").textContent = q.tradable ? `Trade ${q.symbol}` : q.name;
  $("order").hidden = !q.tradable;
  $("t-index").hidden = q.tradable;
  const { held, free } = sellable(q.symbol);
  $("t-held").textContent = !held ? "You don't own any shares yet."
    : free === held ? `You own ${num(held, 0)}.` : `You own ${num(held, 0)}, ${num(free, 0)} free to sell.`;
  $("t-hint").textContent = state.type === "MARKET" ? HINTS.MARKET : HINTS.LIMIT[state.side];
  $("limit-field").hidden = state.type === "MARKET";
  $("t-closed").hidden = !state.status || state.status.open;
  $("submit").textContent = `${state.side === "BUY" ? "Buy" : "Sell"} ${q.symbol}`;
  $("submit").dataset.side = state.side;
}

function readTicket() {
  const quantity = $("qty").valueAsNumber, limit = $("limit").valueAsNumber;
  if (!Number.isInteger(quantity) || quantity < 1) return { error: "Enter a whole number of shares, 1 or more.", field: "qty" };
  if (state.type === "LIMIT" && !(limit > 0)) return { error: "Enter the limit price you want.", field: "limit" };
  if (state.type === "LIMIT" && Math.abs(limit * 100 - Math.round(limit * 100)) > 1e-6) return { error: "Use at most 2 decimal places in the limit price.", field: "limit" };
  const body = { symbol: state.symbol, side: state.side, type: state.type, quantity };
  if (state.type === "LIMIT") body.limit_price = limit;
  return { body };
}

let previewRequest = 0, previewTimer;
async function preview() {
  const id = ++previewRequest, { body } = readTicket();
  if (!body || !state.quotes.get(state.symbol)?.tradable) return setHTML($("sum"), "");
  try {
    const { type, ...params } = body;
    const p = await api("/orders/preview?" + new URLSearchParams(params));
    if (id !== previewRequest) return;
    setHTML($("sum"), [[state.type === "MARKET" ? "Value (estimate)" : "Value at limit", p.value], ["Taxes and charges", p.charges],
      [state.side === "BUY" ? "You pay" : "You get", p.total]]
      .map(([k, v]) => `<div><dt>${k}</dt><dd>${inr(v)}</dd></div>`).join(""));
  } catch { if (id === previewRequest) setHTML($("sum"), ""); }
}
function ticketChanged() {
  showError("");
  renderTicket();
  clearTimeout(previewTimer);
  previewTimer = setTimeout(preview, 150);
}
function showError(text, field) {
  $("t-error").textContent = text;
  for (const f of ["qty", "limit"]) $(f).toggleAttribute("aria-invalid", false);
  if (field) { $(field).setAttribute("aria-invalid", "true"); $(field).focus(); }
}

const orderText = (o) => `${o.side === "BUY" ? "Bought" : "Sold"} ${num(o.quantity, 0)} ${o.symbol} at ${inr(o.fill_price)}`;

$("order").addEventListener("submit", async (e) => {
  e.preventDefault();
  const { body, error, field } = readTicket();
  if (error) return showError(error, field);
  showError("");
  $("submit").disabled = true;
  try {
    const o = await api("/orders", { method: "POST", body });
    // Record it now so the next refresh doesn't announce the same order again.
    state.orders = [o, ...(state.orders ?? [])];
    toast(o.status === "FILLED" ? orderText(o)
      : `Order placed: ${o.side === "BUY" ? "buy" : "sell"} ${num(o.quantity, 0)} ${o.symbol}. It's waiting in Orders.`);
    await loadAccount();
    loadProgress();
  } catch (err) { showError(err.message); }
  finally { $("submit").disabled = false; }
});
$("max").onclick = () => {
  const q = state.quotes.get(state.symbol);
  if (!q || !state.portfolio) return;
  const price = state.type === "LIMIT" && $("limit").valueAsNumber > 0 ? $("limit").valueAsNumber : q.price;
  // 0.13% leaves room for the charges; the server does the exact check.
  const max = state.side === "SELL" ? sellable(q.symbol).free : Math.floor(state.portfolio.available_cash / (price * 1.0013));
  if (max < 1) return showError(state.side === "SELL" ? "You have no shares free to sell." : "You don't have enough cash for one share.");
  $("qty").value = max;
  ticketChanged();
};
$("qty").oninput = $("limit").oninput = ticketChanged;

// --- portfolio and orders -------------------------------------------------
function renderPortfolio() {
  const p = state.portfolio;
  if (!p) return;
  $("cash").textContent = inr(p.available_cash);
  const pnl = (n, percent) => `<span class="${tone(n)}">${arrow(n)}${signed(n)}${percent === undefined ? "" : ` (${num(Math.abs(percent))}%)`}</span>`;
  setHTML($("p-summary"), `<div><dt>Total value</dt><dd class="big">${inr(p.total_value)}</dd>${pnl(p.total_pnl, p.total_pnl_pct)} <small>since you started with ${inr(p.starting_cash)}</small></div>`
    + [["Invested", inr(p.invested)], ["Current value", inr(p.holdings_value)], ["Unrealised profit/loss", pnl(p.unrealized_pnl)], ["Realised profit/loss", pnl(p.realized_pnl)]]
      .map(([k, v]) => `<div><dt>${k}</dt><dd>${v}</dd></div>`).join(""));
  setHTML($("holdings"), p.holdings.length ? `<table class="stack"><thead><tr><th>Stock</th><th>Shares</th><th>Average cost</th><th>Price</th><th>Invested</th><th>Value</th><th>Profit/loss</th></tr></thead><tbody>${
    p.holdings.map((h) => `<tr><td><a href="#/stock/${h.symbol}" data-key="${h.symbol}"><b>${h.symbol}</b></a><small>${esc(h.name)}</small></td>
      <td data-l="Shares">${num(h.quantity, 0)}</td><td data-l="Average cost">${num(h.avg_cost)}</td><td data-l="Price">${h.price === null ? "–" : num(h.price)}</td>
      <td data-l="Invested">${inr(h.invested)}</td><td data-l="Value">${inr(h.value)}</td><td data-l="Profit/loss">${pnl(h.pnl, h.pnl_pct)}</td></tr>`).join("")
  }</tbody></table><small>Average cost includes taxes and charges.</small>`
    : `<p class="empty">You don't own any stocks yet. <a href="#/">Pick one from Markets</a> to make your first trade.</p>`);
}

const STATUS = { OPEN: "Waiting", FILLED: "Filled", CANCELLED: "Cancelled", REJECTED: "Rejected" };
function renderOrders() {
  const list = [...(state.orders ?? [])].sort((a, b) => (b.status === "OPEN") - (a.status === "OPEN"));
  setHTML($("orders"), list.length ? `<table class="stack"><thead><tr><th>Order</th><th>Shares</th><th>Type</th><th>Price</th><th>Charges</th><th>Profit/loss</th><th>Status</th><th><span class="sr">Action</span></th></tr></thead><tbody>${
    list.map((o) => `<tr><td><b class="${o.side === "BUY" ? "up" : "down"}">${o.side === "BUY" ? "Buy" : "Sell"}</b> <a href="#/stock/${o.symbol}" data-key="s${o.id}"><b>${o.symbol}</b></a><small>${when(o.filled_at ?? o.created_at)}</small></td>
      <td data-l="Shares">${num(o.quantity, 0)}</td><td data-l="Type">${o.type === "LIMIT" ? `Limit ${num(o.limit_price)}` : "Market"}</td>
      <td data-l="Price">${o.fill_price === null ? "–" : num(o.fill_price)}</td><td data-l="Charges">${o.charges === null ? "–" : inr(o.charges)}</td>
      <td data-l="Profit/loss">${o.realized_pnl === null ? "–" : `<span class="${tone(o.realized_pnl)}">${signed(o.realized_pnl)}</span>`}</td>
      <td data-l="Status">${STATUS[o.status]}${o.reason ? `<small>${esc(o.reason)}</small>` : ""}</td>
      <td>${o.status === "OPEN" ? `<button class="outline" data-cancel="${o.id}" data-key="c${o.id}" aria-label="Cancel ${o.symbol} order">Cancel</button>` : ""}</td></tr>`).join("")
  }</tbody></table>` : `<p class="empty">${state.orders ? "No orders yet. Orders you place will show up here." : "Loading orders…"}</p>`);
}
$("orders").addEventListener("click", async (e) => {
  const button = e.target.closest("[data-cancel]");
  if (!button) return;
  button.disabled = true;
  try { await api(`/orders/${button.dataset.cancel}`, { method: "DELETE" }); toast("Order cancelled"); }
  catch (err) { toast(err.message); button.disabled = false; }
  loadAccount(true);
  loadProgress();
});

async function loadAccount(quiet = false) {
  try {
    const [portfolio, orders] = await Promise.all([api("/portfolio"), api("/orders")]);
    const waiting = new Set((state.orders ?? []).filter((o) => o.status === "OPEN").map((o) => o.id));
    if (!quiet) for (const o of orders) {
      if (waiting.has(o.id) && o.status === "FILLED") toast(orderText(o));
      if (waiting.has(o.id) && o.status === "REJECTED") toast(`${o.symbol} order rejected: ${o.reason}`);
    }
    Object.assign(state, { portfolio, orders });
    renderPortfolio(); renderOrders(); renderTicket();
  } catch { /* the status line already says the connection is down */ }
}

// --- starting amount ------------------------------------------------------
function openStart(first) {
  $("s-h").textContent = first ? "Welcome. How much do you want to start with?" : "Start over with a new amount?";
  $("s-text").textContent = first
    ? "It's virtual money, so pick any amount. Prices are real ones from 35 days ago, replayed as if they were happening now."
    : "This closes your current portfolio. Your holdings and order history will be cleared, and you can't undo it. You keep your XP, lessons and badges.";
  $("s-ok").textContent = first ? "Start trading" : "Clear and start over";
  $("s-cancel").textContent = first ? "Keep ₹1 lakh" : "Cancel";
  $("s-error").textContent = "";
  $("start").showModal();
}
document.querySelector(".presets").onclick = (e) => { if (e.target.dataset.cash) $("s-cash").value = e.target.dataset.cash; };
$("restart").onclick = () => openStart(false);
$("s-cancel").onclick = () => $("start").close();
$("start").addEventListener("close", () => store.set("welcomed", true));
$("start-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const cash = $("s-cash").valueAsNumber;
  if (!(cash >= 1) || cash > 1e11) return ($("s-error").textContent = "Enter an amount from ₹1 to ₹10,000 crore.");
  $("s-ok").disabled = true;
  try {
    await api("/portfolio/reset", { method: "POST", body: { starting_cash: cash.toFixed(2) } });
    $("start").close();
    state.orders = [];
    await loadAccount();
    toast(`You're starting with ${inr(cash)}`);
  } catch (err) { $("s-error").textContent = err.message; }
  finally { $("s-ok").disabled = false; }
});

// --- learning: levels, lessons, missions, badges ---------------------------
const icon = (name) => `<svg aria-hidden="true"><use href="#i-${name}"/></svg>`;

async function loadProgress() {
  try {
    const p = state.progress = await api("/progress");
    for (const n of p.new) toast(n.kind === "badge" ? `Badge earned: ${n.title}` : `Mission complete: ${n.title}. +${n.xp} XP`);
    if (state.level && p.level.number > state.level) toast(`Level up! You've reached level ${p.level.number}, ${p.level.name}`);
    state.level = p.level.number;
    renderProgress();
  } catch { /* the status line already says the connection is down */ }
}

function renderProgress() {
  const { xp, level, streak, missions, badges, lessons, daily } = state.progress;
  $("level").hidden = false;
  setHTML($("level"), `<small>Level ${level.number} · ${esc(level.name)}</small><b>${num(xp, 0)} XP</b>`);

  const nextMission = missions.find((m) => !m.done);
  $("next").hidden = !nextMission;
  if (nextMission) setHTML($("next"), `<small>Next mission · ${nextMission.xp} XP</small><br><b>${esc(nextMission.title)}</b><br>${esc(nextMission.task)}`);

  const part = level.next ? (xp - level.floor) / (level.next - level.floor) : 1;
  setHTML($("l-level"), `<h2>Level ${level.number}</h2><p class="big">${esc(level.name)}</p>
    <div class="bar" role="progressbar" aria-label="Progress to next level" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.round(part * 100)}"><i></i></div>
    <small>${level.next ? `${num(xp, 0)} XP. ${num(level.next - xp, 0)} more to reach level ${level.number + 1}.` : `${num(xp, 0)} XP. You've reached the top level.`}</small>`);

  $("l-level").querySelector("i").style.transform = `scaleX(${part})`;

  const dayName = (d) => new Intl.DateTimeFormat("en-IN", { weekday: "short", timeZone: "UTC" }).format(new Date(d));
  setHTML($("l-streak"), `<h2>Learning streak</h2><p class="big">${streak.current} ${streak.current === 1 ? "day" : "days"}</p>
    <ul class="week">${streak.week.map((d) => `<li class="${d.done ? "done" : ""}"><span>${d.done ? icon("check") : ""}</span>${dayName(d.date)}<span class="sr">${d.done ? "done" : "not done"}</span></li>`).join("")}</ul>
    <small>${streak.today ? "Done for today." : "Pass a lesson or answer today's question to keep it going."} Best: ${streak.best}.</small>`);

  setHTML($("daily"), `<h2>Today's question</h2><fieldset${daily.answered ? " disabled" : ""}><legend>${esc(daily.question)}</legend>${
    options("daily", daily.options, daily.answered ? daily : null)}</fieldset>${daily.answered
    ? `<p>${esc(daily.why)}</p><small>A new question arrives tomorrow.</small>`
    : `<p class="error" role="alert"></p><button class="submit">Check answer</button><small>10 XP if you're right, 5 XP for trying. One try a day.</small>`}`);

  setHTML($("lessons"), `<ul class="items">${lessons.map((l, i) => `<li class="${l.done ? "done" : ""}"><a href="#/learn/${l.id}" data-key="${l.id}">
    <span class="dot">${l.done ? icon("check") : i + 1}</span><span><b>${esc(l.title)}</b><small>${l.minutes} min read and a 3-question quiz</small></span><em>${l.done ? "Passed" : `${l.xp} XP`}</em></a></li>`).join("")}</ul>`);
  setHTML($("missions"), `<ul class="items">${missions.map((m, i) => `<li class="${m.done ? "done" : ""}"><div>
    <span class="dot">${m.done ? icon("check") : i + 1}</span><span><b>${esc(m.title)}</b><br>${esc(m.task)}<small>${esc(m.why)}</small></span>
    <em>${m.done ? "Done" : m.need > 1 ? `${m.have} of ${m.need} · ${m.xp} XP` : `${m.xp} XP`}</em></div></li>`).join("")}</ul>`);
  setHTML($("badges"), `<ul class="badges">${badges.map((b) => `<li class="${b.earned ? "done" : ""}"><span class="dot">${icon(b.earned ? "medal" : "lock")}</span>
    <span><b>${esc(b.title)}</b>${b.earned ? " · Earned" : ""}<small>${esc(b.how)}</small></span></li>`).join("")}</ul>`);
}

/** Radio answers; `result` marks the chosen and correct ones. */
function options(name, list, result) {
  return list.map((text, i) => {
    const right = result && result.answer === i, wrong = result && result.choice === i && !result.correct;
    return `<label class="option ${right ? "right" : wrong ? "wrong" : ""}"><input type="radio" name="${name}" value="${i}"${result?.choice === i ? " checked" : ""}>${esc(text)}${
      right ? '<b class="up">✓ Correct</b>' : wrong ? '<b class="down">✗ Your answer</b>' : ""}</label>`;
  }).join("");
}

$("daily").addEventListener("submit", async (e) => {
  e.preventDefault();
  const form = e.currentTarget, choice = form.elements.daily?.value, button = form.querySelector(".submit");
  const error = form.querySelector(".error");
  if (!choice) return (error.textContent = "Pick an answer first.");
  button.disabled = true;
  try {
    const r = await api("/daily", { method: "POST", body: { choice: Number(choice) } });
    toast(`${r.correct ? "Correct!" : "Not quite."} +${r.xp} XP`);
    await loadProgress();
  } catch (err) { error.textContent = err.message; button.disabled = false; }
});

async function openLesson(id) {
  const box = $("lesson");
  box._html = null;
  box.innerHTML = '<p class="empty">Loading lesson…</p>';
  let lesson;
  try { lesson = await api(`/lessons/${id}`); }
  catch (e) {
    if (state.lesson === id) box.innerHTML = `<p class="empty">${esc(e.message)}</p>`;
    return;
  }
  if (state.lesson !== id) return; // they have moved on
  box.innerHTML = `<h1 id="lesson-h">${esc(lesson.title)}</h1><small>${lesson.minutes} minute read</small>
    ${lesson.body.map((p) => `<p>${esc(p)}</p>`).join("")}
    <form class="quiz"><h2>Check what you learned</h2>${lesson.questions.map((q, i) =>
      `<fieldset><legend>${i + 1}. ${esc(q.q)}</legend>${options(`q${i}`, q.options)}<div class="after"></div></fieldset>`).join("")}
      <p class="error" role="alert"></p><div class="outcome" role="status"></div><button class="submit">Check answers</button></form>`;
  const form = box.querySelector("form"), button = form.querySelector(".submit"), error = form.querySelector(".error");
  form.onsubmit = async (e) => {
    e.preventDefault();
    const picked = lesson.questions.map((_, i) => form.elements[`q${i}`].value);
    const missing = picked.indexOf("");
    error.textContent = "";
    if (missing >= 0) {
      error.textContent = `Answer question ${missing + 1} first.`;
      return form.elements[`q${missing}`][0].focus();
    }
    button.disabled = true;
    try {
      const r = await api(`/lessons/${id}/quiz`, { method: "POST", body: { answers: picked.map(Number) } });
      form.querySelectorAll("fieldset").forEach((f, i) => {
        const res = r.results[i];
        f.querySelectorAll(".option").forEach((o, j) => {
          o.classList.toggle("right", res.correct ? j === Number(picked[i]) : j === res.answer);
          o.classList.toggle("wrong", !res.correct && j === Number(picked[i]));
        });
        f.querySelector(".after").innerHTML = `<b class="${res.correct ? "up" : "down"}">${res.correct ? "✓ Correct." : "✗ Not quite."}</b> ${
          res.why ? esc(res.why) : "Look through the lesson again for this one."}`;
        f.disabled = r.passed;
      });
      form.querySelector(".outcome").innerHTML = r.passed
        ? `<p><b>You got ${r.score} of ${r.total} and passed.</b>${r.xp ? ` +${r.xp} XP` : ""} <a href="#/learn">Back to all lessons</a></p>`
        : `<p><b>You got ${r.score} of ${r.total}.</b> You need 2 to pass. Change your answers and try again.</p>`;
      button.hidden = r.passed;
      loadProgress();
    } catch (err) { error.textContent = err.message; }
    finally { button.disabled = false; }
  };
}

// --- routing --------------------------------------------------------------
function route(initial) {
  const [, view, symbol] = location.hash.split("/");
  const lesson = view === "learn" && /^[a-z]+$/.test(symbol ?? "") ? symbol : null;
  const page = lesson ? "lesson" : ["portfolio", "orders", "learn", "account"].includes(view) ? view : "markets";
  state.lesson = lesson;
  document.body.dataset.view = page;
  const stock = view === "stock" && /^[A-Z0-9]+$/.test(symbol ?? "") ? symbol : null;
  document.body.toggleAttribute("data-stock", Boolean(stock));
  document.querySelectorAll("[data-nav]").forEach((a) =>
    a.dataset.nav === (lesson ? "learn" : page) ? a.setAttribute("aria-current", "page") : a.removeAttribute("aria-current"));
  if (stock && stock !== state.symbol) {
    state.symbol = stock;
    $("limit").value = "";
    $("qty").value = 1;
    showError("");
  }
  if (lesson) openLesson(lesson);
  if (page === "learn") loadProgress();
  if (page === "markets") { renderList(); renderQuote(); renderTicket(); loadChart(true); preview(); }
  if (initial !== true) {
    if (!stock || innerWidth <= 800) scrollTo(0, 0);
    if (!stock) $("main").focus({ preventScroll: true });
  }
}
// --- live prices ----------------------------------------------------------
let ticks = 0, retry = 1000;
function connect() {
  const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/quotes`);
  ws.onmessage = (e) => {
    const { status, quotes } = JSON.parse(e.data);
    const firstPrices = !state.quotes.size && quotes.length;
    retry = 1000;
    state.status = status;
    state.quotes = new Map(quotes.map((q) => [q.symbol, q]));
    renderStatus(); renderIndices(); renderList(); renderQuote(); renderTicket();
    if (firstPrices) { loadChart(true); preview(); }
    if (document.hidden || !status.open) { if (!status.open) loadAccount(); return; }
    ticks++;
    if (ticks % 3 === 0) { loadAccount(); preview(); }
    if (ticks % 15 === 0) loadProgress();
    if (ticks % 5 === 0 && document.body.dataset.view === "markets") loadChart();
  };
  ws.onclose = (e) => {
    if (e.code === 4401) return loadAccount(); // that request finds out we are logged out
    setHTML($("status"), "<b>Connection lost.</b> Reconnecting…");
    setTimeout(connect, retry);
    retry = Math.min(retry * 2, 15000);
  };
}

$("theme").onclick = () => {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  localStorage.setItem("theme", next);
  chart.draw();
};
$("search").oninput = renderList;
segmented("filters", state.filter, (v) => { state.filter = v; renderList(); });
segmented("ranges", state.range, (v) => { state.range = v; loadChart(true); });
segmented("kinds", state.kind, (v) => { state.kind = v; renderChart(); });
segmented(document.querySelector(".side"), state.side, (v) => { state.side = v; ticketChanged(); });
segmented("types", state.type, (v) => {
  state.type = v;
  const q = state.quotes.get(state.symbol);
  if (v === "LIMIT" && !$("limit").value && q) $("limit").value = q.price.toFixed(2);
  ticketChanged();
});

// --- accounts -------------------------------------------------------------
document.body.addEventListener("click", (e) => {
  const button = e.target.closest("[data-show]");
  if (!button) return;
  const input = $(button.dataset.show), show = input.type === "password";
  input.type = show ? "text" : "password";
  button.textContent = show ? "Hide" : "Show";
});

let joining = false;
function showAuth(join, message = "") {
  joining = join;
  document.body.dataset.view = "auth";
  $("a-h").textContent = join ? "Create your account" : "Log in";
  $("a-text").textContent = message || (join ? "Practise trading with virtual money. It's free, and no real money is involved." : "Welcome back.");
  $("a-name-field").hidden = $("a-hint").hidden = !join;
  $("a-password").autocomplete = join ? "new-password" : "current-password";
  $("a-submit").textContent = join ? "Create account" : "Log in";
  $("a-switch-text").textContent = join ? "Already have an account?" : "New here?";
  $("a-switch").textContent = join ? "Log in" : "Create an account";
  $("a-error").textContent = "";
}
$("a-switch").onclick = () => { showAuth(!joining); $(joining ? "a-name" : "a-email").focus(); };
$("auth").addEventListener("submit", async (e) => {
  e.preventDefault();
  const body = { email: $("a-email").value, password: $("a-password").value };
  if (joining) body.name = $("a-name").value;
  const missing = joining && !body.name.trim() ? "a-name" : !body.email.trim() ? "a-email" : !body.password ? "a-password" : null;
  if (missing) {
    $("a-error").textContent = { "a-name": "Enter your name.", "a-email": "Enter your email.", "a-password": "Enter your password." }[missing];
    return $(missing).focus();
  }
  $("a-submit").disabled = true;
  $("a-error").textContent = "";
  try {
    await api(joining ? "/auth/register" : "/auth/login", { method: "POST", body });
    location.reload(); // start clean as this user
  } catch (err) { $("a-error").textContent = err.message; $("a-submit").disabled = false; }
});

async function logout(everywhere) {
  try { await api("/auth/logout", { method: "POST", body: { everywhere } }); }
  catch (err) { return toast(err.message); }
  location.replace("/"); // drops this user's data from the page
}
$("logout").onclick = () => logout(false);
$("logout-all").onclick = () => logout(true);
$("password-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const current = $("p-current").value, next = $("p-new").value;
  $("p-error").textContent = !current ? "Enter your current password." : !next ? "Enter a new password." : "";
  if (!current || !next) return $(current ? "p-new" : "p-current").focus();
  $("p-submit").disabled = true;
  try {
    await api("/auth/password", { method: "POST", body: { current, new: next } });
    e.target.reset();
    toast("Password changed");
  } catch (err) { $("p-error").textContent = err.message; }
  finally { $("p-submit").disabled = false; }
});

async function boot() {
  let user;
  try { user = await api("/auth/me"); }
  catch (e) {
    if (e.status !== 401) return ($("boot").textContent = e.message);
    const ended = sessionStorage.getItem("ended");
    sessionStorage.removeItem("ended");
    return showAuth(false, ended ? "You've been logged out. Log in to carry on." : "");
  }
  store.prefix = `u${user.id}:`; // people sharing a browser keep separate watchlists
  state.stars = new Set(store.get("stars", []));
  document.body.dataset.user = user.id;
  $("ac-name").textContent = user.name;
  $("ac-email").textContent = $("ac-user").value = user.email;
  addEventListener("hashchange", route);
  route(true);
  if (document.body.dataset.view !== "learn") loadProgress();
  connect();
  await loadAccount();
  if (!store.get("welcomed", false) && state.orders && !state.orders.length) openStart(true);
}
boot();
