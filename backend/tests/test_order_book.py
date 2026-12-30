import random
from dataclasses import replace

import pytest

from app.exchange.book import BUY, SELL, Fill, Level, Order, OrderBook

A, B, C, D = 1, 2, 3, 4


@pytest.fixture
def book():
    return OrderBook()


def test_an_order_waits_when_nobody_matches(book):
    placed = book.place(A, BUY, 10000, 10)
    assert (placed.sequence, placed.status, placed.remaining, placed.fills) == (1, "OPEN", 10, ())
    assert book.place(B, SELL, 10005, 10).status == "OPEN"
    assert (book.best(BUY), book.best(SELL)) == (10000, 10005)


@pytest.mark.parametrize("side,other", [(BUY, SELL), (SELL, BUY)])
def test_equal_prices_trade_in_full(book, side, other):
    book.place(A, side, 10000, 10)
    placed = book.place(B, other, 10000, 10)
    assert (placed.status, placed.remaining, placed.fills) == ("FILLED", 0, (Fill(1, 10000, 10),))
    assert not book.orders and book.best(BUY) is None and book.best(SELL) is None


def test_the_waiting_orders_price_is_used(book):
    book.place(A, SELL, 10000, 5)
    assert book.place(B, BUY, 10500, 5).fills == (Fill(1, 10000, 5),)
    book.place(A, BUY, 10000, 5)
    assert book.place(B, SELL, 9500, 5).fills == (Fill(3, 10000, 5),)


def test_best_price_first_then_first_come(book):
    book.place(A, SELL, 10010, 5)
    book.place(B, SELL, 10000, 5)
    book.place(C, SELL, 10000, 5)
    book.place(A, SELL, 10005, 5)
    assert [f.maker for f in book.place(D, BUY, 10010, 20).fills] == [2, 3, 4, 1]
    book.place(A, BUY, 9990, 5)
    book.place(B, BUY, 10000, 5)
    book.place(C, BUY, 10000, 5)
    assert [f.maker for f in book.place(D, SELL, 9990, 15).fills] == [7, 8, 6]


def test_the_rest_of_a_new_order_waits_at_its_own_price(book):
    book.place(A, SELL, 10000, 4)
    placed = book.place(B, BUY, 10005, 10)
    assert (placed.status, placed.remaining) == ("OPEN", 6)
    assert book.depth(BUY) == [Level(10005, 6, 1)] and book.depth(SELL) == []


def test_a_partly_filled_order_keeps_its_place(book):
    book.place(A, SELL, 10000, 10)
    book.place(B, SELL, 10000, 10)
    book.place(C, BUY, 10000, 4)
    assert book.place(C, BUY, 10000, 8).fills == (Fill(1, 10000, 6), Fill(2, 10000, 2))


def test_an_order_never_trades_past_its_limit(book):
    book.place(A, SELL, 10000, 5)
    book.place(A, SELL, 10005, 5)
    assert book.place(B, BUY, 10000, 10).remaining == 5
    assert book.best(SELL) == 10005


def test_nobody_trades_with_themselves(book):
    book.place(A, SELL, 10000, 5)
    book.place(B, SELL, 10005, 5)
    book.place(A, SELL, 10010, 5)
    placed = book.place(B, BUY, 10010, 20)
    # The trade with A stands, the rest is dropped, and B's waiting order is untouched.
    assert (placed.status, placed.remaining, placed.fills) == ("CANCELLED", 15, (Fill(1, 10000, 5),))
    assert book.best(BUY) is None and book.depth(SELL) == [Level(10005, 5, 1), Level(10010, 5, 1)]


def test_an_order_filled_before_reaching_your_own_is_filled(book):
    book.place(A, SELL, 10000, 5)
    book.place(B, SELL, 10000, 5)
    assert book.place(B, BUY, 10000, 5).status == "FILLED"


def test_a_market_order_takes_the_best_prices_and_never_waits(book):
    book.place(A, SELL, 10005, 5)
    book.place(A, SELL, 10000, 5)
    placed = book.place(B, BUY, None, 12)
    assert placed.fills == (Fill(2, 10000, 5), Fill(1, 10005, 5))
    assert (placed.status, placed.remaining, placed.stopped) == ("CANCELLED", 2, "EMPTY")
    assert not book.orders
    book.place(A, BUY, 9000, 5)
    assert book.place(B, SELL, None, 5).status == "FILLED"
    placed = book.place(B, SELL, None, 5)
    assert (placed.status, placed.fills, placed.stopped) == ("CANCELLED", (), "EMPTY")


def test_a_market_order_stays_within_its_budget(book):
    book.place(A, SELL, 10000, 5)
    book.place(A, SELL, 11000, 5)
    placed = book.place(B, BUY, None, 10, budget=71999)  # 5 at 10000 leaves 21999: one more, not two
    assert placed.fills == (Fill(1, 10000, 5), Fill(2, 11000, 1))
    assert (placed.status, placed.remaining, placed.stopped) == ("CANCELLED", 4, "CASH")
    assert book.depth(SELL) == [Level(11000, 4, 1)]
    assert book.place(B, BUY, None, 1, budget=0).stopped == "CASH"
    assert book.place(B, BUY, None, 4, budget=44000).status == "FILLED"


def test_cancel(book):
    for trader in (A, B, C):
        book.place(trader, BUY, 10000, 5)
    assert book.cancel(2) == Order(2, B, BUY, 10000, 5)
    assert book.cancel(2) is None and book.cancel(99) is None
    assert [f.maker for f in book.place(D, SELL, 10000, 10).fills] == [1, 3]
    assert book.cancel(1) is None  # already traded


def test_depth_adds_up_each_price_best_first(book):
    for price, quantity in [(9990, 1), (10000, 2), (9995, 3), (10000, 4)]:
        book.place(A, BUY, price, quantity)
    assert book.depth(BUY) == [Level(10000, 6, 2), Level(9995, 3, 1), Level(9990, 1, 1)]
    assert book.depth(BUY, 1) == [Level(10000, 6, 2)]


@pytest.mark.parametrize("side,price,quantity", [
    ("HOLD", 10000, 1), (BUY, 0, 1), (BUY, -5, 1), (BUY, 10001, 1), (BUY, 10000.0, 1),
    (BUY, 10000, 0), (BUY, 10000, -1), (BUY, 10000, 1.5), (BUY, 10000, True)])
def test_bad_orders_change_nothing(book, side, price, quantity):
    with pytest.raises(ValueError):
        book.place(A, side, price, quantity)
    assert not book.orders and book.last_sequence == 0


@pytest.mark.parametrize("waiting", [
    [Order(1, A, BUY, 10000, 5), Order(2, B, SELL, 10000, 5)],  # should have traded
    [Order(1, A, BUY, 10000, 5), Order(1, B, BUY, 10000, 5)],
    [Order(9, A, BUY, 10000, 5)],
    [Order(1, A, BUY, None, 5)],
    [Order(1, A, BUY, 10000, 0)]])
def test_a_damaged_book_is_not_rebuilt(waiting):
    with pytest.raises(ValueError):
        OrderBook(last_sequence=2, waiting=waiting)


class SlowBook:
    """The same rules written the most obvious way, to check the fast version against."""

    def __init__(self):
        self.waiting, self.sequence = [], 0

    def place(self, trader, side, price, quantity, budget=None):
        self.sequence += 1
        market = price is None
        if market:
            price = 10**9 if side == BUY else 0
        fills = []
        while quantity:
            if side == BUY:
                matches = sorted((o["price"], o["seq"]) for o in self.waiting if o["side"] == SELL and o["price"] <= price)
            else:
                matches = sorted((-o["price"], o["seq"]) for o in self.waiting if o["side"] == BUY and o["price"] >= price)
            if not matches and market:
                return "CANCELLED", quantity, fills
            if not matches:
                self.waiting.append(dict(seq=self.sequence, trader=trader, side=side, price=price, left=quantity))
                return "OPEN", quantity, fills
            maker = next(o for o in self.waiting if o["seq"] == matches[0][1])
            if maker["trader"] == trader:
                return "CANCELLED", quantity, fills
            traded = min(quantity, maker["left"])
            while budget is not None and sum(p * q for _, p, q in fills) + traded * maker["price"] > budget:
                traded -= 1
            if not traded:
                return "CANCELLED", quantity, fills
            fills.append((maker["seq"], maker["price"], traded))
            quantity -= traded
            maker["left"] -= traded
            self.waiting = [o for o in self.waiting if o["left"]]
        return "FILLED", 0, fills

    def cancel(self, sequence):
        found = any(o["seq"] == sequence for o in self.waiting)
        self.waiting = [o for o in self.waiting if o["seq"] != sequence]
        return found


@pytest.mark.parametrize("seed", range(20))
def test_random_trading_matches_the_slow_book(seed):
    rng = random.Random(seed)
    book, slow = OrderBook(), SlowBook()
    placed_total = traded_total = dropped_total = 0
    seen = set()
    for step in range(1000):
        if rng.random() < 0.25 and book.last_sequence:
            sequence = rng.randint(1, book.last_sequence)
            removed = book.cancel(sequence)
            assert bool(removed) == slow.cancel(sequence)
            dropped_total += removed.remaining if removed else 0
        else:
            order = (rng.randint(1, 6), rng.choice([BUY, SELL]), 10000 + 5 * rng.randint(-6, 6), rng.randint(1, 50))
            if rng.random() < 0.2:  # a market order, sometimes with a budget
                budget = rng.randint(0, 500000) if order[1] == BUY and rng.random() < 0.5 else None
                order = (*order[:2], None, order[3], budget)
            got = book.place(*order)
            assert (got.status, got.remaining, [(f.maker, f.price, f.quantity) for f in got.fills]) == slow.place(*order)
            seen.add((got.status, bool(got.fills)))
            placed_total += order[3]
            traded_total += sum(f.quantity for f in got.fills)
            dropped_total += got.remaining if got.status == "CANCELLED" else 0
        if step % 100 == 50:  # a restart must not change anything that follows
            saved = [replace(o) for o in book.orders.values()]
            rng.shuffle(saved)
            book = OrderBook(last_sequence=book.last_sequence, waiting=saved)

        assert {(o.sequence, o.trader, o.side, o.price, o.remaining) for o in book.orders.values()} == \
               {(o["seq"], o["trader"], o["side"], o["price"], o["left"]) for o in slow.waiting}
        bid, ask = book.best(BUY), book.best(SELL)
        assert bid is None or ask is None or bid < ask
        # Each trade uses up quantity from two orders; every share is traded, dropped or still waiting.
        waiting = sum(level.quantity for side in (BUY, SELL) for level in book.depth(side, 100))
        assert placed_total == 2 * traded_total + dropped_total + waiting
    assert seen == {("OPEN", False), ("OPEN", True), ("FILLED", True), ("CANCELLED", False), ("CANCELLED", True)}
