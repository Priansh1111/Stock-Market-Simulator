// The Coach screen: ask about the notes, or have an order or a strategy explained.
import { $, api, esc, setHTML } from "./ui.js";

const state = { talk: [], about: null, title: "", busy: false };
const SUGGESTIONS = ["What is a limit order?", "Why did I lose money when the price didn't change?", "How much should a beginner risk?", "What does overfitting mean?"];

const paragraphs = (text) => text.split("\n").map((t) => `<p>${esc(t)}</p>`).join("");
const place = (link) => (link.startsWith("#/learn/") ? "Open this lesson" : "Open this page");

function source(s, open) {
  return `<details${open ? " open" : ""}><summary>${esc(s.title)}</summary>${paragraphs(s.text)}<p><a class="more" href="${esc(s.link)}">${place(s.link)}</a></p></details>`;
}

/** One question with its answer. Figures come from the app and appear first, so they help even if the AI is off. */
function render(turn) {
  const { question, title, facts, answer, error } = turn;
  const own = !question;
  setHTML(turn.el, `<h2 class="co-q">${esc(question ?? `Explain: ${title || "loading…"}`)}</h2>
    ${own && facts ? `<div class="co-facts"><h3>The figures, worked out by the app</h3><ul>${facts.map((f) => `<li>${esc(f)}</li>`).join("")}</ul></div>` : ""}
    ${answer ? `<div class="co-a">${paragraphs(answer.text)}</div>${answer.sources.length ? `<div class="co-from"><h3>${
      answer.kind === "answer" ? "Check it against the app's notes" : "These notes may help"}</h3>${
      answer.sources.map((s, i) => source(s, answer.kind === "answer" && !own && i === 0)).join("")}</div>` : ""}`
    : error ? `<p class="error">${esc(error)}</p><p><button class="outline" data-again>Try again</button></p>`
    : '<p class="muted">Thinking. This usually takes a few seconds…</p>'}`);
}

function renderForm() {
  $("co-send").disabled = state.busy;
  $("co-clear").hidden = !state.talk.length;
  setHTML($("co-about"), state.about && state.title ? `Asking about: <b>${esc(state.title)}</b> <button type="button" class="link" id="co-drop">Ask about something else</button>` : "");
  setHTML($("co-ideas"), state.talk.length ? "" : SUGGESTIONS.map((s) => `<button type="button">${esc(s)}</button>`).join(""));
}

async function run(turn) {
  const { talk } = state;
  const at = talk.indexOf(turn);
  const last = talk.slice(0, at).findLast((t) => t.answer?.kind === "answer");
  // An explanation starts afresh. A question carries the exchange before it, so "why is that?" makes sense.
  const previous = turn.question && last && last === talk[at - 1]
    ? { question: (last.question ?? `Explain: ${last.title}`).slice(0, 500), answer: last.answer.text } : null;
  state.busy = true;
  turn.error = null;
  render(turn);
  renderForm();
  try {
    if (!turn.question && !turn.facts) {
      const { title, facts } = await api("/coach/facts", { method: "POST", body: turn.about });
      Object.assign(turn, { title, facts });
      if (state.about === turn.about) state.title = title;
      render(turn);
      renderForm();
    }
    const body = { ...(turn.question && { question: turn.question }), ...(turn.about && { about: turn.about }), ...(previous && { previous }) };
    turn.answer = await api("/coach", { method: "POST", body });
    // Its own figures, because prices may have moved since the first ones.
    if (!turn.question) turn.facts = turn.answer.facts;
  } catch (e) { turn.error = e.message; }
  render(turn);
  if (state.talk === talk) {
    state.busy = false;
    renderForm();
  }
}

function add(turn) {
  turn.el = document.createElement("article");
  turn.el.className = "co-turn";
  turn.el.addEventListener("click", (e) => { if (e.target.closest("[data-again]") && !state.busy) run(turn); });
  state.talk.push(turn);
  $("co-talk").append(turn.el);
  run(turn);
  turn.el.scrollIntoView({ block: "nearest" });
}

/** Open the Coach and explain an order, a strategy or a test. */
export function explain(about) {
  clear();
  Object.assign(state, { about, title: "" });
  location.hash = "#/coach";
  add({ about });
}

function clear() {
  // A new list, so that an answer still on its way can't change the new conversation.
  Object.assign(state, { talk: [], about: null, title: "", busy: false });
  $("co-talk").replaceChildren();
  $("co-error").textContent = "";
  renderForm();
}

function ask(question) {
  $("co-error").textContent = question.length < 2 ? "Type a question first." : "";
  if (question.length < 2 || state.busy) return;
  $("co-question").value = "";
  add({ question, about: state.about, title: state.title });
}

$("co-form").addEventListener("submit", (e) => { e.preventDefault(); ask($("co-question").value.trim()); });
$("co-ideas").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) ask(b.textContent); });
$("co-about").addEventListener("click", (e) => {
  if (!e.target.closest("#co-drop")) return;
  Object.assign(state, { about: null, title: "" });
  renderForm();
  $("co-question").focus();
});
$("co-clear").onclick = () => { clear(); $("co-question").focus(); };
document.addEventListener("click", (e) => {
  const button = e.target.closest("[data-explain]");
  if (button) explain({ kind: button.dataset.explain, ...(button.dataset.id && { id: Number(button.dataset.id) }) });
});
renderForm();
