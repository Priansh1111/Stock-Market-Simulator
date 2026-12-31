// The Exchange screen: a made-up stock that users and a bot trade with each other.
import { PriceChart, describe } from "./chart.js";
import { $, api, arrow, esc, inr, num, segmented, setHTML, signed, timeLeft, toast, tone, when } from "./ui.js";

const state = { active: false, market: null, account: null, side: "BUY", type: "MARKET", bars: [], range: "1H" };
const clock = (ts) => new Intl.DateTimeFormat("en-IN", { timeZone: "Asia/Kolkata", hour: "numeric", minute: "2-digit",
  second: "2-digit" }).format(ts * 1000);
const shares = (n) => `${num(n, 0)} ${n === 1 ? "share" : "shares"}`;

const chart = new PriceChart($("x-chart"), (b) => {
  if (!b) return ($("x-readout").textContent = "");
  const d = describe(b, state.range);
  $("x-readout").textContent = `${d.when}  ·  Open ${d.open}  ·  High ${d.high}  ·  Low ${d.low}  ·  Close ${d.close}  ·  Volume ${d.volume}`;
});
export const redrawExchange = () => chart.draw();

// --- what everyone sees ---------------------------------------------------
function renderMarket() {
  const m = state.market;
  $("x-name").textContent = m.name;
  $("x-meta").textContent = m.open ? `${m.symbol} · Always open` : `${m.symbol} · Trading is paused`;
  $("x-season").textContent = `Season ${m.season.number} ends in ${timeLeft(m.season.ends_at)}.`;
  $("x-price").textContent = num(m.price);
  $("x-change").textContent = `${arrow(m.change)}${num(Math.abs(m.change))} (${num(Math.abs(m.change_pct))}%) in 24 hours`;
  $("x-change").className = tone(m.change);
  const spread = m.buyers.length && m.sellers.length ? inr(m.sellers[0].price - m.buyers[0].price) : "–";
  setHTML($("x-stats"), [["24h high", m.high ? num(m.high) : "–"], ["24h low", m.low ? num(m.low) : "–"], ["24h volume", num(m.volume, 0)],
    ["Spread", spread]].map(([k, v]) => `<div><dt>${k}</dt><dd>${v}</dd></div>`).join(""));

  const most = Math.max(...[...m.buyers, ...m.sellers].map((l) => l.quantity));
  const level = (l, css) => `<tr class="${css}"><td>${num(l.price)}</td><td><i data-part="${l.quantity / most}"></i><span>${num(l.quantity, 0)}</span></td></tr>`;
  const none = (who) => `<tr><td colspan="2" class="muted">No ${who} right now</td></tr>`;
  setHTML($("x-book"), `<table class="levels"><thead><tr><th>Sellers ask</th><th>Shares</th></tr></thead>
    <tbody>${m.sellers.toReversed().map((l) => level(l, "down")).join("") || none("sellers")}
    <tr class="last"><td colspan="2">Last trade ${m.trades.length ? num(m.price) : "–"}</td></tr></tbody>
    <thead><tr><th>Buyers bid</th><th>Shares</th></tr></thead>
    <tbody>${m.buyers.map((l) => level(l, "up")).join("") || none("buyers")}</tbody></table>`);
  $("x-book").querySelectorAll("i").forEach((bar) => { bar.style.transform = `scaleX(${bar.dataset.part})`; });

  setHTML($("x-trades"), m.trades.length ? `<table><thead><tr><th>Time</th><th>Price</th><th>Shares</th><th>Started by a</th></tr></thead><tbody>${
    m.trades.map((t) => `<tr><td>${clock(t.time)}</td><td>${num(t.price)}</td><td>${num(t.quantity, 0)}</td>
      <td class="${t.side === "BUY" ? "up" : "down"}">${t.side === "BUY" ? "Buyer" : "Seller"}</td></tr>`).join("")}</tbody></table>`
    : '<p class="empty">No trades yet. Place an order to make the first one.</p>');
}

/** Trades can arrive every second, so the chart follows them at a slower pace. */
let chartTimer = null;
function chartSoon() {
  chartTimer ??= setTimeout(loadChart, state.range === "1H" ? 3000 : 15000);
}

let chartRequest = 0;
async function loadChart() {
  clearTimeout(chartTimer);
  chartTimer = null;
  const id = ++chartRequest, hour = state.range === "1H";
  let empty = `No trades in the past ${hour ? "hour" : "24 hours"}.`;
  try {
    const bars = await api(`/exchange/candles?minutes=${hour ? 60 : 1440}`);
    if (id !== chartRequest) return;
    state.bars = bars;
  } catch (e) { if (id !== chartRequest) return; empty = e.message; }
  $("x-chart-empty").textContent = empty;
  $("x-chart-empty").hidden = state.bars.length > 0;
  chart.set(state.bars, state.range, "candles");
  if (state.bars.length) $("x-chart").setAttribute("aria-label", `Price chart for the past ${hour ? "hour" : "24 hours"}. From ${num(state.bars[0].open)} to `
    + `${num(state.bars.at(-1).close)}. Use the left and right arrow keys to read candles.`);
}

// --- your side ------------------------------------------------------------
const STATUS = { OPEN: "Waiting", FILLED: "Filled", CANCELLED: "Cancelled" };
function renderAccount() {
  const a = state.account;
  const pnl = (n) => `<span class="${tone(n)}">${arrow(n)}${signed(n)}</span>`;
  setHTML($("x-account"), `<div><dt>Your exchange total</dt><dd class="big">${inr(a.total_value)}</dd>${pnl(a.total_pnl)} <small>since you started the season with ${inr(a.starting_cash)}</small></div>`
    + [["Available cash", inr(a.available_cash)], ["Shares you own", num(a.shares, 0)], ["Average cost", a.avg_cost === null ? "–" : inr(a.avg_cost)], ["Unrealised profit/loss", pnl(a.unrealized_pnl)]]
      .map(([k, v]) => `<div><dt>${k}</dt><dd>${v}</dd></div>`).join(""));
  setHTML($("x-orders"), a.orders.length ? `<table class="stack"><thead><tr><th>Order</th><th>Filled</th><th>Type</th><th>Average price</th><th>Charges</th><th>Status</th><th><span class="sr">Action</span></th></tr></thead><tbody>${
    a.orders.map((o) => `<tr><td><b class="${o.side === "BUY" ? "up" : "down"}">${o.side === "BUY" ? "Buy" : "Sell"}</b> ${shares(o.quantity)}<small>${when(o.created_at)}</small></td>
      <td data-l="Filled">${num(o.filled, 0)} of ${num(o.quantity, 0)}</td><td data-l="Type">${o.type === "LIMIT" ? `Limit ${num(o.limit_price)}` : "Market"}</td>
      <td data-l="Average price">${o.avg_price === null ? "–" : num(o.avg_price)}</td><td data-l="Charges">${o.filled ? inr(o.charges) : "–"}</td>
      <td data-l="Status">${o.status === "OPEN" && o.filled ? "Partly filled" : STATUS[o.status]}${o.reason ? `<small>${esc(o.reason)}</small>` : ""}</td>
      <td><div class="acts">${o.status === "OPEN" ? `<button class="outline" data-cancel="${o.id}" data-key="x${o.id}" aria-label="Cancel order to ${o.side === "BUY" ? "buy" : "sell"} ${shares(o.quantity)}">Cancel</button>` : ""}
        <button class="outline" data-explain="exchange_order" data-id="${o.id}" data-key="xe${o.id}" aria-label="Explain order to ${o.side === "BUY" ? "buy" : "sell"} ${shares(o.quantity)}">Explain</button></div></td></tr>`).join("")
  }</tbody></table>` : '<p class="empty">No orders yet. Orders you place on the exchange will show up here.</p>');
}

const HINTS = {
  MARKET: { BUY: "Buys now from the cheapest sellers.", SELL: "Sells now to the highest bidders." },
  LIMIT: { BUY: "Buys at your price or less. Waits in the book if nobody agrees yet.", SELL: "Sells at your price or more. Waits in the book if nobody agrees yet." },
};
function renderTicket() {
  const { market: m, account: a, side, type } = state;
  if (!m) return;
  $("x-t-title").textContent = `Trade ${m.symbol}`;
  $("x-held").textContent = side === "BUY" ? `You have ${inr(a.available_cash)} available.`
    : !a.shares ? "You don't own any shares yet." : `You own ${num(a.shares, 0)}, ${num(a.free_shares, 0)} free to sell.`;
  $("x-hint").textContent = HINTS[type][side];
  $("x-limit-field").hidden = type === "MARKET";
  $("x-submit").textContent = `${side === "BUY" ? "Buy" : "Sell"} ${m.symbol}`;
  $("x-submit").dataset.side = side;
}

function show(data) {
  const before = new Map((state.account?.orders ?? []).map((o) => [o.id, o]));
  const newSeason = state.market && data.market.season.number !== state.market.season.number;
  const newTrade = data.market.trades[0]?.id !== state.market?.trades[0]?.id;
  for (const o of data.account.orders) {
    const old = before.get(o.id);
    if (old?.status === "OPEN" && o.filled > old.filled) toast(`Your waiting order ${o.side === "BUY" ? "bought" : "sold"} ${shares(o.filled - old.filled)}`);
  }
  Object.assign(state, data);
  renderMarket(); renderAccount(); renderTicket();
  if (newSeason) {
    toast(`Season ${data.market.season.number} has started. Everyone begins again with ${inr(data.account.starting_cash)}.`);
    loadChart();
  } else if (newTrade) state.bars.length ? chartSoon() : loadChart();
  ticketChanged(false);
}

function readTicket() {
  const quantity = $("x-qty").valueAsNumber, limit = $("x-limit").valueAsNumber, steps = limit / 0.05;
  if (!Number.isInteger(quantity) || quantity < 1) return { error: "Enter a whole number of shares, 1 or more.", field: "x-qty" };
  if (state.type === "LIMIT" && !(limit > 0)) return { error: "Enter the limit price you want.", field: "x-limit" };
  if (state.type === "LIMIT" && Math.abs(steps - Math.round(steps)) > 1e-6) return { error: "Prices move in steps of ₹0.05.", field: "x-limit" };
  const body = { side: state.side, quantity };
  if (state.type === "LIMIT") body.limit_price = limit.toFixed(2);
  return { body };
}

let previewRequest = 0, previewTimer;
async function preview() {
  const id = ++previewRequest, { body } = readTicket();
  if (!body) return setHTML($("x-sum"), "");
  try {
    const p = await api("/exchange/preview?" + new URLSearchParams(body));
    if (id !== previewRequest) return;
    const short = { CASH: `Your cash covers ${shares(p.quantity)}. The rest would be cancelled.`,
      EMPTY: `Only ${shares(p.quantity)} ${p.quantity === 1 ? "is" : "are"} on offer right now. The rest would be cancelled.` }[p.short];
    setHTML($("x-sum"), (p.quantity ? [[state.type === "MARKET" ? "Average price (estimate)" : "Limit price", inr(p.avg_price)], ["Value", inr(p.value)],
      ["Taxes and charges", inr(p.charges)], [state.side === "BUY" ? "You pay" : "You get", inr(p.total)]] : [])
      .map(([k, v]) => `<div><dt>${k}</dt><dd>${v}</dd></div>`).join("")
      + (short ? `<small>${short}</small>` : ""));
  } catch { if (id === previewRequest) setHTML($("x-sum"), ""); }
}
function ticketChanged(edited = true) {
  if (edited) showError("");
  renderTicket();
  clearTimeout(previewTimer);
  previewTimer = setTimeout(preview, 150);
}
function showError(text, field) {
  $("x-error").textContent = text;
  for (const f of ["x-qty", "x-limit"]) $(f).removeAttribute("aria-invalid");
  if (field) { $(field).setAttribute("aria-invalid", "true"); $(field).focus(); }
}

function announce(o) {
  const did = `${o.side === "BUY" ? "Bought" : "Sold"} ${shares(o.filled)} at ${inr(o.avg_price ?? 0)}`;
  if (o.status === "FILLED") return toast(did);
  if (o.status === "CANCELLED") return toast(`${o.filled ? `${did}. ` : ""}${o.reason}, so ${shares(o.quantity - o.filled)} ${o.quantity - o.filled === 1 ? "was" : "were"} cancelled.`);
  toast(o.filled ? `${did}. The other ${num(o.quantity - o.filled, 0)} are waiting.` : "Order placed. It's waiting in the book.");
}

// If the reply gets lost, pressing the button again repeats this key, so the order can't be placed twice.
let unsure = null;
$("x-order").addEventListener("submit", async (e) => {
  e.preventDefault();
  const { body, error, field } = readTicket();
  if (error) return showError(error, field);
  showError("");
  const same = JSON.stringify(body);
  if (unsure?.same !== same) unsure = { same, key: `${Date.now()}-${Math.random().toString(36).slice(2)}` };
  $("x-submit").disabled = true;
  try {
    const o = await api("/exchange/orders", { method: "POST", body: { ...body, client_key: unsure.key } });
    unsure = null;
    announce(o);
    await refresh();
  } catch (err) {
    if (err.status && err.status < 500) unsure = null;
    showError(err.message);
  } finally { $("x-submit").disabled = false; }
});
$("x-max").onclick = () => {
  const { account: a, market: m, side, type } = state;
  if (!a) return;
  // The next best price for a market order; 0.13% leaves room for charges.
  const price = type === "LIMIT" && $("x-limit").valueAsNumber > 0 ? $("x-limit").valueAsNumber : (m.sellers.at(-1)?.price ?? m.price);
  const max = side === "SELL" ? a.free_shares : Math.floor(a.available_cash / (price * 1.0013));
  if (max < 1) return showError(side === "SELL" ? "You have no shares free to sell." : "You don't have enough cash for one share.");
  $("x-qty").value = max;
  ticketChanged();
};
$("x-qty").oninput = $("x-limit").oninput = () => ticketChanged();
segmented("x-ranges", state.range, (v) => { state.range = v; loadChart(); });
segmented("x-side", state.side, (v) => { state.side = v; ticketChanged(); });
segmented("x-types", state.type, (v) => {
  state.type = v;
  if (v === "LIMIT" && !$("x-limit").value && state.market) $("x-limit").value = state.market.price.toFixed(2);
  ticketChanged();
});
$("x-orders").addEventListener("click", async (e) => {
  const button = e.target.closest("[data-cancel]");
  if (!button) return;
  button.disabled = true;
  try { await api(`/exchange/orders/${button.dataset.cancel}`, { method: "DELETE" }); toast("Order cancelled"); }
  catch (err) { toast(err.message); button.disabled = false; }
  refresh();
});

// --- live updates ---------------------------------------------------------
async function refresh() {
  try { show(await api("/exchange")); } catch { /* the live feed says when the connection is down */ }
}

let socket = null, retry = 1000, retryTimer;
function connect() {
  const ws = socket = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/exchange`);
  ws.onmessage = (e) => { if (ws === socket) { retry = 1000; show(JSON.parse(e.data)); } };
  ws.onclose = (e) => {
    if (ws !== socket) return; // we left this screen
    if (e.code === 4401) return refresh(); // that request finds out we are logged out
    $("x-meta").textContent = "Connection lost. Reconnecting…";
    retryTimer = setTimeout(connect, retry);
    retry = Math.min(retry * 2, 15000);
  };
}
export function openExchange() {
  if (state.active) return;
  state.active = true;
  loadChart();
  connect();
}
export function closeExchange() {
  state.active = false;
  clearTimeout(retryTimer);
  clearTimeout(chartTimer);
  chartTimer = null;
  const ws = socket;
  socket = null;
  ws?.close();
}
