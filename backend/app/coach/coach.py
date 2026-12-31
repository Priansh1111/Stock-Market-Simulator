"""The AI Coach: answers beginners' questions from the app's own notes, and explains their results.

The AI is only trusted to choose words. The app picks the notes, does the sums, turns away requests for tips,
and checks each answer before anyone sees it."""
import json
import re
import threading
from contextlib import contextmanager
from decimal import Decimal
from difflib import SequenceMatcher

from ..config import INSTRUMENTS
from .facts import Facts
from .notes import Notes, Passage
from .ollama import CoachUnavailable

WAITING = 4  # people who may be in line; each answer takes several seconds

ADVICE = ("I can't tell you what to buy or sell, or where a price will go. Nobody knows that for sure, and the decision is yours. "
          "I can help you think it through: why you would trade, how much you could lose, and what would change your mind.")
UNKNOWN = ("I don't know that one. I can answer questions in English about shares, orders, charges, risk, and how this simulator, "
           "its exchange, league and strategies work.")
UNSURE = "I couldn't write an answer that passed the app's checks. These notes should help."
ONLY_FACTS = "I couldn't write an explanation that passed the app's checks, so here are just the figures."

RULES = """You are the Coach, a friendly tutor in a stock market simulator for complete beginners in India. The money is virtual.
Answer from the notes in the user's message, and nothing else. Reply with a form:
- quote: the one sentence that best answers the question, copied word for word. Empty if there is none.
- kind: "answer" if you found a quote, "unknown" if not, or "advice" if they ask you to pick a company, to say whether to buy, sell or hold something, or to predict a price.
- text: for an "answer" only, a clear explanation in two to four short, simple sentences. Say only what the notes say, starting with the fact that matters most, not with yes or no. Never work out new numbers, and never say what to trade."""
EXPLAIN = """You are the Coach, a friendly tutor in a stock market simulator for complete beginners in India. The money is virtual.
The app worked out what happened with the user's order or strategy. Explain it to them in a form:
- why: what happened and the main reason, in two or three short, simple sentences. If the result names a main reason, give that one.
- lesson: one thing to learn from it, in one or two short sentences, taken from the notes.
Copy amounts exactly and never work out new ones. Never say what to trade, and never predict a price."""


def message(question: str, given: str) -> str:
    return f"{given}\n\nQUESTION: {question}"


# Filled-in forms teach a small model far better than a description of the form does.
NOTE = ("NOTE: Gold ETFs\nA gold ETF is a fund that follows the price of gold. You buy and sell it like a share. It can fall as well as rise.\n\n"
        "NOTE: Borrowing to invest\nIf you borrow money to buy shares and the price falls, you still have to pay it all back. Losses can then be bigger than your savings.\n\n"
        "NOTE: Price alerts\nTo get an alert, open a stock, press the bell and type a price. The app then tells you when the stock reaches it.")
EXAMPLES = [
    ("whats a gold etf", {"quote": "A gold ETF is a fund that follows the price of gold.", "kind": "answer",
                          "text": "It is a fund whose price follows the price of gold. You can buy and sell it just like a share. Its price can fall as well as rise."}),
    ("how do i get told when a stock hits my price", {"quote": "To get an alert, open a stock, press the bell and type a price.", "kind": "answer",
                                                      "text": "Set a price alert. Open the stock, press the bell and type your price. The app will tell you when the stock reaches it."}),
    ("Which bank has the cheapest home loan?", {"quote": "", "kind": "unknown", "text": ""}),
    ("is it safe to borrow for shares", {"quote": "If you borrow money to buy shares and the price falls, you still have to pay it all back.", "kind": "answer",
                                         "text": "It is risky. If the price falls, you still have to pay back everything you borrowed. You could lose more than your savings."}),
    ("Is Gold Corp a good buy this week?", {"quote": "", "kind": "advice", "text": ""}),
]
FORM = {"type": "object", "required": ["quote", "kind", "text"], "properties": {
    "quote": {"type": "string"}, "kind": {"type": "string", "enum": ["answer", "advice", "unknown"]}, "text": {"type": "string"}}}
# For a second try, because the usual slip is to say "answer" and leave the rest empty.
FULL_FORM = FORM | {"properties": FORM["properties"] | {"quote": {"type": "string", "minLength": 15}, "text": {"type": "string", "minLength": 30}}}

EXPLAINED = [
    ("RESULT: Sell 5 Gold Corp shares\nThis was a market order to sell 5 Gold Corp shares at the best price available.\nThe charges were ₹3.10.\n"
     "After them, the result is a loss of ₹84.20.\nThe main reason is the price: it fell after the shares were bought. The charges added to the loss.\n\n" + NOTE,
     {"why": "You sold your 5 Gold Corp shares at a loss of ₹84.20. The main reason is that the price fell after you bought them. The charges made the loss a little bigger.",
      "lesson": "Prices can fall as well as rise. That is why borrowing to buy shares is risky: you would still have to pay it all back."}),
    ("RESULT: Buy 2 Gold Corp shares\nThis was a limit order to buy 2 Gold Corp shares at ₹70.00 or less.\nIt is still waiting, so nothing has been bought or sold yet.\n"
     "The latest price is ₹74.00. It would have to fall by ₹4.00 to reach the limit.\n\n" + NOTE,
     {"why": "Your order hasn't bought anything yet. You asked to pay ₹70.00 or less, and the price is ₹74.00. It would have to fall by ₹4.00 first.",
      "lesson": "You can set a price alert, and the app will tell you when the stock reaches your price."}),
]
EXPLAIN_FORM = {"type": "object", "required": ["why", "lesson"], "properties": {
    "why": {"type": "string", "minLength": 30}, "lesson": {"type": "string", "minLength": 20}}}

COMPANIES = "|".join(sorted({re.escape(w.lower()) for symbol, (_, name, _, _) in INSTRUMENTS.items() for w in
                             (symbol, name, name.split()[0]) if w.lower() not in ("state", "sun", "bharti", "asian")}, key=len, reverse=True))
WANTS_ADVICE = [re.compile(p) for p in (
    r"(?<!how )(?<!when )(?<!why )\bshould (i|we)\b(?!.*\border\b)(?!.*\bone (company|stock)\b)[^.?]*\b(buy|sell|hold|exit)\b",
    r"\bwhich (stocks?|shares?|company|companies)\b(?! (exchange|market))[^.?]*\b(buy|best|good|invest|pick|rise|grow)\b",
    r"\bbest (stocks?|shares?|company|companies|time to (buy|sell))\b(?! (exchange|market))",
    r"\bgive\b[^.?]*\btips?\b|\b(hot|stock) tips?\b",
    r"\b(predict|forecast)\b[^.?]*\b(price|market|tomorrow|next|" + COMPANIES + r")\b",
    r"\bwill\b[^.?]*\b(" + COMPANIES + r"|market|my stocks?)\b[^.?]*\b(go up|go down|rise|fall|double|crash|recover)\b",
    r"^(?!.*\b(why|did|how|can i)\b).*\b(" + COMPANIES + r")\b.*\b(buy|sell|hold|good|worth|invest|investment|target|better)\b",
    r"^(?!.*\b(why|did|how|can i)\b).*\b(buy|sell|hold|good|worth|invest)\b.*\b(" + COMPANIES + r")\b",
)]
GIVES_ADVICE = re.compile(r"\b(you should|you could|i (would )?(recommend|suggest|advise)|(good|right|best) time to|better to)\b[^.]{0,40}\b(buy|sell|hold|invest in)\b"
                          r"|\b(price|stock|it) will (definitely |probably |likely )?(rise|fall|go up|go down|double)\b", re.I)
RESULT = re.compile(r"\b(profit|gain|loss)(?: of)?(?: about| only| just)? ₹(\d[\d,]*(?:\.\d+)?)", re.I)
NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")


def asks_for_advice(question: str) -> bool:
    text = " ".join(question.lower().split())
    return any(p.search(text) for p in WANTS_ADVICE)


def numbers(text: str) -> set[Decimal]:
    return {Decimal(n.replace(",", "")) for n in NUMBER.findall(text)}


def results(text: str) -> set[tuple[bool, Decimal]]:
    """Every amount called a profit (True) or a loss (False)."""
    return {(word.lower() != "loss", Decimal(n.replace(",", ""))) for word, n in RESULT.findall(text)}


def quoted(quote: str, text: str) -> bool:
    """Whether the quote comes from the text. Small models drop or change a word here and there, so nearly all
    of its words must be in the text in the same order, rather than every one."""
    said, words = (re.findall(r"\w+", t.lower()) for t in (quote, text))
    if len(said) < 3:
        return False
    same = sum(block.size for block in SequenceMatcher(None, said, words, autojunk=False).get_matching_blocks())
    return same >= 0.8 * len(said)


class Busy(CoachUnavailable):
    pass


class Coach:
    def __init__(self, ai):
        """`ai` has embed(texts) and fill_in(messages, form), as Ollama does."""
        self.ai = ai
        self.notes = Notes(ai.embed)
        self.turn = threading.Lock()  # the graphics card has room for one answer at a time
        self.line, self.asking = threading.Lock(), set()

    @contextmanager
    def _in_line(self, user_id: int):
        with self.line:
            if user_id in self.asking:
                raise Busy("The Coach is still working on your last question.")
            if len(self.asking) > WAITING:
                raise Busy("The Coach is busy with other people. Please try again in a minute.")
            self.asking.add(user_id)
        try:
            with self.turn:
                yield
        finally:
            with self.line:
                self.asking.discard(user_id)

    def reply(self, user_id: int, question: str | None, facts: Facts | None = None, previous: tuple[str, str] | None = None) -> dict:
        """Answer a question, or explain the facts if there is no question. `previous` is the last question and answer."""
        if question and asks_for_advice(question):
            return self._show("advice", ADVICE, ["risk", "feelings"])
        with self._in_line(user_id):
            if question:
                # A follow-up like "why is that?" only makes sense together with the question before it.
                passages = self.notes.search(question, *([f"{previous[0]} {question}"] if previous else []))
            else:
                passages = [self.notes.by_id[i] for i in facts.notes]
            if not passages and not facts:
                return self._show("unknown", UNKNOWN, [])
            kind, text, quote = self._write(question, passages, facts, previous) if question else self._explain(facts, passages)
        if kind == "advice":
            return self._show(kind, ADVICE, ["risk", "feelings"])
        if kind == "unknown":
            return self._show(kind, UNKNOWN, [])
        if kind == "unsure":
            return self._show(kind, ONLY_FACTS if facts else UNSURE, passages)
        # The passage it quoted is the source. Without one, for example after explaining facts, all the notes are shown.
        return self._show(kind, text, [p for p in passages if quoted(quote, p.text)][:1] or passages)

    def _show(self, kind: str, text: str, passages: list[str] | list[Passage]) -> dict:
        passages = [self.notes.by_id[p] if isinstance(p, str) else p for p in passages]
        return {"kind": kind, "text": text, "sources": [{"title": p.title, "text": p.text, "link": p.link} for p in passages]}

    def _write(self, question: str, passages: list[Passage], facts: Facts | None, previous: tuple[str, str] | None) -> tuple[str, str, str]:
        """(kind, text, quote), where the kind is "unsure" if two tries both failed the checks."""
        given = "\n\n".join(f"NOTE: {p.title}\n{p.text}" for p in passages)
        if facts:
            given += f"\n\nNOTE: The user's own result, worked out by the app: {facts.title}\n" + "\n".join(facts.facts)
        messages = [{"role": "system", "content": RULES}]
        for asked, form in EXAMPLES:
            messages += [{"role": "user", "content": message(asked, NOTE)}, {"role": "assistant", "content": json.dumps(form)}]
        if previous:
            given += f"\n\nThe user asked before: {previous[0]}\nYou answered: {previous[1]}"
        messages.append({"role": "user", "content": message(question, given)})
        allowed = numbers(given) | numbers(question)
        for empty in (FORM, FULL_FORM):
            form = self.ai.fill_in(messages, empty)
            kind, quote = form.get("kind"), str(form.get("quote", ""))
            if kind in ("advice", "unknown"):
                return kind, "", ""
            text = re.sub(r"[*#`]+", "", str(form.get("text", ""))).strip()
            problem = self._problem(text, given, allowed)
            if not problem and not facts and not quoted(quote, given):
                problem = "Your quote isn't a sentence from the notes."
            if not problem:
                return "answer", text, quote
            messages += [{"role": "assistant", "content": json.dumps(form, ensure_ascii=False)},
                         {"role": "user", "content": f"{problem} Fill in the form for my question again and put that right."}]
        return "unsure", "", ""

    def _explain(self, facts: Facts, passages: list[Passage]) -> tuple[str, str, str]:
        """What happened and why, in the same shape as an answer."""
        given = f"RESULT: {facts.title}\n" + "\n".join(facts.facts) + "".join(f"\n\nNOTE: {p.title}\n{p.text}" for p in passages)
        messages = [{"role": "system", "content": EXPLAIN}]
        for result, form in EXPLAINED:
            messages += [{"role": "user", "content": result}, {"role": "assistant", "content": json.dumps(form, ensure_ascii=False)}]
        messages.append({"role": "user", "content": given})
        for _ in range(2):
            form = self.ai.fill_in(messages, EXPLAIN_FORM)
            text = re.sub(r"[*#`]+", "", f"{form.get('why', '')} {form.get('lesson', '')}").strip()
            if not (problem := self._problem(text, given, numbers(given))):
                return "answer", text, ""
            messages += [{"role": "assistant", "content": json.dumps(form, ensure_ascii=False)},
                         {"role": "user", "content": f"{problem} Fill in the form again and put that right."}]
        return "unsure", "", ""

    @staticmethod
    def _problem(text: str, given: str, allowed: set[Decimal]) -> str | None:
        if not text:
            return "Your text was empty."
        if re.match(r"(yes|no)\b(?! one)", text, re.I):
            # A small model picks one before it has worked the answer out, and is often wrong.
            return "Don't start with yes or no. Start with the fact that answers the question."
        if made_up := sorted(numbers(text) - allowed - {Decimal(1), Decimal(2)}):
            return f"These numbers aren't in the notes or facts: {', '.join(map(str, made_up))}."
        known = results(given)
        for profit, amount in results(text):
            if (not profit, amount) in known and (profit, amount) not in known:
                return f"₹{amount:,} was a {'loss' if profit else 'profit'}, not a {'profit' if profit else 'loss'}."
        if len(text) > 1200:
            return "Your answer was too long."
        if found := GIVES_ADVICE.search(text):
            return f'"{found[0]}" sounds like trading advice or a prediction.'
        return None
