"""The order book for one stock: who is waiting to trade, and who trades with whom.

Limit orders only. It lives in memory and knows nothing about money, users or the database;
the code that calls it must check that a trader can afford an order before placing it.
Prices are whole paise.
"""
from bisect import insort
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass

BUY, SELL = "BUY", "SELL"


@dataclass(slots=True)
class Order:
    sequence: int  # the order in which the exchange accepted it; also its key in the book
    trader: int
    side: str
    price: int
    remaining: int


@dataclass(frozen=True, slots=True)
class Fill:
    """A trade between a new order and the waiting order `maker`, at the waiting order's price."""
    maker: int
    price: int
    quantity: int


@dataclass(frozen=True, slots=True)
class Placed:
    sequence: int
    status: str  # OPEN, FILLED or CANCELLED, as in ex_orders
    remaining: int  # not traded: still waiting if OPEN, dropped if CANCELLED
    fills: tuple[Fill, ...]


@dataclass(frozen=True, slots=True)
class Level:
    price: int
    quantity: int
    orders: int


class Queue:
    """All waiting orders on one side, best price first, then first come first served."""

    def __init__(self, side: str):
        self.sign = 1 if side == BUY else -1  # buyers offering more go first, sellers asking less
        self.ranks: list[int] = []  # sign * price, worst to best, so the best is cheap to remove
        # OrderedDict, not dict: taking the first item of a dict slows down as items are removed.
        self.levels: dict[int, OrderedDict[int, Order]] = {}

    def best(self) -> Order | None:
        return next(iter(self.levels[self.ranks[-1]].values())) if self.ranks else None

    def add(self, order: Order) -> None:
        rank = self.sign * order.price
        if rank not in self.levels:
            insort(self.ranks, rank)
            self.levels[rank] = OrderedDict()
        self.levels[rank][order.sequence] = order

    def remove(self, order: Order) -> None:
        rank = self.sign * order.price
        del self.levels[rank][order.sequence]
        if not self.levels[rank]:
            del self.levels[rank]
            self.ranks.remove(rank)


class OrderBook:
    def __init__(self, tick_size: int = 5, last_sequence: int = 0, waiting: Iterable[Order] = ()):
        """To rebuild a book after a restart, pass the open orders and the highest sequence ever used."""
        self.tick_size = tick_size
        self.last_sequence = last_sequence
        self.orders: dict[int, Order] = {}
        self.queues = {BUY: Queue(BUY), SELL: Queue(SELL)}
        for order in sorted(waiting, key=lambda o: o.sequence):
            self._check(order.side, order.price, order.remaining)
            if order.sequence > last_sequence or order.sequence in self.orders:
                raise ValueError(f"Order {order.sequence} has a repeated or future sequence")
            if self._match(order):
                raise ValueError(f"Order {order.sequence} should already have traded")
            self._wait(Order(order.sequence, order.trader, order.side, order.price, order.remaining))

    def place(self, trader: int, side: str, price: int, quantity: int) -> Placed:
        """Trade as much as possible at `price` or better, then wait in the book with the rest."""
        self._check(side, price, quantity)
        self.last_sequence += 1
        order = Order(self.last_sequence, trader, side, price, quantity)
        fills = []
        status = "OPEN"
        while order.remaining and (maker := self._match(order)):
            if maker.trader == trader:
                status = "CANCELLED"  # nobody may trade with themselves
                break
            traded = min(order.remaining, maker.remaining)
            fills.append(Fill(maker.sequence, maker.price, traded))
            order.remaining -= traded
            maker.remaining -= traded
            if not maker.remaining:
                self.cancel(maker.sequence)
        if not order.remaining:
            status = "FILLED"
        elif status == "OPEN":
            self._wait(order)
        return Placed(order.sequence, status, order.remaining, tuple(fills))

    def cancel(self, sequence: int) -> Order | None:
        """Take an order out of the book. None if it isn't waiting, for example because it just traded."""
        order = self.orders.pop(sequence, None)
        if order:
            self.queues[order.side].remove(order)
        return order

    def best(self, side: str) -> int | None:
        order = self.queues[side].best()
        return order.price if order else None

    def depth(self, side: str, levels: int = 5) -> list[Level]:
        """The best few prices with the total quantity waiting at each, as trading apps show it."""
        queue = self.queues[side]
        return [Level(rank * queue.sign, sum(o.remaining for o in queue.levels[rank].values()), len(queue.levels[rank]))
                for rank in reversed(queue.ranks[-levels:])]

    def _match(self, order: Order) -> Order | None:
        """The waiting order that `order` would trade with next, if their prices meet."""
        maker = self.queues[SELL if order.side == BUY else BUY].best()
        if maker and (maker.price <= order.price if order.side == BUY else maker.price >= order.price):
            return maker
        return None

    def _wait(self, order: Order) -> None:
        self.orders[order.sequence] = order
        self.queues[order.side].add(order)

    def _check(self, side: str, price: int, quantity: int) -> None:
        if side not in self.queues:
            raise ValueError("Side must be BUY or SELL")
        if type(price) is not int or price <= 0 or price % self.tick_size:
            raise ValueError(f"Price must be a positive multiple of {self.tick_size} paise")
        if type(quantity) is not int or quantity <= 0:
            raise ValueError("Quantity must be a whole number above zero")
