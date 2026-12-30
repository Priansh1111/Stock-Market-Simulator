import random

import pytest
from sqlalchemy import func, select

from app.broker import charges
from app.exchange.bots import BOT_SHARES, START_PRICE, load_makers, open_exchange
from app.exchange.book import BUY, SELL
from app.exchange.engine import Exchange, ExchangeError
from app.exchange.tables import Bot, ExchangeOrder, Position, Stock, Trader
from test_exchange_engine import World
from test_simulator import Sim


class App(Sim):
    """The whole app with the exchange open, where the test decides when the bot acts."""

    def __init__(self):
        super().__init__()
        self.ex = self.app.state.exchange
        self.bot, = self.app.state.makers
        self.now_us = 1_800_000_000 * 10**6
        self.ex.clock = lambda: self.now_us
        self.bot.step()

    def look(self, http=None):
        return (http or self.http).get("/api/exchange").json()

    def send(self, side, quantity, limit=None, http=None, **more):
        body = {"side": side, "quantity": quantity} | ({"limit_price": limit} if limit else {}) | more
        return (http or self.http).post("/api/exchange/orders", json=body)

    def prices(self):
        market = self.look()["market"]
        return [x["price"] for x in market["buyers"]], [x["price"] for x in market["sellers"]]

    def audit(self):
        world = World.__new__(World)
        world.ex, world.sessions, world.stock = self.ex, self.ex.sessions, self.bot.stock_id
        world.issued = {self.bot.portfolio_id: BOT_SHARES * START_PRICE}
        world.audit()

    def order_count(self):
        with self.ex.sessions() as db:
            return db.scalar(select(func.count()).select_from(ExchangeOrder))


@pytest.fixture
def app():
    a = App()
    yield a
    a.audit()


def test_a_new_user_sees_an_open_market(app):
    seen = app.look()
    market, account = seen["market"], seen["account"]
    assert (market["symbol"], market["price"], market["change"], market["volume"]) == ("DEMO", 100, 0, 0)
    assert [x["price"] for x in market["buyers"]] == [99.9, 99.8, 99.7, 99.6, 99.5]
    assert [x["price"] for x in market["sellers"]] == [100.1, 100.2, 100.3, 100.4, 100.5]
    assert [x["quantity"] for x in market["sellers"]] == [100, 200, 300, 400, 500]
    assert (account["cash"], account["shares"], account["orders"], account["avg_cost"]) == (100000, 0, [], None)
    assert app.http.get("/api/exchange/candles").json() == []


def test_buying_and_selling_from_the_bot(app):
    done = app.send("BUY", 150).json()
    assert (done["type"], done["status"], done["filled"], done["avg_price"]) == ("MARKET", "FILLED", 150, 100.13)
    value = 100 * 10010 + 50 * 10020
    seen = app.look()
    account, market = seen["account"], seen["market"]
    assert account["cash"] == (10**7 - value - charges(BUY, value)) / 100
    assert account["shares"] == account["free_shares"] == 150 and account["value"] == 150 * 100.2
    assert account["total_pnl"] == round((account["cash"] + account["value"]) - 100000, 2)
    assert (market["price"], market["volume"], market["high"], market["low"]) == (100.2, 150, 100.2, 100.1)
    assert [(t["price"], t["quantity"], t["side"]) for t in market["trades"]] == [(100.2, 50, "BUY"), (100.1, 100, "BUY")]
    assert app.send("SELL", 150).json()["status"] == "FILLED"
    assert app.look()["account"]["shares"] == 0


def test_the_bot_refills_and_its_price_follows_demand(app):
    app.send("BUY", 700)
    assert app.prices()[1] == [100.4, 100.5]
    app.bot.step()
    assert app.prices() == ([99.95, 99.85, 99.75, 99.65, 99.55], [100.15, 100.25, 100.35, 100.45, 100.55])
    assert app.look()["market"]["sellers"][0]["quantity"] == 100
    app.send("SELL", 700)
    app.bot.step()
    assert app.prices()[1][0] == 100.1  # back where it began
    assert app.look()["account"]["total_pnl"] < 0  # going round in circles only costs money


def test_the_bot_does_nothing_while_nothing_happens(app):
    before = app.order_count()
    for _ in range(3):
        app.bot.step()
    assert app.order_count() == before
    app.send("BUY", 1)
    app.bot.step()
    assert app.order_count() == before + 2  # the user's order and one top-up


def test_the_bot_trades_with_a_users_good_offer(app):
    app.send("BUY", 600)
    waiting = app.send("SELL", 200, 99.95).json()  # the bot still bids 99.90, but is about to bid 99.95
    assert waiting["status"] == "OPEN"
    app.bot.step()
    order = app.look()["account"]["orders"][0]
    assert (order["id"], order["filled"], order["avg_price"]) == (waiting["id"], 100, 99.95)
    trade = app.look()["market"]["trades"][0]
    assert (trade["quantity"], trade["side"]) == (100, "BUY")
    for _ in range(5):
        app.bot.step()
    assert app.look()["account"]["orders"][0]["status"] == "FILLED"
    # Offers that traded as soon as they were placed have been renewed too.
    with app.ex.sessions() as db:
        position = db.get(Position, (app.bot.portfolio_id, app.bot.stock_id))
        waiting = db.scalars(select(ExchangeOrder).where(
            ExchangeOrder.portfolio_id == app.bot.portfolio_id, ExchangeOrder.status == "OPEN")).all()
    offered = {}
    for o in waiting:
        offered[o.side, o.limit_price] = offered.get((o.side, o.limit_price), 0) + o.quantity - o.filled
    assert offered == app.bot.offers(position.quantity - position.starting_quantity)


def test_the_bot_copes_with_a_paused_stock_and_can_be_switched_off(app):
    with app.ex.sessions.begin() as db:
        db.scalar(select(Stock)).status = "HALTED"
    app.ex.version += 1
    app.bot.step()
    assert app.look()["market"]["open"] is False
    assert app.send("BUY", 1).status_code == 409
    with app.ex.sessions.begin() as db:
        db.scalar(select(Bot)).enabled = False
    assert load_makers(app.ex) == []


def test_opening_twice_changes_nothing(app):
    again = Exchange(app.ex.sessions)
    assert open_exchange(again) == app.bot.stock_id
    with app.ex.sessions() as db:
        assert db.scalar(select(func.count()).select_from(Trader).where(Trader.kind == "BOT")) == 1
        assert db.scalar(select(func.sum(Position.starting_quantity))) == BOT_SHARES
    before = app.order_count()
    load_makers(again)[0].step()  # after a restart its old offers are still good
    assert app.order_count() == before


def test_limit_orders_wait_and_can_be_cancelled(app):
    order = app.send("BUY", 10, 95).json()
    assert (order["status"], order["limit_price"], order["avg_price"]) == ("OPEN", 95, None)
    account = app.look()["account"]
    assert account["available_cash"] == (10**7 - 95000 - charges(BUY, 95000)) / 100 and account["cash"] == 100000
    other = app.client("ravi@example.com")
    assert app.look(other)["account"]["orders"] == []
    assert other.delete(f"/api/exchange/orders/{order['id']}").status_code == 404
    assert app.http.delete(f"/api/exchange/orders/{order['id']}").json()["status"] == "CANCELLED"
    assert app.look()["account"]["available_cash"] == 100000


def test_a_repeated_request_places_one_order(app):
    first, second = (app.send("BUY", 10, 95, client_key="abcdefgh").json() for _ in range(2))
    assert first["id"] == second["id"] and len(app.look()["account"]["orders"]) == 1


@pytest.mark.parametrize("body,status", [
    ({"quantity": 0}, 422), ({"quantity": 1.5}, 422), ({"side": "HOLD"}, 422), ({"limit_price": -1}, 422),
    ({"limit_price": 100.01}, 400), ({"quantity": 5000, "limit_price": 100}, 400), ({"side": "SELL"}, 400)])
def test_bad_orders(app, body, status):
    reply = app.http.post("/api/exchange/orders", json={"side": "BUY", "quantity": 1} | body)
    assert reply.status_code == status
    if status == 400:
        assert isinstance(reply.json()["detail"], str)


def test_preview_matches_what_happens(app):
    ask = lambda **q: app.http.get("/api/exchange/preview", params=q).json()
    guess = ask(side="BUY", quantity=250)
    cash = app.look()["account"]["cash"]
    app.send("BUY", 250)
    assert guess["quantity"] == 250 and guess["total"] == round(cash - app.look()["account"]["cash"], 2)
    assert ask(side="BUY", quantity=10, limit_price=95)["value"] == 950
    guess = ask(side="SELL", quantity=9000)
    assert (guess["quantity"], guess["short"]) == (1500, "EMPTY")  # all the buyers there are
    guess, cash = ask(side="BUY", quantity=9000), app.look()["account"]["cash"]
    done = app.send("BUY", 9000).json()
    assert (guess["short"], guess["quantity"]) == ("CASH", done["filled"])
    assert guess["total"] == round(cash - app.look()["account"]["cash"], 2) <= cash


def test_daily_figures_and_candles(app):
    app.send("BUY", 100)  # 100.10
    app.send("BUY", 1)  # 100.20, in the same minute
    app.now_us += 5 * 60 * 10**6
    app.send("SELL", 100)  # 99.90
    candles = app.http.get("/api/exchange/candles").json()
    assert [(c["open"], c["high"], c["low"], c["close"], c["volume"]) for c in candles] == \
        [(100.1, 100.2, 100.1, 100.2, 101), (99.9, 99.9, 99.9, 99.9, 100)]
    assert candles[1]["time"] - candles[0]["time"] == 300
    assert app.look()["market"]["change"] == -0.1  # against the starting price
    app.now_us += 24 * 3600 * 10**6 - 60 * 10**6
    app.bot.step()
    app.send("BUY", 1)  # 100.10; the first two trades are more than a day old now
    market = app.look()["market"]
    assert (market["volume"], market["change"]) == (101, -0.1)  # against 100.20


def test_the_live_feed(app):
    url = "ws://127.0.0.1/ws/exchange"
    with app.http.websocket_connect(url) as ws:
        first = ws.receive_json()
        assert first["market"]["trades"] == [] and first["account"]["cash"] == 100000
        app.send("BUY", 5, http=app.client("ravi@example.com"))
        news = ws.receive_json()  # sent only because something changed
        assert news["market"]["trades"][0]["quantity"] == 5 and news["account"]["shares"] == 0
    guest = app.client()
    with guest.websocket_connect(url) as ws:
        assert ws.receive()["code"] == 4401


def test_practice_mode_is_separate(app):
    app.send("BUY", 100)
    assert app.portfolio()["cash"] == 100000 and app.orders() == []
    app.http.post("/api/portfolio/reset", json={"starting_cash": 500})
    assert app.look()["account"]["shares"] == 100


def test_random_trading_with_the_bot_balances(app):
    rng = random.Random(3)
    people = [app.ex.portfolio_of(1, "Asha")] + [app.ex.add_trader(f"b{i}", 10**7) for i in range(3)]
    for step in range(200):
        try:
            app.ex.place(rng.choice(people), app.bot.stock_id, rng.choice([BUY, SELL]), rng.randint(1, 300),
                         rng.choice([None, 9900 + 5 * rng.randint(0, 40)]))
        except ExchangeError:
            pass
        if step % 3 == 0:
            app.bot.step()
            buyers, sellers = (app.ex.depth(app.bot.stock_id, side, 1) for side in (BUY, SELL))
            assert buyers and sellers and buyers[0].price < sellers[0].price
        if step % 20 == 0:
            app.audit()
