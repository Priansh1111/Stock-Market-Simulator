// Helpers shared by every screen.
export const $ = (id) => document.getElementById(id);
export const esc = (s) => String(s).replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
export const num = (n, d = 2) => n.toLocaleString("en-IN", { minimumFractionDigits: d, maximumFractionDigits: d });
export const inr = (n) => (n < 0 ? "−₹" : "₹") + num(Math.abs(n));
export const when = (ts) => new Intl.DateTimeFormat("en-IN", { timeZone: "Asia/Kolkata", day: "numeric",
  month: "short", hour: "numeric", minute: "2-digit" }).format(ts * 1000);
export const day = (ts) => new Intl.DateTimeFormat("en-IN", { timeZone: "Asia/Kolkata", day: "numeric",
  month: "long", year: "numeric" }).format(ts * 1000);
/** How long until then, in the largest unit that fits. */
export function timeLeft(ts) {
  const minutes = Math.max(1, Math.round((ts * 1000 - Date.now()) / 60000));
  const [n, unit] = minutes >= 2880 ? [Math.floor(minutes / 1440), "day"] : minutes >= 120 ? [Math.floor(minutes / 60), "hour"] : [minutes, "minute"];
  return `${n} ${unit}${n === 1 ? "" : "s"}`;
}
export const tone = (n) => (n > 0 ? "up" : n < 0 ? "down" : "");
export const arrow = (n) => (n > 0 ? "▲ " : n < 0 ? "▼ " : "");
export const signed = (n) => (n > 0 ? "+" : "") + inr(n);
export const pct = (n) => `${arrow(n)}${num(Math.abs(n))}%`;

export async function api(path, options = {}) {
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

export function toast(text) {
  const el = document.createElement("div");
  el.className = "toast";
  el.textContent = text;
  $("toasts").append(el);
  setTimeout(() => el.remove(), 5000);
}

/** Replace markup only when it changed, keeping keyboard focus on the same control. */
export function setHTML(el, html) {
  if (el._html === html) return;
  const key = el.contains(document.activeElement) ? document.activeElement.dataset.key : null;
  el.innerHTML = el._html = html;
  if (key) el.querySelector(`[data-key="${CSS.escape(key)}"]`)?.focus();
}

export function segmented(id, value, onPick) {
  const root = typeof id === "string" ? $(id) : id;
  const paint = (v) => root.querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", b.dataset.v === v));
  root.addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (b) { paint(b.dataset.v); onPick(b.dataset.v); }
  });
  paint(value);
  return paint;
}
