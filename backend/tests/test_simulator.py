from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app.auth import Auth
from app.broker import Broker, charges, rupees
from app.config import IST
from app.db import make_sessions
from app.main import create_app
from app.market import Candle, Market, Series


def at(day, hour, minute, second=0):
    return int(datetime(2026, 11, day, hour, minute, second, tzinfo=IST).timestamp())


# Tue 24 Nov closes at 100. Wed 25 Nov: 100 -> 104, dip to 90, rally to 120.
# Thu 26 Nov gaps up to 150.
BARS = [
    Candle(at(24, 15, 28), 9900, 10100, 9800, 10000, 500),
    Candle(at(25, 9, 15), 10000, 10500, 9900, 10400, 1000),
    Candle(at(25, 9, 17), 10400, 10400, 9000, 9200, 2000),
    Candle(at(25, 9, 19), 9200, 12000, 9100, 11800, 3000),
    Candle(at(26, 9, 15), 15000, 15500, 14900, 15200, 1000),
]
DAILY = [Candle(at(23, 0, 0), 9000, 9900, 8900, 9700, 9),
         Candle(at(24, 0, 0), 9700, 10100, 9600, 10000, 9),
         Candle(at(25, 0, 0), 10000, 12000, 9000, 11800, 9),
         Candle(at(26, 0, 0), 15000, 15500, 14900, 15200, 9)]


PASSWORD = "mango river 42 lamp"


class Sim:
    ai = None

    def __init__(self):
        self.now = at(25, 9, 15)
        self.market = Market(clock=lambda: self.now)
        self.market.load({"TCS": Series(BARS, DAILY), "NIFTY50": Series(BARS, DAILY)})
        sessions = make_sessions("sqlite://")
        self.broker = Broker(sessions, self.market)
        self.real_now = 1_800_000_000.0
        self.auth = Auth(sessions, secret="s" * 40, now=lambda: self.real_now)
        self.app = create_app(sessions, self.market, background=False, auth=self.auth, ai=self.ai)
        self.http = self.client("asha@example.com")

    def client(self, email=None):
        """A separate browser, logged in as a new user if an email is given."""
        http = TestClient(self.app, base_url="http://127.0.0.1")
        if email:
            r = http.post("/api/auth/register", json={"name": "Asha", "email": email, "password": PASSWORD})
            assert r.status_code == 201, r.text
        return http

    def order(self, side, qty, limit=None, symbol="TCS"):
        body = {"symbol": symbol, "side": side, "quantity": qty}
        if limit is not None:
            body |= {"type": "LIMIT", "limit_price": limit}
        return self.http.post("/api/orders", json=body)

    def tick(self, now):
        self.now = now
        return self.broker.match_open_orders()

    def portfolio(self):
        return self.http.get("/api/portfolio").json()

    def orders(self):
        return self.http.get("/api/orders").json()


@pytest.fixture
def sim():
    return Sim()


def test_nothing_after_the_clock_leaks(sim):
    sim.now = at(25, 9, 17)  # second candle has only just opened
    q = sim.http.get("/api/stocks/TCS").json()
    assert (q["price"], q["high"], q["low"], q["prev_close"]) == (104, 105, 99, 100)
    daily = sim.http.get("/api/stocks/TCS/candles?interval=1d").json()
    assert [c["close"] for c in daily] == [97, 100, 104]
    intraday = sim.http.get("/api/stocks/TCS/candles").json()
    assert intraday[-1]["low"] == 104 and intraday[-1]["volume"] == 0


def test_market_hours(sim):
    for now, expected in [(at(25, 9, 14, 59), False), (at(25, 9, 15), True),
                          (at(25, 15, 29, 59), True), (at(25, 15, 30), False),
                          (at(27, 11, 0), False)]:  # the 27th has no candles: a holiday
        sim.now = now
        assert sim.market.is_open() is expected, now


def test_buy_then_sell_balances_to_the_paisa(sim):
    assert sim.order("BUY", 10).json()["fill_price"] == 100
    cost = 100_000 + charges("BUY", 100_000)
    p = sim.portfolio()
    assert p["cash"] == (1_00_000_00 - cost) / 100
    sim.now = at(25, 9, 21)
    sold = sim.order("SELL", 4).json()
    assert sold["fill_price"] == 118
    p = sim.portfolio()
    assert p["holdings"][0]["quantity"] == 6
    assert p["total_pnl"] == pytest.approx(p["realized_pnl"] + p["unrealized_pnl"], abs=1e-6)
    sim.order("SELL", 6)
    p = sim.portfolio()
    assert p["holdings"] == [] and p["invested"] == 0
    assert p["total_pnl"] == pytest.approx(p["realized_pnl"], abs=1e-6)


def test_limit_buy_waits_then_fills_at_limit(sim):
    assert sim.order("BUY", 10, 95).json()["status"] == "OPEN"
    assert sim.portfolio()["available_cash"] < 99_100
    assert sim.tick(at(25, 9, 17)) == 0
    assert sim.tick(at(25, 9, 19)) == 1
    assert sim.orders()[0]["fill_price"] == 95


def test_limit_ignores_prices_from_before_the_order(sim):
    sim.now = at(25, 9, 18, 50)  # the 90 low has already happened, price is about 91.2
    assert sim.order("BUY", 1, 90.5).json()["status"] == "OPEN"
    assert sim.tick(at(25, 9, 21)) == 0


def test_limit_sell_fills_while_server_was_off_at_gap_price(sim):
    sim.order("BUY", 5)
    assert sim.order("SELL", 5, 130).json()["status"] == "OPEN"
    assert sim.tick(at(26, 12, 0)) == 1
    o = sim.orders()[0]
    assert (o["fill_price"], o["filled_at"]) == (150, at(26, 9, 15))


def test_market_order_queues_overnight(sim):
    sim.now = at(25, 18, 0)
    assert sim.order("BUY", 1).json()["status"] == "OPEN"
    assert sim.tick(at(25, 22, 0)) == 0
    assert sim.tick(at(26, 9, 15)) == 1
    assert sim.orders()[0]["fill_price"] == 150


def test_overnight_gap_beyond_cash_is_rejected(sim):
    sim.now = at(25, 18, 0)
    assert sim.order("BUY", 800).json()["status"] == "OPEN"  # about Rs 94,500 at 118
    assert sim.tick(at(26, 9, 15)) == 0
    assert sim.orders()[0]["status"] == "REJECTED"
    assert sim.portfolio()["available_cash"] == 100_000


def test_cannot_overspend_or_oversell(sim):
    assert sim.order("BUY", 1000).status_code == 400  # exact value, no room for charges
    assert sim.order("BUY", 900, 95).status_code == 201
    assert sim.order("BUY", 200, 95).status_code == 400  # cash is already set aside
    assert sim.order("SELL", 1).status_code == 400
    sim.order("BUY", 5)
    assert sim.order("SELL", 5, 200).status_code == 201
    assert sim.order("SELL", 1).status_code == 400


def test_cancel_releases_cash(sim):
    oid = sim.order("BUY", 10, 95).json()["id"]
    assert sim.http.delete(f"/api/orders/{oid}").json()["status"] == "CANCELLED"
    assert sim.portfolio()["available_cash"] == 100_000
    assert sim.http.delete(f"/api/orders/{oid}").status_code == 409


def test_reset_with_any_amount(sim):
    sim.order("BUY", 10, 95)
    assert sim.http.post("/api/portfolio/reset", json={"starting_cash": 250.5}).json()["cash"] == 250.5
    assert sim.orders() == []
    assert sim.tick(at(25, 9, 19)) == 0
    for bad in (0, -5, 1.234):
        assert sim.http.post("/api/portfolio/reset", json={"starting_cash": bad}).status_code == 422


def test_bad_orders(sim):
    assert sim.order("BUY", 0).status_code == 422
    assert sim.order("BUY", 1, symbol="NOPE").status_code == 404
    assert sim.order("BUY", 1, symbol="NIFTY50").status_code == 400
    r = sim.http.post("/api/orders", json={"symbol": "TCS", "side": "BUY", "type": "LIMIT", "quantity": 1})
    assert r.status_code == 422


def test_websocket_sends_quotes(sim):
    with sim.http.websocket_connect("ws://127.0.0.1/ws/quotes") as ws:
        msg = ws.receive_json()
    assert msg["status"]["open"] and msg["quotes"][-1]["symbol"] == "TCS"


def test_indian_number_format():
    assert [rupees(p) for p in (5, 99_900, 1_00_000_00, 12345678900)] == [
        "₹0.05", "₹999.00", "₹1,00,000.00", "₹12,34,56,789.00"]


def test_preview_matches_the_real_fill(sim):
    params = {"symbol": "TCS", "side": "BUY", "quantity": 10}
    seen = sim.http.get("/api/orders/preview", params=params).json()
    order = sim.order("BUY", 10).json()
    assert (seen["price"], seen["charges"]) == (order["fill_price"], order["charges"])
    assert sim.portfolio()["cash"] == pytest.approx(100_000 - seen["total"])
    limit = sim.http.get("/api/orders/preview", params=params | {"limit_price": 95}).json()
    assert limit["value"] == 950


def test_frontend_is_served_without_hiding_the_api(sim):
    assert "Stock Market Simulator" in sim.http.get("/").text
    assert sim.http.get("/api/market/status").json()["replay_ts"] == sim.now
    assert sim.http.get("/api/nope").status_code == 404
