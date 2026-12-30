import random
import threading
from itertools import count

import pytest
from sqlalchemy import func, select, text

from app.broker import charges
from app.db import User, make_sessions
from app.exchange.book import BUY, SELL
from app.exchange.engine import Exchange, ExchangeError
from app.exchange.tables import ExchangeOrder, Portfolio, Position, Stock, Trade, Trader

RUPEE = 100


class World:
    """An exchange with one stock at Rs 100. Bots pay no charges, users do."""

    def __init__(self, url="sqlite://"):
        self.sessions = make_sessions(url)
        self.restart()
        self.stock = self.ex.add_stock("DEMO", "Demo Industries")
        self.issued = {}
        self.users = 0

    def restart(self):
        ticks = count(1)
        self.ex = Exchange(self.sessions, clock=lambda: next(ticks))

    def bot(self, shares=0, cash=0):
        portfolio = self.ex.add_trader("Bot", cash, shares={self.stock: (shares, 10000)} if shares else None)
        self.issued[portfolio] = shares * 10000
        return portfolio

    def user(self, cash):
        self.users += 1
        with self.sessions.begin() as db:
            user = User(email=f"{self.users}@example.com", name="U", password_hash="x", created_at=1)
            db.add(user)
            db.flush()
            user_id = user.id
        return self.ex.add_trader("U", cash, user_id=user_id)

    def buy(self, who, quantity, price=None, **more):
        return self.ex.place(who, self.stock, BUY, quantity, price, **more)

    def sell(self, who, quantity, price=None, **more):
        return self.ex.place(who, self.stock, SELL, quantity, price, **more)

    def money(self, who):
        with self.sessions() as db:
            p = db.get(Portfolio, who)
            return p.cash, p.reserved

    def shares(self, who):
        with self.sessions() as db:
            p = db.get(Position, (who, self.stock))
            return (p.quantity, p.reserved) if p else (0, 0)

    def trades(self):
        with self.sessions() as db:
            return list(db.scalars(select(Trade).order_by(Trade.sequence)))

    def audit(self):
        """Work out every balance again from the starting amounts and the trades alone."""
        with self.sessions() as db:
            orders = {o.id: o for o in db.scalars(select(ExchangeOrder))}
            trades = list(db.scalars(select(Trade).order_by(Trade.sequence)))
            is_user = dict(db.execute(select(Portfolio.id, Trader.kind == "USER").join(Trader)).all())
            portfolios = list(db.scalars(select(Portfolio)))
            positions = {p.portfolio_id: p for p in db.scalars(select(Position))}
        cash = {p.id: p.starting_cash for p in portfolios}
        shares = {p.id: positions[p.id].starting_quantity if p.id in positions else 0 for p in portfolios}
        filled, value, fees = ({i: 0 for i in orders} for _ in range(3))
        assert [t.sequence for t in trades] == list(range(1, len(trades) + 1))
        for t in trades:
            total = t.price * t.quantity
            buy, sell = orders[t.buy_order_id], orders[t.sell_order_id]
            assert (buy.side, sell.side) == (BUY, SELL) and buy.portfolio_id != sell.portfolio_id
            assert buy.limit_price is None or t.price <= buy.limit_price
            assert sell.limit_price is None or t.price >= sell.limit_price
            cash[buy.portfolio_id] -= total + t.buy_fee
            cash[sell.portfolio_id] += total - t.sell_fee
            shares[buy.portfolio_id] += t.quantity
            shares[sell.portfolio_id] -= t.quantity
            for order, fee in ((buy, t.buy_fee), (sell, t.sell_fee)):
                filled[order.id] += t.quantity
                value[order.id] += total
                fees[order.id] += fee
        held_cash, held_shares = ({p.id: 0 for p in portfolios} for _ in range(2))
        for o in orders.values():
            fee = (lambda v: charges(o.side, v)) if is_user[o.portfolio_id] else (lambda v: 0)
            assert (o.filled, o.value, o.fees) == (filled[o.id], value[o.id], fees[o.id])
            assert o.fees == fee(o.value)  # the same however many pieces it filled in
            if o.status == "OPEN" and o.side == BUY:
                rest = (o.quantity - o.filled) * o.limit_price
                held_cash[o.portfolio_id] += rest + fee(o.value + rest) - o.fees
            elif o.status == "OPEN":
                held_shares[o.portfolio_id] += o.quantity - o.filled
        for p in portfolios:
            position = positions.get(p.id)
            assert (p.cash, p.reserved) == (cash[p.id], held_cash[p.id])
            assert ((position.quantity, position.reserved) if position else (0, 0)) == (shares[p.id], held_shares[p.id])
            if position:
                assert p.cash == p.starting_cash + self.issued.get(p.id, 0) + position.realized_pnl - position.cost
                assert position.quantity or not position.cost
        # Nothing is created or lost: charges are the only money that leaves.
        assert sum(p.cash for p in portfolios) + sum(fees.values()) == sum(p.starting_cash for p in portfolios)
        assert sum(shares.values()) == sum(p.starting_quantity for p in positions.values())
        book = self.ex.books.get(self.stock)
        if book:
            assert {(o.sequence, o.trader, o.side, o.price, o.remaining) for o in book.orders.values()} == \
                   {(o.sequence, o.portfolio_id, o.side, o.limit_price, o.quantity - o.filled)
                    for o in orders.values() if o.status == "OPEN"}


@pytest.fixture
def world():
    w = World()
    yield w
    w.audit()


def refused(message, status, call, *args, **kwargs):
    with pytest.raises(ExchangeError, match=message) as error:
        call(*args, **kwargs)
    assert error.value.status == status


def test_a_waiting_buy_holds_cash_and_cancelling_returns_it(world):
    user = world.user(1000 * RUPEE + charges(BUY, 1000 * RUPEE))
    order = world.buy(user, 10, 10000)
    assert order.status == "OPEN" and order.id
    cash, held = world.money(user)
    assert cash == held  # every last paisa is promised
    refused("Not enough cash: this needs ₹1.00 and you have ₹0.00", 400, world.buy, user, 1, 100)
    done = world.ex.cancel(user, order.id)
    assert (done.status, done.reason, world.money(user)) == ("CANCELLED", "Cancelled by you", (cash, 0))


def test_a_trade_moves_cash_and_shares(world):
    bot, user = world.bot(shares=100), world.user(5000 * RUPEE)
    world.sell(bot, 40, 10000)
    assert world.shares(bot) == (100, 40)
    order = world.buy(user, 10, 10500)  # offered Rs 105, pays the waiting Rs 100
    fee = charges(BUY, 100000)
    assert (order.status, order.filled, order.value, order.fees) == ("FILLED", 10, 100000, fee)
    assert world.money(user) == (500000 - 100000 - fee, 0) and world.shares(user) == (10, 0)
    assert world.money(bot) == (100000, 0) and world.shares(bot) == (90, 30)
    trade, = world.trades()
    assert (trade.price, trade.quantity, trade.taker_side, trade.buy_fee, trade.sell_fee) == (10000, 10, BUY, fee, 0)


def test_profit_and_loss_includes_charges(world):
    bot, user = world.bot(shares=10, cash=10000 * RUPEE), world.user(5000 * RUPEE)
    world.sell(bot, 10, 10000)
    world.buy(user, 10)
    world.buy(bot, 4, 12000)
    world.sell(user, 4)
    with world.sessions() as db:
        position = db.get(Position, (user, world.stock))
        paid = 100000 + charges(BUY, 100000)
        assert position.cost == paid - paid * 4 // 10
        assert position.realized_pnl == 48000 - charges(SELL, 48000) - paid * 4 // 10


def test_a_waiting_buy_filled_in_many_pieces_never_needs_more_than_it_held(world):
    user = world.user(300 * 335 + charges(BUY, 300 * 335))  # exactly enough
    world.buy(user, 300, 335)
    bot = world.bot(shares=300)
    for _ in range(300):
        world.sell(bot, 1)
    assert world.money(user) == (0, 0) and world.shares(user) == (300, 0)


def test_shares_cannot_be_sold_twice(world):
    bot = world.bot(shares=10)
    world.sell(bot, 6, 10000)
    refused("You have 4 DEMO shares available to sell", 400, world.sell, bot, 5, 10000)
    refused("You have 4 DEMO shares available to sell", 400, world.sell, bot, 5)
    refused("You have 0 DEMO shares", 400, world.sell, world.user(100), 1)


def test_a_market_buy_stops_when_the_cash_runs_out(world):
    bot = world.bot(shares=100)
    world.sell(bot, 5, 10000)
    world.sell(bot, 50, 11000)
    user = world.user(1000 * RUPEE)
    order = world.buy(user, 20)
    assert (order.type, order.status, order.filled) == ("MARKET", "CANCELLED", 9)  # 5 x 100 + 4 x 110 = 940
    assert order.reason == "The rest cost more than your available cash"
    assert world.money(user) == (100000 - 94000 - charges(BUY, 94000), 0)


def test_charges_count_when_a_market_buy_runs_out(world):
    world.sell(world.bot(shares=10), 10, 10000)
    assert world.buy(world.user(100000), 10).filled == 9  # the shares fit, their charges don't
    assert world.buy(world.bot(cash=10000), 1).filled == 1  # bots pay none


def test_a_market_buy_leaves_cash_held_for_other_orders(world):
    world.sell(world.bot(shares=10), 10, 10000)
    buyer = world.bot(cash=1000 * RUPEE)
    world.buy(buyer, 5, 9000)
    assert world.buy(buyer, 10).filled == 5
    assert world.money(buyer) == (50000, 45000)


def test_a_market_order_with_nobody_to_trade_with(world):
    bot, user = world.bot(shares=10), world.user(5000 * RUPEE)
    order = world.buy(user, 5)
    assert (order.status, order.filled, order.reason) == ("CANCELLED", 0, "Nobody else was selling")
    world.buy(user, 5, 10000)
    order = world.sell(bot, 10)
    assert (order.status, order.filled, order.reason) == ("CANCELLED", 5, "Nobody else was buying")
    assert world.shares(bot) == (5, 0)


def test_nobody_trades_with_themselves(world):
    bot = world.bot(shares=10, cash=5000 * RUPEE)
    world.sell(bot, 5, 10000)
    order = world.buy(bot, 5, 10000)
    assert (order.status, order.reason) == ("CANCELLED", "The rest would have traded with your own order")
    assert world.money(bot) == (500000, 0) and world.shares(bot) == (10, 5)


def test_a_retry_does_not_place_the_order_twice(world):
    user = world.user(5000 * RUPEE)
    first = world.buy(user, 5, 10000, client_key="k")
    world.restart()
    again = world.buy(user, 5, 10000, client_key="k")
    assert again.id == first.id and world.money(user)[1] == 50000 + charges(BUY, 50000)
    refused("already used", 409, world.buy, user, 6, 10000, client_key="k")
    assert world.buy(world.user(5000 * RUPEE), 6, 10000, client_key="k").id != first.id


def test_orders_can_only_be_cancelled_once_and_by_their_owner(world):
    user, other = world.user(5000 * RUPEE), world.user(5000 * RUPEE)
    order = world.buy(user, 5, 10000)
    refused("not found", 404, world.ex.cancel, other, order.id)
    refused("not found", 404, world.ex.cancel, user, 999)
    world.ex.cancel(user, order.id)
    refused("already cancelled", 409, world.ex.cancel, user, order.id)
    world.buy(user, 1, 10000)
    filled = world.sell(world.bot(shares=1), 1)
    refused("already filled", 409, world.ex.cancel, filled.portfolio_id, filled.id)


@pytest.mark.parametrize("side,quantity,price", [
    ("HOLD", 1, 10000), (BUY, 0, 10000), (BUY, -1, None), (BUY, 1.5, 10000), (BUY, 1, 0), (BUY, 1, 10001),
    (BUY, 10**30, None), (BUY, 1, 5 * 10**29), (SELL, 1, 5 * 10**29)])
def test_bad_orders_are_refused(world, side, quantity, price):
    bot = world.bot(shares=10, cash=10**12)
    with pytest.raises(ExchangeError):
        world.ex.place(bot, world.stock, side, quantity, price)
    refused("Unknown stock", 404, world.ex.place, bot, 99, BUY, 1)
    refused("Unknown portfolio", 404, world.ex.place, 99, world.stock, BUY, 1)
    with world.sessions() as db:
        assert not db.scalar(select(func.count()).select_from(ExchangeOrder))


def test_a_halted_stock_only_allows_cancelling(world):
    bot = world.bot(cash=5000 * RUPEE)
    order = world.buy(bot, 5, 10000)
    with world.sessions.begin() as db:
        db.get(Stock, world.stock).status = "HALTED"
    refused("paused", 409, world.buy, bot, 1, 10000)
    assert world.ex.cancel(bot, order.id).status == "CANCELLED"


BROKEN = "CREATE TRIGGER broken BEFORE {} BEGIN SELECT RAISE(ABORT, 'disk full'); END"


@pytest.mark.parametrize("point", ["INSERT ON ex_trades", "INSERT ON ex_orders", "UPDATE ON ex_positions"])
def test_a_failed_save_undoes_everything(world, point):
    bot, user = world.bot(shares=10), world.user(5000 * RUPEE)
    waiting = world.sell(bot, 10, 10000)
    with world.sessions.begin() as db:
        db.execute(text(BROKEN.format(point)))
    before = world.money(user), world.shares(user), world.money(bot), world.shares(bot)
    with pytest.raises(Exception, match="disk full"):
        world.buy(user, 5)
    if "positions" in point:
        with pytest.raises(Exception, match="disk full"):
            world.ex.cancel(bot, waiting.id)
    assert before == (world.money(user), world.shares(user), world.money(bot), world.shares(bot))
    world.audit()
    with world.sessions.begin() as db:
        db.execute(text("DROP TRIGGER broken"))
    assert world.buy(user, 5).status == "FILLED"


@pytest.mark.parametrize("seed", range(6))
def test_random_trading_always_balances(seed, world):
    rng = random.Random(seed)
    people = [world.bot(shares=2000, cash=10**7), world.bot(shares=500), world.bot(cash=10**6),
              world.user(10**6), world.user(123457), world.user(5000)]
    seen = set()
    for step in range(250):
        who, roll = rng.choice(people), rng.random()
        if roll < 0.02:
            world.restart()
        failing = roll > 0.97
        if failing:
            with world.sessions.begin() as db:
                db.execute(text(BROKEN.format("INSERT ON ex_trades")))
        try:
            if 0.02 <= roll < 0.2:
                with world.sessions() as db:
                    mine = list(db.scalars(select(ExchangeOrder.id).where(
                        ExchangeOrder.portfolio_id == who, ExchangeOrder.status == "OPEN")))
                if mine:
                    world.ex.cancel(who, rng.choice(mine))
            else:
                price = None if rng.random() < 0.25 else 10000 + 5 * rng.randint(-10, 10)
                order = world.ex.place(who, world.stock, rng.choice([BUY, SELL]), rng.randint(1, 40), price)
                seen.add((order.type, order.status, order.filled > 0))
        except ExchangeError:
            pass
        except Exception as error:
            assert failing and "disk full" in str(error)
        if failing:
            with world.sessions.begin() as db:
                db.execute(text("DROP TRIGGER broken"))
        if step % 5 == 0:
            world.audit()
    assert {("LIMIT", "OPEN", True), ("LIMIT", "FILLED", True), ("MARKET", "FILLED", True)} <= seen


def test_many_orders_at_once(tmp_path):
    """Real threads and a real file, as when several users press Buy together."""
    world = World(f"sqlite:///{tmp_path / 'exchange.db'}")
    people = [world.bot(shares=500, cash=10**7) for _ in range(3)] + [world.user(10**6) for _ in range(3)]
    errors = []

    def trade(who):
        rng = random.Random(who)
        for _ in range(40):
            try:
                order = world.ex.place(who, world.stock, rng.choice([BUY, SELL]), rng.randint(1, 20),
                                       rng.choice([None, 9995, 10000, 10005]))
                if order.status == "OPEN" and rng.random() < 0.3:
                    world.ex.cancel(who, order.id)
            except ExchangeError:
                pass
            except Exception as error:
                errors.append(error)

    threads = [threading.Thread(target=trade, args=(who,)) for who in people]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors and world.trades()
    world.audit()
