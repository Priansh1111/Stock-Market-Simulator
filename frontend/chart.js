// Canvas price chart: candles or a line, volume underneath, and a crosshair.
const IST = 19800;
export const dayOf = (ts) => Math.floor((ts + IST) / 86400);
const SESSION_BARS = 188; // 9:15 to 15:30 in two-minute candles
// Views of a market that never closes, with a time label every so many seconds.
const LIVE = { "1H": 600, "24H": 3600 };
const price = (n) => n.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const compact = new Intl.NumberFormat("en-IN", { notation: "compact", maximumFractionDigits: 1 });
const format = (options) => {
  const f = new Intl.DateTimeFormat("en-IN", { timeZone: "Asia/Kolkata", ...options });
  return (ts) => f.format(ts * 1000);
};
const asTime = format({ hour: "numeric", minute: "2-digit" });
const asHour = format({ hour: "numeric" });
const asDay = format({ day: "numeric", month: "short" });
const monthName = format({ month: "short" }), yearName = format({ year: "2-digit" });
const asMonth = (ts) => `${monthName(ts)} ’${yearName(ts)}`;
const asDate = format({ day: "numeric", month: "short", year: "numeric" });

/** Merge every k candles; intraday candles never merge across days. */
export function group(bars, k, intraday) {
  if (k <= 1) return bars;
  const out = [];
  let n = 0;
  for (const b of bars) {
    const last = out.at(-1);
    if (last && n < k && (!intraday || dayOf(last.time) === dayOf(b.time))) {
      last.high = Math.max(last.high, b.high);
      last.low = Math.min(last.low, b.low);
      last.close = b.close;
      last.volume += b.volume;
      n++;
    } else {
      out.push({ ...b });
      n = 1;
    }
  }
  return out;
}

export function describe(b, range) {
  const when = range === "1D" || LIVE[range] ? asTime(b.time)
    : range === "1W" ? `${asDay(b.time)}, ${asTime(b.time)}` : asDate(b.time);
  return { when, open: price(b.open), high: price(b.high), low: price(b.low),
    close: price(b.close), volume: compact.format(b.volume) };
}

function niceTicks(lo, hi, count) {
  const raw = (hi - lo) / count, mag = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw);
  const out = [];
  for (let v = Math.ceil(lo / step) * step; v <= hi; v += step) out.push(v);
  return out;
}

export class PriceChart {
  constructor(canvas, onHover) {
    this.canvas = canvas;
    this.onHover = onHover;
    this.bars = [];
    this.shown = [];
    this.hover = null;
    new ResizeObserver(() => this.draw()).observe(canvas);
    const point = (e) => {
      if (!this.shown.length) return;
      const x = e.clientX - canvas.getBoundingClientRect().left;
      this.setHover(Math.floor(x / this.slot));
    };
    canvas.addEventListener("pointermove", point);
    canvas.addEventListener("pointerdown", point);
    canvas.addEventListener("pointerleave", () => this.setHover(null));
    canvas.addEventListener("blur", () => this.setHover(null));
    canvas.addEventListener("keydown", (e) => {
      const step = { ArrowLeft: -1, ArrowRight: 1 }[e.key];
      if (!step || !this.shown.length) return;
      e.preventDefault();
      this.setHover((this.hover ?? this.shown.length) + (this.hover === null && step > 0 ? -1 : step));
    });
  }

  set(bars, range, kind) {
    if (range !== this.range) this.hover = null;
    Object.assign(this, { bars, range, kind });
    this.draw();
  }

  setHover(i) {
    this.hover = i === null ? null : Math.max(0, Math.min(this.shown.length - 1, i));
    this.draw();
  }

  draw() {
    const { canvas, bars, range, kind } = this;
    const w = canvas.clientWidth, h = canvas.clientHeight;
    if (!w || !h) return;
    const dpr = devicePixelRatio || 1;
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
    const c = canvas.getContext("2d");
    c.scale(dpr, dpr);
    if (!bars.length) { this.shown = []; this.onHover(null); return; }

    const css = getComputedStyle(document.documentElement);
    const color = (name) => css.getPropertyValue(name).trim();
    const ink = color("--ink"), muted = color("--muted"), grid = color("--line");
    const up = color("--up"), down = color("--down"), accent = color("--accent"), surface = color("--surface");
    c.font = '12px "Segoe UI", system-ui, sans-serif';

    const live = LIVE[range];
    const intraday = range === "1D" || range === "1W";
    let hi = Math.max(...bars.map((b) => b.high)), lo = Math.min(...bars.map((b) => b.low));
    const right = Math.ceil(c.measureText(price(hi)).width) + 16;
    const plotW = w - right, slots = range === "1D" ? Math.max(SESSION_BARS, bars.length) : bars.length;
    const k = Math.max(1, Math.ceil(slots * 5 / plotW));
    const shown = this.shown = group(bars, k, intraday);
    const slot = this.slot = plotW / (range === "1D" ? Math.ceil(slots / k) : shown.length);
    if (this.hover !== null) this.hover = Math.min(this.hover, shown.length - 1);

    const pad = (hi - lo) * 0.06 || hi * 0.01;
    hi += pad; lo -= pad;
    const top = 8, bottom = h - 24, volH = (bottom - top) * 0.18, priceBottom = bottom - volH - 12;
    const y = (v) => top + (hi - v) / (hi - lo) * (priceBottom - top);
    const x = (i) => (i + 0.5) * slot;

    c.textBaseline = "middle";
    c.lineWidth = 1;
    for (const v of niceTicks(lo, hi, 5)) {
      const py = Math.round(y(v)) + 0.5;
      c.strokeStyle = grid;
      c.beginPath(); c.moveTo(0, py); c.lineTo(plotW, py); c.stroke();
      if (Math.abs(py - y(shown.at(-1).close)) < 18) continue; // the last-price tag sits here
      c.fillStyle = muted;
      c.fillText(price(v), plotW + 8, py);
    }

    // Time labels: where the label text changes, as long as there is room.
    const label = range === "1D" || live ? asTime : range === "1W" || range === "1M" ? asDay : asMonth;
    const bucket = range === "1D" || live ? (b) => Math.floor((b.time + IST) / (live || 3600)) : (b) => label(b.time);
    let edge = -Infinity;
    c.fillStyle = muted;
    shown.forEach((b, i) => {
      if (i && bucket(b) === bucket(shown[i - 1])) return;
      if (!i && !live && range !== "1D" && range !== "1W" && range !== "1M") return;
      const text = i && range === "1D" ? asHour(b.time) : label(b.time), tw = c.measureText(text).width;
      const tx = Math.max(0, x(i) - tw / 2);
      if (tx < edge + 20 || tx + tw > plotW) return;
      c.fillText(text, tx, h - 10);
      edge = tx + tw;
    });

    const maxVol = Math.max(...shown.map((b) => b.volume));
    const body = Math.max(1, Math.min(14, Math.floor(slot - 2)));
    shown.forEach((b, i) => {
      const rising = b.close >= b.open, left = Math.round(x(i) - body / 2);
      if (maxVol) {
        c.globalAlpha = 0.45;
        c.fillStyle = kind === "line" ? muted : rising ? up : down;
        const vh = b.volume / maxVol * volH;
        c.fillRect(left, bottom - vh, body, vh);
        c.globalAlpha = 1;
      }
      if (kind === "line") return;
      c.strokeStyle = c.fillStyle = rising ? up : down;
      const mid = left + body / 2, a = y(Math.max(b.open, b.close)), z = y(Math.min(b.open, b.close));
      c.beginPath(); c.moveTo(mid, y(b.high)); c.lineTo(mid, y(b.low)); c.stroke();
      const height = Math.max(1, z - a);
      c.fillRect(left, a, body, height);
      if (rising && body >= 3 && height > 2) {
        c.fillStyle = surface;
        c.fillRect(left + 1, a + 1, body - 2, height - 2);
      }
    });
    if (kind === "line") {
      c.strokeStyle = accent; c.lineWidth = 2; c.lineJoin = "round";
      c.beginPath();
      shown.forEach((b, i) => c.lineTo(x(i), y(b.close)));
      c.stroke();
    }

    const last = shown.at(-1);
    const tag = (v, bg, fg) => {
      const py = y(v);
      c.fillStyle = bg; c.fillRect(plotW + 2, py - 10, right - 2, 20);
      c.fillStyle = fg; c.fillText(price(v), plotW + 8, py);
    };
    tag(last.close, accent, color("--on-accent"));
    if (this.hover !== null) {
      const b = shown[this.hover], px = Math.round(x(this.hover)) + 0.5;
      c.strokeStyle = muted; c.lineWidth = 1; c.setLineDash([4, 4]);
      c.beginPath(); c.moveTo(px, top); c.lineTo(px, bottom);
      c.moveTo(0, y(b.close)); c.lineTo(plotW, y(b.close)); c.stroke();
      c.setLineDash([]);
      tag(b.close, ink, surface);
    }
    this.onHover(shown[this.hover ?? shown.length - 1]);
  }
}
