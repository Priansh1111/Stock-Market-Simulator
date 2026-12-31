// The Strategy screen: write trading rules, try them on past prices, then let them trade.
import { $, api, arrow, esc, inr, num, setHTML, signed, toast, tone, when } from "./ui.js";

const state = { active: false, data: null };

const signal = (kind, a, b) => (b === undefined ? { when: kind, price: a } : { when: kind, percent: a, minutes: b });
const EXAMPLES = {
  dip: { buy: signal("FALLS", 1, 30), take_profit: 1, stop_loss: 2, sell: null, quantity: 100, most: 500, wait: 10 },
  trend: { buy: signal("RISES", 1, 15), take_profit: null, stop_loss: 1, sell: signal("FALLS", 0.5, 10), quantity: 100, most: 500, wait: 10 },
};
const LIMITS = { // field: [lowest, highest, whole numbers only, what to say]
  percent: [0.1, 50, false, "Enter a percentage from 0.1 to 50, with up to 2 decimals."],
  minutes: [1, 120, true, "Enter a whole number of minutes, from 1 to 120."],
  price: [0.01, 1e6, false, "Enter a price above ₹0, with up to 2 decimals."],
  shares: [1, 10000, true, "Enter a whole number of shares, from 1 to 10,000."],
  wait: [1, 1440, true, "Enter a whole number of minutes, from 1 to 1,440."],
};
const plural = (n, thing) => `${num(n, 0)} ${thing}${n === 1 ? "" : "s"}`;
const money = (n) => `<span class="${tone(n)}">${arrow(n)}${signed(n)}</span>`;
const percent = (n) => `${Number(n)}%`;

// --- the form -------------------------------------------------------------
function showSignal(side) {
  const moves = ["FALLS", "RISES"].includes($(`st-${side}-when`).value);
  $(`st-${side}-move`).hidden = !moves;
  $(`st-${side}-level`).hidden = moves;
}
function showChoices() {
  showSignal("buy");
  showSignal("sell");
  $("st-sell-fields").hidden = !$("st-sell-on").checked;
  $("st-profit").disabled = !$("st-profit-on").checked;
  $("st-loss").disabled = !$("st-loss-on").checked;
}
function fill(rules) {
  const put = (side, s) => {
    $(`st-${side}-when`).value = s.when;
    if (s.price != null) $(`st-${side}-price`).value = Number(s.price);
    if (s.percent != null) { $(`st-${side}-percent`).value = Number(s.percent); $(`st-${side}-minutes`).value = s.minutes; }
  };
  put("buy", rules.buy);
  if (rules.sell) put("sell", rules.sell);
  $("st-sell-on").checked = Boolean(rules.sell);
  $("st-profit-on").checked = rules.take_profit != null;
  $("st-loss-on").checked = rules.stop_loss != null;
  if (rules.take_profit != null) $("st-profit").value = Number(rules.take_profit);
  if (rules.stop_loss != null) $("st-loss").value = Number(rules.stop_loss);
  $("st-quantity").value = rules.quantity;
  $("st-most").value = rules.most;
  $("st-wait").value = rules.wait;
  showChoices();
}

class Problem extends Error {
  constructor(text, field) { super(text); this.field = field; }
}
function read(id, kind) {
  const n = $(id).valueAsNumber, [low, high, whole, text] = LIMITS[kind];
  if (!(n >= low && n <= high) || (whole ? !Number.isInteger(n) : Math.abs(n * 100 - Math.round(n * 100)) > 1e-6)) throw new Problem(text, id);
  return n;
}
function readSignal(side) {
  const kind = $(`st-${side}-when`).value;
  return ["FALLS", "RISES"].includes(kind) ? signal(kind, read(`st-${side}-percent`, "percent"), read(`st-${side}-minutes`, "minutes"))
    : signal(kind, read(`st-${side}-price`, "price"));
}
/** The rules in the form. Shows what is wrong and returns null if they aren't complete. */
function readRules() {
  showError("");
  try {
    const rules = {
      buy: readSignal("buy"),
      take_profit: $("st-profit-on").checked ? read("st-profit", "percent") : null,
      stop_loss: $("st-loss-on").checked ? read("st-loss", "percent") : null,
      sell: $("st-sell-on").checked ? readSignal("sell") : null,
      quantity: read("st-quantity", "shares"), most: read("st-most", "shares"), wait: read("st-wait", "wait"),
    };
    if (rules.take_profit === null && rules.stop_loss === null && !rules.sell) throw new Problem("Tick at least one reason to sell.", "st-profit-on");
    if (rules.most < rules.quantity) throw new Problem("This can't be less than the shares in each buy.", "st-most");
    return rules;
  } catch (e) {
    if (!(e instanceof Problem)) throw e;
    showError(e.message, e.field);
    return null;
  }
}
function showError(text, field) {
  $("st-form").querySelectorAll("[aria-invalid]").forEach((el) => el.removeAttribute("aria-invalid"));
  $("st-error").textContent = text;
  if (field) { $(field).setAttribute("aria-invalid", "true"); $(field).focus(); }
}

// --- what the rules say, in words -----------------------------------------
const WORDS = { FALLS: "falls", RISES: "rises", BELOW: "is below", ABOVE: "is above" };
const trigger = (s) => `the price ${WORDS[s.when]} ${s.price == null ? `${percent(s.percent)} in ${plural(s.minutes, "minute")}` : inr(Number(s.price))}`;
function inWords(r) {
  const exits = [r.take_profit != null && `they are up ${percent(r.take_profit)}`, r.stop_loss != null && `they are down ${percent(r.stop_loss)}`, r.sell && trigger(r.sell)].filter(Boolean);
  return `Buys ${plural(r.quantity, "share")} when ${trigger(r.buy)}, at most once ${r.wait === 1 ? "a minute" : `every ${plural(r.wait, "minute")}`}, and holds up to ${num(r.most, 0)}. `
    + `Sells them all when ${exits.join(", or when ")}.`;
}

function facts(r) {
  return `<dl class="stats st-stats">${[["Profit or loss", money(r.total)], ["Charges paid", inr(r.charges)], ["Buys and sells", `${num(r.buys, 0)} and ${num(r.sells, 0)}`],
    ["Shares still held", num(r.shares, 0)]].map(([k, v]) => `<div><dt>${k}</dt><dd>${v}</dd></div>`).join("")}</dl>`;
}
const table = (rows) => `<div class="st-orders" tabindex="0" role="region" aria-label="Orders"><table class="stack"><thead><tr><th>Order</th><th>Why</th><th>Price</th><th></th></tr></thead><tbody>${rows.join("")}</tbody></table></div>`;
const row = (side, quantity, time, why, price, last) => `<tr><td><b class="${side === "BUY" ? "up" : "down"}">${side === "BUY" ? "Buy" : "Sell"}</b> ${plural(quantity, "share")}<small>${when(time)}</small></td>
  <td data-l="Why">${esc(why)}</td><td data-l="Price">${price}</td><td>${last}</td></tr>`;

// --- the running strategy -------------------------------------------------
function render() {
  const d = state.data;
  $("st-state").textContent = d.running ? `Running since ${when(d.started_at)}` : "Not running";
  $("st-state").className = d.running ? "st-on" : "muted";
  setHTML($("st-doing"), d.running ? `<p>${esc(inWords(d.rules))}</p><h3>Right now</h3><ul>${d.doing.map((t) => `<li>${esc(t)}</li>`).join("")}</ul>`
    : `<p>${d.season_ended ? "Your strategy stopped when the season ended. Start it again to trade in this one."
      : d.rules ? "Your strategy is stopped. Any shares it bought are still in your exchange account."
      : "Set your rules below, test them, then start. It will trade with your own exchange account."}</p>`);
  setHTML($("st-result"), d.result ? `<h3>This season</h3>${facts(d.result)}` : "");
  setHTML($("st-orders"), d.orders.length ? table(d.orders.map((o) => row(o.side, o.filled || o.quantity, o.created_at, o.why,
    o.avg_price === null ? "–" : num(o.avg_price), o.filled === o.quantity ? "" : o.filled ? `<small>of ${num(o.quantity, 0)} wanted</small>` : "<small>Didn't trade</small>"))) : "");
  $("st-stop").hidden = !d.running;
  $("st-start").textContent = d.running ? "Switch to these rules" : "Start strategy";
}

let request = 0, timer;
async function load(first = false) {
  clearTimeout(timer);
  const id = ++request;
  try {
    const data = await api("/strategy");
    if (id !== request || !state.active) return;
    state.data = data;
    $("st-load-error").textContent = "";
    if (first) fill(data.rules ?? EXAMPLES.dip);
    render();
  } catch (e) {
    if (id !== request || !state.active) return;
    $("st-load-error").textContent = e.message;
  }
  timer = setTimeout(() => load(!state.data), 3000);
}

async function change(method, body, done) {
  const buttons = [$("st-start"), $("st-stop")];
  buttons.forEach((b) => { b.disabled = true; });
  try {
    const data = await api("/strategy", { method, body });
    ++request; // a reply that was already on its way is out of date now
    clearTimeout(timer);
    timer = setTimeout(load, 3000);
    state.data = data;
    render();
    toast(done);
    return true;
  } catch (e) { body ? showError(e.message) : toast(e.message); }
  finally { buttons.forEach((b) => { b.disabled = false; }); }
}
$("st-start").onclick = async () => {
  const rules = readRules();
  if (rules && await change("PUT", rules, state.data?.running ? "Now using your new rules" : "Your strategy is running")) $("st-now").scrollIntoView({ block: "nearest" });
};
$("st-stop").onclick = async () => { if (await change("DELETE", undefined, "Strategy stopped. Its shares are still yours.")) $("st-start").focus(); };

// --- trying it on past prices ---------------------------------------------
let trial = 0;
function clearTest() {
  trial++;
  $("st-test-card").hidden = true;
}
$("st-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const rules = readRules();
  if (!rules) return;
  const id = ++trial;
  $("st-test").disabled = true;
  try {
    const t = await api("/strategy/test", { method: "POST", body: rules });
    if (id !== trial) return;
    setHTML($("st-test-result"), `<p>${when(t.from)} to ${when(t.to)}, ${plural(t.minutes, "minute")} with trades. The price itself went from ${inr(t.first_price)} to ${inr(t.last_price)}, ${t.price_pct < 0 ? "down" : "up"} ${num(Math.abs(t.price_pct))}%.</p>
      ${facts(t.result)}
      ${t.orders.length ? table(t.orders.map((o) => row(o.side, o.quantity, o.time, o.why, num(o.price), o.profit === null ? "" : money(o.profit))))
        : '<p class="empty">These rules wouldn\'t have placed any orders. Try a smaller move or a longer time.</p>'}`);
    $("st-test-card").hidden = false;
    $("st-test-h").focus();
  } catch (err) { if (id === trial) showError(err.message); }
  finally { $("st-test").disabled = false; }
});

$("st-form").addEventListener("input", () => { showError(""); showChoices(); clearTest(); });
$("st-examples").addEventListener("click", (e) => {
  const example = EXAMPLES[e.target.closest("button")?.dataset.v];
  if (!example) return;
  showError("");
  fill(example);
  clearTest();
});

export function openStrategy() {
  if (state.active) return;
  state.active = true;
  load(!state.data);
}
export function closeStrategy() {
  state.active = false;
  clearTimeout(timer);
}
