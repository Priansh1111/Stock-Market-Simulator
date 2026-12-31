import pytest
from sqlalchemy import select

from app.broker import charges
from app.exchange.book import BUY, SELL
from app.exchange.engine import Exchange, ExchangeError
from app.exchange.strategies import Rules, Strategies, Tally, decide, try_out
from app.exchange.tables import Portfolio, Stock, StrategyOrder
from app.exchange.views import MINUTE, SECOND, ExchangeView, Prices
from test_league import Game


def signal(when, *numbers):
    return {"when": when} | ({"percent": numbers[0], "minutes": numbers[1]} if len(numbers) == 2 else {"price": numbers[0]})


def rules(buy=("FALLS", 1, 10), **more):
    return {"buy": signal(*buy), "take_profit": 1, "stop_loss": 2, "quantity": 100, "most": 200, "wait": 5} | more


def line(*closes, before=10000):
    """One price a minute, in paise, ending with the latest."""
    return Prices([(i + 1) * MINUTE for i in range(len(closes))], list(closes), before)


def asked(raw, prices, tally=None):
    return decide(Rules(**raw), tally or Tally(), prices.closes[-1], prices, prices.ends[-1])


class Lab(Game):
    def __init__(self):
        super().__init__()
        self.strategies = self.app.state.strategies

    def start(self, raw, http=None):
        r = (http or self.http).put("/api/strategy", json=raw)
        assert r.status_code == 200, r.text
        return r.json()

    def status(self, http=None):
        return (http or self.http).get("/api/strategy").json()

    def turn(self, seconds=1):
        self.now_us += seconds * SECOND
        self.strategies.step()

    def shares(self, http=None):
        return self.look(http)["account"]["shares"]

    def move_price(self, side, steps):
        """Another bot trades with the market maker until its price has moved this many steps."""
        for _ in range(steps):
            self.ex.place(self.bots[1].portfolio_id, self.bot.stock_id, side, 400)
            self.bot.step()


@pytest.fixture
def lab():
    x = Lab()
    yield x
    x.audit()


# --- the rules ------------------------------------------------------------
@pytest.mark.parametrize("buy, closes, buys", [
    (("FALLS", 1, 3), (10000, 10000, 10000, 9900), True), (("FALLS", 1, 3), (10000, 10000, 10000, 9901), False),
    (("FALLS", 1, 2), (10000, 9900, 9900, 9900), False), (("FALLS", 1, 3), (10000, 9900, 9900, 9900), True),
    (("RISES", 1, 3), (10000, 10000, 10000, 10100), True), (("RISES", 1, 3), (10000, 10000, 10000, 9000), False),
    (("BELOW", 99.5), (9949,), True), (("BELOW", 99.5), (9950,), False),
    (("ABOVE", 99.5), (9951,), True), (("ABOVE", 99.5), (9950,), False),
    (("FALLS", 1, 60), (9900,), True)])  # before the first minute, the price was 100
def test_when_it_buys(buy, closes, buys):
    move = asked(rules(buy), line(*closes))
    assert bool(move) is buys and (not move or move[:2] == (BUY, 100))


def test_minutes_without_trades_keep_the_last_price():
    prices = Prices([1 * MINUTE, 60 * MINUTE], [10000, 9900], 5000)
    assert asked(rules(("FALLS", 1, 5)), prices)[2] == "The price fell 1.00% in 5 minutes"


@pytest.mark.parametrize("closes, more, why", [
    ((10100,), {}, "Its shares were up 1.00% on what it paid"), ((10099,), {}, None),
    ((9800,), {}, "Its shares were down 2.00% on what it paid"), ((9801,), {}, None),
    ((10100,), {"take_profit": None}, None), ((9800,), {"stop_loss": None}, None),
    ((9990,), {"sell": signal("BELOW", 100)}, "The price was ₹99.90, below ₹100.00"),
    ((10050, 10000), {"sell": signal("FALLS", 0.4, 1)}, "The price fell 0.50% in 1 minute")])
def test_when_it_sells(closes, more, why):
    held = Tally(shares=150, cost=150 * 10000)
    move = asked(rules(("BELOW", 1), **more), line(*closes), held)
    assert move == ((SELL, 150, why) if why else None)


def test_limits_on_buying():
    always = rules(("ABOVE", 1), take_profit=50)
    prices = line(*[10000] * 20)
    now = prices.ends[-1]
    held = lambda shares, ago: Tally(shares=shares, cost=shares * 10000, bought_at=now - ago)
    assert asked(always, prices, held(100, 5 * MINUTE))[:2] == (BUY, 100)
    assert asked(always, prices, held(100, 5 * MINUTE - 1)) is None  # too soon
    assert asked(always, prices, held(101, 60 * MINUTE)) is None  # would hold more than allowed
    assert asked(always, prices, held(0, MINUTE)) is None  # selling doesn't shorten the wait


def test_the_tally():
    t = Tally()
    t.add(BUY, 100, 10000_00, 10_00, 5)
    t.add(BUY, 100, 11000_00, 10_00, 9)
    t.add(SELL, 50, 6000_00, 5_00, 12)
    assert (t.shares, t.cost, t.realized, t.charges) == (150, 15765_00, 6000_00 - 5_00 - 5255_00, 25_00)
    assert (t.buys, t.sells, t.bought_at) == (2, 1, 9)
    t.keep(200)
    assert t.shares == 150
    t.keep(50)
    assert (t.shares, t.cost) == (50, 5255_00)
    t.keep(0)
    assert (t.shares, t.cost) == (0, 0)


@pytest.mark.parametrize("change", [
    {"take_profit": None, "stop_loss": None}, {"most": 99}, {"quantity": 0}, {"quantity": 10_001, "most": 10_001}, {"wait": 0},
    {"take_profit": 0}, {"take_profit": 1.234}, {"stop_loss": 51}, {"buy": {"when": "FALLS", "percent": 1}},
    {"buy": {"when": "BELOW", "percent": 1, "minutes": 5}}, {"buy": {"when": "FALLS", "percent": 1, "minutes": 5, "price": 9}},
    {"buy": {"when": "__import__('os')", "price": 9}}, {"buy": {"when": "FALLS", "percent": 1, "minutes": 121}},
    {"sell": {"when": "ABOVE", "price": "NaN"}}, {"buy": {"when": "ABOVE", "price": 0}}])
def test_bad_rules_are_refused(lab, change):
    assert lab.http.put("/api/strategy", json=rules() | change).status_code == 422
    assert lab.http.post("/api/strategy/test", json=rules() | change).status_code == 422
    assert lab.status()["rules"] is None


# --- trying rules on past prices ------------------------------------------
def test_trying_rules_out():
    prices = line(*[10000] * 20, 9900, *[9900] * 10, 10060, *[10060] * 10)
    seen = try_out(Rules(**rules(("FALLS", 1, 10), wait=60)), prices)
    paid, got = 100 * 9910, 100 * 10050  # 10 paise worse than the last price, as with the market maker
    profit = got - charges(SELL, got) - paid - charges(BUY, paid)
    assert [(o["side"], o["quantity"], o["price"]) for o in seen["orders"]] == [("SELL", 100, 100.5), ("BUY", 100, 99.1)]
    assert seen["orders"][0]["profit"] == profit / 100 and seen["orders"][1]["profit"] is None
    assert seen["result"] == {"total": profit / 100, "realized": profit / 100, "unrealized": 0, "shares": 0, "avg_cost": None,
                              "charges": (charges(BUY, paid) + charges(SELL, got)) / 100, "buys": 1, "sells": 1}
    assert (seen["minutes"], seen["first_price"], seen["last_price"], seen["price_pct"]) == (42, 100, 100.6, 0.6)
    assert (seen["orders"][1]["time"], seen["from"], seen["to"]) == (21 * 60, 0, 42 * 60)


def test_a_trial_never_spends_more_than_the_starting_cash():
    seen = try_out(Rules(**rules(("ABOVE", 1), quantity=400, most=10_000, wait=1, take_profit=50)), line(*[10000] * 60))
    assert seen["result"]["buys"] == 2 and seen["result"]["shares"] == 800


def test_a_trial_needs_some_prices_and_changes_nothing(lab):
    r = lab.http.post("/api/strategy/test", json=rules())
    assert r.status_code == 409 and "only 0 minutes" in r.json()["detail"]
    for _ in range(31):
        lab.ex.place(lab.bots[1].portfolio_id, lab.bot.stock_id, BUY, 1)
        lab.now_us += 60 * SECOND
    before = lab.order_count()
    seen = lab.http.post("/api/strategy/test", json=rules(("ABOVE", 1))).json()
    assert seen["minutes"] == 31 and seen["result"]["buys"] == 2
    assert lab.order_count() == before and lab.status()["rules"] is None and lab.shares() == 0


# --- trading --------------------------------------------------------------
def test_a_whole_run(lab):
    lab.start(rules(("FALLS", 1, 10), take_profit=0.5))
    lab.turn()
    assert lab.shares() == 0
    lab.now_us += 5 * 60 * SECOND
    lab.move_price(SELL, 12)
    lab.turn()
    seen = lab.status()
    assert lab.shares() == 100 and seen["result"]["shares"] == 100 and seen["running"]
    assert (seen["orders"][0]["side"], seen["orders"][0]["filled"]) == ("BUY", 100)
    assert seen["orders"][0]["why"].startswith("The price fell 1.") and seen["orders"][0]["why"].endswith("in 10 minutes")
    lab.turn()
    assert lab.shares() == 100  # it waits before buying again
    lab.move_price(BUY, 10)
    lab.turn()
    seen = lab.status()
    assert lab.shares() == 0 and seen["orders"][0]["side"] == "SELL" and "on what it paid" in seen["orders"][0]["why"]
    account = lab.look()["account"]
    assert seen["result"]["total"] == account["total_pnl"] == account["realized_pnl"] > 0
    assert seen["result"]["charges"] == round(sum(o["charges"] for o in seen["orders"]), 2)


def test_it_leaves_its_owners_shares_and_orders_alone(lab):
    lab.send("BUY", 50)
    lab.start(rules(("ABOVE", 1), stop_loss=None, take_profit=None, sell=signal("BELOW", 1)))
    lab.turn()
    assert lab.shares() == 150
    waiting = lab.send("SELL", 120, 150).json()  # only 30 are free now
    lab.start(rules(("BELOW", 1), sell=signal("ABOVE", 1)))
    lab.turn()
    assert lab.shares() == 120 and lab.status()["result"]["shares"] == 70
    for _ in range(3):
        lab.turn()
    assert lab.shares() == 120
    lab.http.delete(f"/api/exchange/orders/{waiting['id']}")
    lab.turn()
    assert lab.shares() == 50 and lab.status()["result"]["shares"] == 0
    lab.turn()
    assert lab.shares() == 50


def test_shares_sold_by_hand_are_no_longer_the_strategys(lab):
    lab.start(rules(("ABOVE", 1), take_profit=50, stop_loss=50, wait=1440))
    lab.turn()
    lab.send("SELL", 60)
    assert lab.status()["result"]["shares"] == 40
    lab.send("SELL", 40)
    seen = lab.status()
    assert seen["result"]["shares"] == 0 and seen["result"]["total"] == 0
    lab.start(rules(("BELOW", 1), sell=signal("ABOVE", 1)))
    lab.turn()
    assert len(lab.status()["orders"]) == 1


def test_shares_bought_by_hand_later_do_not_replace_the_ones_sold(lab):
    lab.start(rules(("ABOVE", 1), take_profit=None, stop_loss=0.5, wait=1440))
    lab.turn()
    lab.send("SELL", 100)
    lab.turn()
    lab.send("BUY", 30)
    lab.move_price(SELL, 12)
    lab.turn()
    assert lab.shares() == 30


def test_stopping_and_changing(lab):
    lab.start(rules(("ABOVE", 1), take_profit=50, stop_loss=50, wait=1))
    lab.turn()
    seen = lab.http.delete("/api/strategy").json()
    assert not seen["running"] and seen["doing"] == [] and seen["rules"]["buy"]["when"] == "ABOVE" and not seen["season_ended"]
    assert seen["result"]["shares"] == 100  # stopping doesn't sell
    lab.turn(120)
    assert lab.shares() == 100
    lab.start(rules(("BELOW", 1), take_profit=None, stop_loss=None, sell=signal("ABOVE", 1)))
    lab.turn()
    assert lab.shares() == 0  # new rules look after the shares bought under the old ones
    assert lab.http.delete("/api/strategy").status_code == 200 == lab.http.delete("/api/strategy").status_code


def test_users_only_reach_their_own(lab):
    ravi = lab.client("ravi@example.com")
    lab.start(rules(("ABOVE", 1)))
    lab.turn()
    seen = lab.status(ravi)
    assert (seen["rules"], seen["running"], seen["orders"], seen["result"]) == (None, False, [], None)
    ravi.delete("/api/strategy")
    assert lab.status()["running"] and lab.shares(ravi) == 0
    lab.http.cookies.clear()
    for send in (lambda: lab.http.get("/api/strategy"), lambda: lab.http.put("/api/strategy", json=rules()),
                 lambda: lab.http.delete("/api/strategy"), lambda: lab.http.post("/api/strategy/test", json=rules())):
        assert send().status_code == 401


def test_it_does_not_order_what_it_cannot_pay_for(lab):
    lab.start(rules(("ABOVE", 1), quantity=1100, most=1100))
    before = lab.order_count()
    for _ in range(3):
        lab.turn()
    assert lab.order_count() == before
    assert "There wasn't enough free cash for its last try to buy." in lab.status()["doing"]


def test_it_does_not_order_when_nobody_would_trade(lab):
    lab.start(rules(("ABOVE", 1), take_profit=50, stop_loss=50, wait=1))
    lab.turn()
    for order in lab.bot.look()[1]:
        lab.ex.cancel(lab.bot.portfolio_id, order.id)
    before = lab.order_count()
    lab.turn(120)
    lab.start(rules(("BELOW", 1), sell=signal("ABOVE", 1)))
    lab.turn()
    assert lab.order_count() == before and lab.shares() == 100


def test_an_order_blocked_by_its_owners_own_is_not_repeated_every_second(lab):
    lab.start(rules(("ABOVE", 1), take_profit=50, stop_loss=50, wait=1440))
    lab.turn()
    lab.send("BUY", 1, 99.95)  # now the best offer to buy, so selling would mean trading with yourself
    lab.start(rules(("BELOW", 1), sell=signal("ABOVE", 1)))
    before = lab.order_count()
    for _ in range(5):
        lab.turn()
    assert lab.order_count() == before + 1
    lab.turn(60)
    assert lab.order_count() == before + 2


def test_a_restart_changes_nothing(lab):
    lab.start(rules(("ABOVE", 1), take_profit=50, stop_loss=50, wait=10, most=1000))
    lab.turn()
    again = Exchange(lab.ex.sessions, lab.ex.clock)
    fresh = Strategies(again, ExchangeView(again, lab.bot.stock_id))
    assert fresh.runs == lab.strategies.runs
    lab.now_us += 9 * 60 * SECOND
    fresh.step()
    assert lab.shares() == 100  # it still remembers when it last bought
    lab.now_us += 60 * SECOND
    fresh.step()
    assert lab.shares() == 200
    lab.ex.books.clear()  # two copies of the exchange don't know about each other's orders


def test_it_stops_with_the_season(lab):
    lab.start(rules(("ABOVE", 1)))
    lab.turn()
    lab.finish_season()
    lab.turn()  # before the app has noticed the new season
    assert lab.strategies.runs
    lab.app.state.new_season()
    assert not lab.strategies.runs
    lab.bot = lab.bots[0]
    seen = lab.status()
    assert seen["season_ended"] and not seen["running"] and seen["rules"] and seen["orders"] == [] and seen["result"] is None
    lab.turn()
    assert lab.shares() == 0
    assert lab.start(rules(("ABOVE", 1)))["running"]
    lab.turn()
    assert lab.shares() == 100 and not lab.status()["season_ended"]


def test_an_old_portfolio_cannot_start_one(lab):
    old = lab.ex.portfolio_of(1, "Asha")
    lab.finish_season()
    with pytest.raises(ExchangeError, match="season has ended"):
        lab.strategies.start(old, Rules(**rules()))


def test_one_failing_strategy_does_not_stop_the_others(lab, monkeypatch, caplog):
    people = [lab.http, lab.client("ravi@example.com"), lab.client("dev@example.com")]
    for http in people:
        lab.start(rules(("ABOVE", 1)), http)
    broken = list(lab.strategies.runs)[1]
    place = lab.ex.place
    monkeypatch.setattr(lab.ex, "place", lambda portfolio, *a, **k: 1 / 0 if portfolio == broken else place(portfolio, *a, **k))
    lab.turn()
    assert sorted(lab.shares(http) for http in people) == [0, 100, 100]
    assert caplog.text.count("a user's strategy failed") == 1
    monkeypatch.undo()
    lab.turn()
    assert sorted(lab.shares(http) for http in people) == [0, 100, 100]  # it rests for a minute first
    lab.turn(60)
    assert [lab.shares(http) for http in people] == [100] * 3


def test_paused_trading(lab, caplog):
    lab.start(rules(("ABOVE", 1)))
    with lab.ex.sessions.begin() as db:
        db.scalar(select(Stock)).status = "HALTED"
    lab.turn()
    with lab.ex.sessions.begin() as db:
        db.scalar(select(Stock)).status = "OPEN"
    assert lab.shares() == 0 and "failed" not in caplog.text
    lab.turn(60)
    assert lab.shares() == 100


def test_the_reason_is_saved_with_the_order_or_not_at_all(lab, monkeypatch):
    lab.start(rules(("ABOVE", 1)))
    before = lab.order_count()
    monkeypatch.setattr("app.exchange.engine.StrategyOrder", lambda order_id, why: StrategyOrder(order_id=order_id, why=None))
    lab.turn()
    assert lab.order_count() == before and lab.shares() == 0 and lab.status()["orders"] == []


def test_orders_placed_by_hand_are_not_listed(lab):
    lab.send("BUY", 5)
    lab.start(rules(("ABOVE", 1)))
    lab.turn()
    assert [o["quantity"] for o in lab.status()["orders"]] == [100]
    with lab.ex.sessions() as db:
        assert len(db.scalars(select(StrategyOrder)).all()) == 1


def test_what_it_says_it_is_doing(lab):
    doing = lab.start(rules(("FALLS", 1, 10)))["doing"]
    assert doing == ["The price is ₹100.00.", "Compared with 10 minutes ago, it is up 0.00%.",
                     "It holds no shares, so it's waiting to buy."]
    lab.start(rules(("ABOVE", 1), most=100))
    lab.turn()
    assert lab.status()["doing"][-2:] == ["It holds 100 shares, down 0.12% on what it paid.",
                                          "It won't buy more until it has sold, because of your limit."]
    lab.start(rules(("ABOVE", 1)))
    assert lab.status()["doing"][-1] == "It can buy again in 5 minutes."
