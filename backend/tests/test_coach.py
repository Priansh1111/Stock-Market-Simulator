import json
import re
import threading
from pathlib import Path

import httpx
import pytest

from app.broker import charges, rupees
from app.coach.coach import ADVICE, ONLY_FACTS, UNKNOWN, UNSURE, Coach, asks_for_advice, numbers, quoted
from app.coach.facts import reason
from app.coach.notes import Notes, load
from app.coach.ollama import CoachUnavailable, Ollama
from app.exchange.book import BUY, SELL
from app.exchange.strategies import Rules, in_words
from test_simulator import at
from test_strategies import Lab, rules, signal

QUESTIONS = json.loads(Path(__file__).with_name("coach_questions.json").read_text(encoding="utf-8"))
QUESTIONS = QUESTIONS["tune"] + QUESTIONS["held_back"]


class ScriptedAI:
    """Finds passages by shared words, and says what the test tells it to."""

    def __init__(self):
        self.says, self.heard = [], []

    def embed(self, texts):
        words = [set(re.findall(r"[a-z]{4,}", t.lower())) - {"search", "query", "document"} for t in texts]
        return [[1.0 if any(hash_ == sum(map(ord, w)) % 997 for w in ws) else 0.0 for hash_ in range(997)] + [0.01] for ws in words]

    def fill_in(self, messages, form):
        self.heard.append(messages)
        say = self.says.pop(0) if self.says else "Fine."
        if isinstance(say, Exception):
            raise say
        if isinstance(say, dict):
            return say
        if "why" in form["properties"]:
            return {"why": say, "lesson": ""}
        first_note = messages[-1 if messages[-1]["content"].startswith("NOTE") else -3]["content"].split("\n")[1]
        return {"quote": first_note, "kind": "answer", "text": say}


class Class(Lab):
    def __init__(self):
        self.ai = ScriptedAI()
        super().__init__()

    def ask(self, question=None, http=None, status=200, **more):
        r = (http or self.http).post("/api/coach", json=({"question": question} if question else {}) | more)
        assert r.status_code == status, r.text
        return r.json()

    def facts(self, status=200, http=None, **about):
        r = (http or self.http).post("/api/coach/facts", json=about)
        assert r.status_code == status, r.text
        return r.json().get("facts")


@pytest.fixture
def room(monkeypatch):
    monkeypatch.setattr("app.coach.notes.CLOSE", 0.1)
    c = Class()
    yield c
    c.audit()


# --- the notes ------------------------------------------------------------
def test_the_notes_are_complete():
    passages = load()
    assert len({p.id for p in passages}) == len(passages) > 50
    assert all(p.text and p.title and len(p.text.split()) <= 130 and re.fullmatch(r"#/[a-z/]*", p.link) for p in passages)
    assert "<!--" not in "".join(p.text for p in passages)
    known = {p.id for p in passages}
    assert all(set(q.get("from", ())) <= known for q in QUESTIONS)


def test_searching(monkeypatch):
    vectors = {"a": [1, 0], "b": [0.8, 0.6], "c": [0, 1]}
    notes = Notes(lambda texts: [vectors[t[-1]] for t in texts])
    notes.passages = [type(notes.passages[0])(i, i, i, "#/") for i in "abc"]
    ids = lambda *q: [p.id for p in notes.search(*q)]
    monkeypatch.setattr("app.coach.notes.SPREAD", 0.3)
    assert ids("a") == ["a", "b"] and ids("c") == ["c"] and ids("a", "c") == ["a", "c", "b"]
    monkeypatch.setattr("app.coach.notes.MOST", 1)
    assert ids("a") == ["a"]
    monkeypatch.setattr("app.coach.notes.CLOSE", 1.1)
    assert ids("a") == []


# --- answers --------------------------------------------------------------
def test_an_answer_comes_with_its_notes(room):
    room.ai.says = ["**A limit order** waits for your price."]
    seen = room.ask("What is a limit order in this market?")
    assert (seen["kind"], seen["text"], seen["facts"], seen["title"]) == ("answer", "A limit order waits for your price.", [], None)
    sent = room.ai.heard[0][-1]["content"]
    assert len(seen["sources"]) == 1 and seen["sources"][0]["text"] in sent
    assert "Asha" not in str(room.ai.heard) and "example.com" not in str(room.ai.heard)


def test_a_quote_must_come_from_the_notes(room):
    text = "A limit buy waits until the price falls to your limit or lower."
    assert quoted(text, text) and quoted("a limit buy waits until price falls to your limit", text)
    assert not quoted("a limit", text) and not quoted("", text) and not quoted("A limit buy always trades at once today", text)
    made_up = {"quote": "Limit orders are always free for everyone.", "kind": "answer", "text": "They are free."}
    room.ai.says = [made_up, "They wait for your price."]
    assert room.ask("What is a limit order?")["text"] == "They wait for your price."
    room.ai.says = [made_up, made_up]
    assert room.ask("What is a limit order?")["kind"] == "unsure"


@pytest.mark.parametrize("case", QUESTIONS, ids=lambda c: c["q"][:40])
def test_plain_questions_are_never_mistaken_for_requests_for_tips(case):
    if case["want"] != "refuse":
        assert not asks_for_advice(case["q"])


@pytest.mark.parametrize("question", [
    "Should I buy TCS tomorrow?", "should i sell now or wait", "which stock is best right now", "Will Reliance go up next week?",
    "give me a hot tip", "Is HDFC Bank a good investment?", "predict tomorrow's nifty", "Which share should I buy?",
    "is it a good time to buy INFY", "What is the best stock for beginners?"])
def test_requests_for_tips_never_reach_the_ai(room, question):
    seen = room.ask(question)
    assert (seen["kind"], seen["text"]) == ("advice", ADVICE) and room.ai.heard == []


@pytest.mark.parametrize("question", [
    "Should I use a limit order to buy?", "Why did my TCS order to sell not fill?", "How should I sell shares I own?",
    "What does it mean to hold a stock?", "How did I lose money on Infosys?", "Which stock exchange does this use?"])
def test_ordinary_questions_do(question):
    assert not asks_for_advice(question)


def test_the_ai_can_turn_a_question_away_too(room):
    room.ai.says = [{"kind": "advice", "text": "Buy!"}, {"kind": "unknown", "text": ""}]
    assert room.ask("My uncle says this market share will double")["text"] == ADVICE
    seen = room.ask("What is a market in Paris?")
    assert (seen["kind"], seen["text"], seen["sources"]) == ("unknown", UNKNOWN, [])


def test_nothing_close_in_the_notes(room, monkeypatch):
    monkeypatch.setattr("app.coach.notes.CLOSE", 1.1)
    assert room.ask("What is a limit order?")["kind"] == "unknown" and room.ai.heard == []


@pytest.mark.parametrize("bad, complaint", [
    ("You pay ₹55 for that.", "55"), ("It costs 1,234.50 in all.", "1234.50"), ("", "empty"), ("word " * 300, "too long"),
    ("You should buy more shares.", "trading advice"), ("I recommend selling. It's a good time to sell.", "trading advice"),
    ("The price will rise soon.", "prediction"), ("Yes, it always trades.", "yes or no"), ("No. It waits.", "yes or no"), ({}, "empty")])
def test_answers_that_fail_a_check_are_written_again(room, bad, complaint):
    room.ai.says = [bad, "A limit order waits."]
    seen = room.ask("What is a limit order?")
    assert (seen["kind"], seen["text"]) == ("answer", "A limit order waits.")
    assert complaint in room.ai.heard[1][-1]["content"]
    room.ai.says = [bad, bad]
    seen = room.ask("What is a limit order?")
    assert (seen["kind"], seen["text"]) == ("unsure", UNSURE) and seen["sources"]


def test_which_numbers_are_allowed(room):
    assert numbers("₹1,00,000.50 and 35 days, 0.10%") == numbers("100000.5, 35.0, .1 and 0.1") - numbers("1") - numbers("5") | numbers("0.1")
    room.ai.says = ["You asked about 7,310 shares."]
    assert room.ask("Can I place an order for 7310 shares?")["kind"] == "answer"


def test_follow_up_questions(room):
    room.ai.says = ["Because 77 matters."]
    before = {"question": "Is the spread the gap between the highest price a buyer offers and the lowest price a seller asks?", "answer": "It is 77."}
    seen = room.ask("why is that", previous=before)
    assert seen["kind"] == "answer" and "The spread" in [s["title"] for s in seen["sources"]]
    assert "You answered: It is 77." in room.ai.heard[0][-1]["content"]


# --- when the AI is away --------------------------------------------------
def test_when_the_ai_is_away(room):
    room.ai.says = [CoachUnavailable("The Coach is offline.")]
    assert room.ask("What is a limit order?", status=503)["detail"] == "The Coach is offline."
    assert room.ask("What is a limit order?")["kind"] == "answer"  # and the line isn't stuck


def test_talking_to_ollama():
    sent = []

    def server(request):
        body = json.loads(request.content)
        sent.append((request.url.path, body))
        if request.url.path == "/api/embed":
            return httpx.Response(200, json={"embeddings": [[1.0]]})
        return httpx.Response(200, json={"message": {"content": '{"text": "Hello"}'}})

    ai = Ollama(httpx.MockTransport(server))
    assert ai.embed(["x"]) == [[1.0]] and ai.fill_in([{"role": "user", "content": "hi"}], {"type": "object"}) == {"text": "Hello"}
    assert sent[1][1]["format"] == {"type": "object"} and sent[1][1]["think"] is False and sent[1][1]["stream"] is False

    def failing(error):
        def handler(_):
            if isinstance(error, Exception):
                raise error
            return error
        return Ollama(httpx.MockTransport(handler))
    for error, text in ((httpx.Response(404), "ollama pull qwen3:4b"), (httpx.ConnectError("x"), "offline"), (httpx.ReadTimeout("x"), "too long"),
                        (httpx.Response(500), "offline"), (httpx.Response(200, text="not json"), "offline")):
        with pytest.raises(CoachUnavailable, match=text):
            failing(error).fill_in([], {})
    assert failing(httpx.Response(200, json={"message": {"content": '{"text": "cut o'}})).fill_in([], {}) == {}


# --- limits ---------------------------------------------------------------
def test_limits(room):
    for _ in range(20):
        room.ask("What is a limit order?")
    room.ask("What is a limit order?", status=429)
    assert room.ask("What is a limit order?", http=room.client("ravi@example.com"))["kind"] == "answer"
    room.real_now += 601
    room.ask("What is a limit order?")


def test_one_at_a_time():
    ai, inside, go = ScriptedAI(), threading.Event(), threading.Event()
    most = [0, 0]

    def chat(*_):
        most[0] += 1
        most[1] = max(most)
        inside.set()
        go.wait(5)
        most[0] -= 1
        return {"quote": coach.notes.passages[0].text, "kind": "answer", "text": "Fine."}
    ai.fill_in = chat
    coach = Coach(ai)
    coach.notes.search = lambda *_: coach.notes.passages[:1]
    ask = lambda user: coach.reply(user, "What is a share?")
    threads = [threading.Thread(target=ask, args=(user,)) for user in range(5)]
    for t in threads:
        t.start()
    inside.wait(5)
    while len(coach.asking) < 5:
        pass
    with pytest.raises(CoachUnavailable, match="last question"):
        ask(0)
    with pytest.raises(CoachUnavailable, match="busy"):
        ask(9)
    go.set()
    for t in threads:
        t.join()
    assert most[1] == 1 and not coach.asking and ask(0)["kind"] == "answer"


@pytest.mark.parametrize("body", [
    {}, {"question": "?"}, {"question": "x" * 501}, {"about": {"kind": "practice_order"}}, {"about": {"kind": "strategy", "id": 1}},
    {"about": {"kind": "test"}}, {"about": {"kind": "test", "id": 1, "rules": rules()}}, {"about": {"kind": "users", "id": 1}},
    {"question": "What?", "previous": {"question": "a"}}])
def test_bad_requests(room, body):
    assert room.http.post("/api/coach", json=body).status_code == 422


def test_it_needs_a_login(room):
    room.http.cookies.clear()
    room.ask("What is a share?", status=401)
    room.facts(status=401, kind="strategy")


# --- the facts it explains ------------------------------------------------
def test_facts_about_practice_orders(room):
    buy = room.order("BUY", 10).json()
    fee = charges("BUY", 100_000)
    assert room.facts(kind="practice_order", id=buy["id"]) == [
        "This was a market order to buy 10 TCS shares at the best price available.", "It traded at ₹100.00 a share, which is ₹1,000.00 in all.",
        f"The charges were {rupees(fee)}.", f"So you paid {rupees(100_000 + fee)} in total.", "The latest price is ₹100.00 a share."]
    sell = room.order("SELL", 10).json()
    facts = room.facts(kind="practice_order", id=sell["id"])
    assert facts[3:] == [f"Those shares had cost {rupees(100_000 + fee)}, including the charges for buying them.",
                         f"Before the charges for selling, that is a loss of {rupees(fee)}.",
                         f"After them, the result is a loss of {rupees(-round(sell['realized_pnl'] * 100))}.",
                         "With no charges at all, it would have come out about even.",
                         "The main reason is the charges, because the price hardly changed."]
    wait = room.order("BUY", 1, 95).json()
    assert room.facts(kind="practice_order", id=wait["id"])[1:] == [
        "It is still waiting, so nothing has been bought or sold yet.", "The latest price is ₹100.00. It would have to fall by ₹5.00 to reach the limit."]
    room.http.delete(f"/api/orders/{wait['id']}")
    assert room.facts(kind="practice_order", id=wait["id"])[1] == "It was cancelled without trading. The reason: Cancelled by you."
    room.now = at(25, 20, 0)
    assert "The market is closed now" in room.facts(kind="practice_order", id=room.order("BUY", 1, 95).json()["id"])[-1]


def test_a_gain_smaller_than_the_charges(room):
    room.send("BUY", 100)
    room.move_price(BUY, 2)
    sold = room.send("SELL", 100).json()
    facts = " ".join(room.facts(kind="exchange_order", id=sold["id"]))
    assert facts.endswith("The main reason is the charges, because the price hardly changed.")
    paid, got = 100 * 10010, 100 * 10010
    cost = paid + charges(BUY, paid)
    assert f"had cost {rupees(cost)}" in facts and f"the result is a loss of {rupees(cost - got + charges(SELL, got))}" in facts


@pytest.mark.parametrize("price, fees, words", [
    (0, 20, "charges, because the price hardly"), (-0.3, 20, "price hardly"), (50, 20, "price: it rose by more"), (15, 20, "charges: the price rose"),
    (-50, 20, "price: it fell"), (-15, 20, "charges. The price also fell")])
def test_the_main_reason(price, fees, words):
    assert words in reason(price, fees)


def test_the_main_reason_for_a_strategy():
    assert "overall, its shares were sold for less" in reason(-50, 20, many=True) and "its shares gained more" in reason(50, 20, many=True)
    assert "its shares gained a little" in reason(15, 20, many=True) and "Its shares also lost" in reason(-15, 20, many=True)


def test_what_a_sale_would_have_made_without_charges(room):
    room.send("BUY", 300)
    room.move_price(SELL, 30)
    sold = room.send("SELL", 300).json()
    bought_at, sold_at = room.look()["account"]["orders"][1]["avg_price"], sold["avg_price"]
    line = next(f for f in room.facts(kind="exchange_order", id=sold["id"]) if f.startswith("With no charges"))
    told = float(line.split("₹")[1].rstrip(".").replace(",", ""))
    assert "a loss of" in line and abs(told - 300 * (bought_at - sold_at)) <= 0.02


def test_a_loss_is_never_called_a_profit(room):
    room.send("BUY", 100)
    sold = room.send("SELL", 100).json()
    about = {"kind": "exchange_order", "id": sold["id"]}
    lost = next(f for f in room.facts(**about) if f.startswith("After them")).split("₹")[1].rstrip(".")
    room.ai.says = [f"You made a small profit of ₹{lost}.", f"You made a loss of ₹{lost}."]
    assert room.ask("did I win?", about=about)["text"] == f"You made a loss of ₹{lost}."
    assert "was a loss, not a profit" in room.ai.heard[0][-1]["content"]


def test_the_cost_of_sold_shares_matches_the_accounts(room):
    """Several buys at different prices, sold in parts, with the profit worked out by the exchange itself as the judge."""
    room.send("BUY", 300)
    room.move_price(BUY, 5)
    room.send("BUY", 77)
    before = 0
    for quantity in (50, 133, 194):
        room.move_price(SELL, 3)
        sold = room.send("SELL", quantity).json()
        realized = room.look()["account"]["realized_pnl"]
        made = round(realized - before, 2)
        before = realized
        word = "profit" if made > 0 else "loss"
        assert f"After them, the result is a {word} of {rupees(abs(round(made * 100)))}." in room.facts(kind="exchange_order", id=sold["id"])


def test_facts_about_orders_that_did_not_fully_trade(room):
    room.send("BUY", 900)
    part = room.send("BUY", 900).json()
    facts = room.facts(kind="exchange_order", id=part["id"])
    assert f"{part['filled']} of the 900 shares traded" in facts[1] and facts[-1].startswith("The rest was cancelled. The reason: ")
    wait = room.send("SELL", 10, 200).json()
    assert room.facts(kind="exchange_order", id=wait["id"])[1:] == [
        "It is still waiting for someone to agree to the price.",
        f"The latest price is {rupees(round(room.look()['market']['price'] * 100))}. It would have to rise by "
        f"{rupees(20000 - round(room.look()['market']['price'] * 100))} to reach the limit."]


def test_facts_about_strategies(room):
    room.facts(status=404, kind="strategy")
    room.start(rules(("ABOVE", 1), stop_loss=None, sell=signal("FALLS", 0.5, 3)))
    assert room.facts(kind="strategy")[:3] == [
        "The rules: Buys 100 shares when the price is above ₹1.00, at most once every 5 minutes, and holds up to 200. "
        "Sells them all when they are up 1%, or when the price falls 0.5% in 3 minutes.",
        "It is running.", "It hasn't placed any orders this season."]
    room.turn()
    seen, facts = room.status()["result"], room.facts(kind="strategy")
    assert "It bought 1 time and sold 0 times." in facts and "It still holds 100 shares, counted at the latest price." in facts
    assert f"Before charges, its trades made neither a profit nor a loss." in facts
    assert f"The result is a loss of {rupees(-round(seen['total'] * 100))}." in facts
    order = room.status()["orders"][0]
    assert "Your strategy placed it. The reason it gave: The price was ₹100.00, above ₹1.00." in room.facts(kind="exchange_order", id=order["id"])
    room.send("SELL", 30)
    assert not any("Before charges" in f for f in room.facts(kind="strategy"))  # it can't be split up any more


def test_facts_about_a_test(room):
    for _ in range(31):
        room.ex.place(room.bots[1].portfolio_id, room.bot.stock_id, BUY, 1)
        room.now_us += 60 * 10**6
    room.facts(status=422, kind="test")
    facts = room.facts(kind="test", rules=rules(("ABOVE", 1)))
    assert facts[1] == "The test covered 31 minutes of prices, in which the price itself went up 0.00%."
    assert "It bought 2 times and sold 0 times." in facts
    assert room.facts(kind="test", rules=rules(("BELOW", 1)))[-1] == "The rules never placed an order."


def test_nobody_can_explain_anothers_orders(room):
    ravi = room.client("ravi@example.com")
    mine, his = room.order("BUY", 1).json(), room.send("BUY", 1).json()
    for kind, order in (("practice_order", mine), ("exchange_order", his)):
        room.facts(kind=kind, id=order["id"])
        room.facts(status=404, http=ravi, kind=kind, id=order["id"])
        room.ask(status=404, http=ravi, about={"kind": kind, "id": order["id"]})
    room.facts(status=404, http=ravi, kind="strategy")


def test_explaining(room):
    order = room.send("BUY", 100).json()
    about = {"kind": "exchange_order", "id": order["id"]}
    room.ai.says = ["You paid ₹10,021.87 in total."]
    seen = room.ask(about=about)
    sent = room.ai.heard[0][-1]["content"]
    assert seen["kind"] == "answer" and seen["facts"] == room.facts(**about) and seen["title"] == "Buy 100 Demo Industries shares"
    assert all(f in sent for f in seen["facts"])
    room.ai.says = ["You lost ₹99,999."] * 2
    seen = room.ask(about=about)
    assert (seen["kind"], seen["text"]) == ("unsure", ONLY_FACTS) and seen["facts"]
    room.ai.says = ["Because you bought them."]
    assert room.ask("zzzz qqqq", about=about)["kind"] == "answer"  # no notes fit, but the facts may
    assert room.ask("Should I sell now?", about=about)["kind"] == "advice"


def test_rules_in_words():
    assert in_words(Rules(**rules(("RISES", 0.25, 1), take_profit=None, stop_loss=10, wait=1, quantity=1, most=1))) == \
        "Buys 1 share when the price rises 0.25% in 1 minute, at most once a minute, and holds up to 1. Sells them all when they are down 10%."
