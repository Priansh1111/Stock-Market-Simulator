// The League screen: this season's leaderboard, and past ones.
import { $, api, arrow, day, esc, inr, num, setHTML, timeLeft, toast, tone } from "./ui.js";

const state = { active: false, season: null, data: null, editing: false }; // season: null means the current one

const percent = (n) => `<span class="${tone(n)}">${arrow(n)}${num(Math.abs(n))}%</span>`;

function render() {
  const { season: s, current, players, board, me } = state.data;
  $("lg-h").textContent = `League: Season ${s.number}`;
  $("lg-when").textContent = s.over ? `Ended on ${day(s.ends_at - 1)}. These are the final standings.`
    : `Ends at midnight on ${day(s.ends_at - 1)}, in ${timeLeft(s.ends_at)}.`
      + (s.ends_at * 1000 - Date.now() < 864e5 ? " Final standings use the average price of the last 5 minutes, so they can differ a little from these." : "");
  $("lg-season-field").hidden = current < 2;
  setHTML($("lg-season"), Array.from({ length: current }, (_, i) => current - i)
    .map((n) => `<option value="${n}">Season ${n}${n === current ? " (now)" : ""}</option>`).join(""));
  $("lg-season").value = s.number;

  const result = me.total === null ? "" : `<p><b class="big">${inr(me.total)}</b> ${percent(me.pct)}</p>`;
  const place = me.rank ? `You're number ${num(me.rank, 0)} of ${num(players, 0)}.`
    : me.total === null ? (s.over ? "You didn't trade in this season." : "Make your first trade on the Exchange to get a place.")
    : "Choose a league name to get a place on the leaderboard.";
  setHTML($("lg-me"), `${result}<p>${place}</p>${me.name ? `<p class="muted">You appear as <b>${esc(me.name)}</b>.</p>` : ""}`);
  $("lg-named").hidden = !me.name || state.editing;
  $("lg-form").hidden = Boolean(me.name) && !state.editing;
  $("lg-submit").textContent = me.name ? "Save name" : "Join the league";
  $("lg-cancel").hidden = !me.name;

  const row = (r) => `<tr${r.me ? ' class="me"' : ""}><td>${num(r.rank, 0)}</td><td>${esc(r.name)}${r.me ? " <b>(you)</b>" : ""}</td><td>${inr(r.total)}</td><td>${percent(r.pct)}</td></tr>`;
  const mine = me.rank && !board.some((r) => r.me) ? row({ ...me, me: true }) : "";
  setHTML($("lg-board"), board.length ? `<table><thead><tr><th>Place</th><th>Name</th><th>Total</th><th>Gain or loss</th></tr></thead><tbody>${board.map(row).join("")}${mine}</tbody></table>`
    : `<p class="empty">${s.over ? "Nobody who is in the league now traded in this season." : "Nobody has a place yet. Join the league and make a trade to be the first."}</p>`);
}

let request = 0, timer;
async function load() {
  clearTimeout(timer);
  const id = ++request;
  try {
    const data = await api("/league" + (state.season ? `?season=${state.season}` : ""));
    if (id !== request || !state.active) return;
    state.data = data;
    $("lg-error").textContent = "";
    render();
  } catch (e) {
    if (id !== request || !state.active) return;
    $("lg-error").textContent = e.message;
  }
  if (!state.season) timer = setTimeout(load, 5000); // past seasons don't change
}

async function save(method, body, done) {
  const buttons = [$("lg-submit"), $("lg-leave")];
  buttons.forEach((b) => { b.disabled = true; });
  $("lg-name-error").textContent = "";
  $("lg-name").removeAttribute("aria-invalid");
  try {
    await api("/league/name", { method, body });
    state.editing = false;
    toast(done);
    await load();
    return true;
  } catch (e) {
    if (method === "DELETE") return toast(e.message);
    $("lg-name-error").textContent = e.message;
    $("lg-name").setAttribute("aria-invalid", "true");
    $("lg-name").focus();
  } finally { buttons.forEach((b) => { b.disabled = false; }); }
}
$("lg-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const joining = !state.data?.me.name, name = $("lg-name").value;
  if (await save("PUT", { name }, joining ? "You're in the league" : "Name changed")) $("lg-change").focus();
});
$("lg-change").onclick = () => {
  state.editing = true;
  $("lg-name").value = state.data.me.name;
  render();
  $("lg-name").focus();
};
$("lg-cancel").onclick = () => {
  state.editing = false;
  $("lg-name-error").textContent = "";
  $("lg-name").removeAttribute("aria-invalid");
  render();
  $("lg-change").focus();
};
$("lg-leave").onclick = async () => {
  $("lg-name").value = "";
  if (await save("DELETE", undefined, "You've left the league. Your trades and money are unchanged.")) $("lg-name").focus();
};
$("lg-season").onchange = () => {
  const picked = Number($("lg-season").value);
  state.season = picked === state.data.current ? null : picked;
  load();
};

export function openLeague() {
  if (state.active) return;
  Object.assign(state, { active: true, season: null, editing: false });
  load();
}
export function closeLeague() {
  state.active = false;
  clearTimeout(timer);
}
