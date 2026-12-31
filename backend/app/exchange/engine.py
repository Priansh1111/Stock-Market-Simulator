"""The exchange: checks orders, matches them in the order book and saves the result.

The database is the record and the books in memory are a fast copy of its open orders. An order,
its trades and every balance change are saved together or not at all. If saving fails, the books
are thrown away and rebuilt from the database, so the two can't drift apart.

Only one running copy of the app may use the exchange, because each copy would have its own books.
"""
import threading
import time
from collections.abc import Collection
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, insert, select

from ..broker import charges, rupees
from ..config import DEFAULT_CASH_PAISE, IST
from .book import BUY, SELL, Level, Order, OrderBook
from .tables import IS_OPEN, Bot, ExchangeOrder, Portfolio, Position, Season, Stock, StrategyOrder, Trade, Trader

# Far above any real order, and low enough that price x quantity always fits in 64 bits.
MAX_PRICE = 10**9  # paise, Rs 1 crore
MAX_QUANTITY = 10**9
# Final standings use the average price of this last stretch, so one late order can't decide them.
# Much longer, and they would differ too much from the leaderboard people saw just before the end.
CLOSING_WINDOW = 5 * 60 * 1_000_000


def season_end(now: int) -> int:
    """The first midnight (Indian time) that starts a month and is at least a week away."""
    day = datetime.fromtimestamp(now // 1_000_000, IST) + timedelta(days=7)
    first = datetime(day.year + day.month // 12, day.month % 12 + 1, 1, tzinfo=IST)
    return int(first.timestamp()) * 1_000_000


class ExchangeError(Exception):
    """An order the exchange refuses. Always raised before anything has changed."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass
class Holder:
    """One trader's money and shares while an order is being settled."""
    portfolio: Portfolio
    position: Position
    pays_charges: bool

    def fee(self, side: str, value: int) -> int:
        return charges(side, value) if self.pays_charges else 0

    def spendable(self) -> int:
        """The largest total trade value that the free cash covers, charges included."""
        free = self.portfolio.cash - self.portfolio.reserved
        low, high = 0, free
        while low < high:
            middle = (low + high + 1) // 2
            low, high = (middle, high) if middle + self.fee(BUY, middle) <= free else (low, middle - 1)
        return low

    def held_for(self, order: ExchangeOrder) -> int:
        """Shares promised to an open sell, or the most cash an open buy can still need."""
        if order.status != "OPEN":
            return 0
        left = order.quantity - order.filled
        if order.side == SELL:
            return left
        cost = left * order.limit_price
        return cost + self.fee(BUY, order.value + cost) - order.fees

    def reserve(self, side: str, change: int) -> None:
        target = self.portfolio if side == BUY else self.position
        target.reserved += change

    def settle(self, order: ExchangeOrder, price: int, quantity: int) -> int:
        """Swap money and shares for one trade. Returns the charges for it."""
        value = price * quantity
        # Charging the difference in the order's total keeps the rounding of many small trades
        # from adding up to more than was reserved.
        fee = self.fee(order.side, order.value + value) - order.fees
        order.filled += quantity
        order.value += value
        order.fees += fee
        position = self.position
        if order.side == BUY:
            self.portfolio.cash -= value + fee
            position.quantity += quantity
            position.cost += value + fee
        else:
            cost = position.cost * quantity // position.quantity
            self.portfolio.cash += value - fee
            position.quantity -= quantity
            position.cost -= cost
            position.realized_pnl += value - fee - cost
        return fee


class Exchange:
    def __init__(self, sessions, clock=lambda: time.time_ns() // 1000):
        self.sessions = sessions
        self.clock = clock
        self.lock = threading.RLock()
        self.books: dict[int, OrderBook] = {}
        self.version = 0  # goes up with every change, so others can tell when to look again

    # --- setting up -------------------------------------------------------
    def add_stock(self, symbol: str, name: str) -> int:
        with self.sessions.begin() as db:
            stock = Stock(symbol=symbol, name=name)
            db.add(stock)
            db.flush()
            return stock.id

    def add_trader(self, name: str, cash: int, user_id: int | None = None,
                   shares: dict[int, tuple[int, int]] | None = None,
                   strategy: str | None = None, settings: dict | None = None) -> int:
        """Returns the portfolio id. Without a user it is a bot. `shares` maps a stock id to the
        (quantity, price) of newly issued shares; the price only matters for profit and loss."""
        now = self.clock()
        with self.sessions.begin() as db:
            trader = Trader(kind="BOT" if user_id is None else "USER", name=name, user_id=user_id, created_at=now)
            db.add(trader)
            db.flush()
            if strategy:
                db.add(Bot(trader_id=trader.id, strategy=strategy, settings=settings or {}))
            return self._open_portfolio(db, trader.id, cash, shares)

    def open_portfolio(self, trader_id: int, cash: int, shares: dict[int, tuple[int, int]] | None = None) -> int:
        """Bring an existing trader into the current season."""
        with self.sessions.begin() as db:
            return self._open_portfolio(db, trader_id, cash, shares)

    def _open_portfolio(self, db, trader_id: int, cash: int, shares: dict[int, tuple[int, int]] | None) -> int:
        portfolio = Portfolio(trader_id=trader_id, season_id=self.season(db).id, starting_cash=cash, cash=cash,
                              created_at=self.clock())
        db.add(portfolio)
        db.flush()
        for stock_id, (quantity, price) in (shares or {}).items():
            db.add(Position(portfolio_id=portfolio.id, stock_id=stock_id, starting_quantity=quantity,
                            quantity=quantity, cost=quantity * price))
        return portfolio.id

    def portfolio_of(self, user_id: int, name: str) -> int:
        """The user's portfolio this season, opened with the same cash for everyone on first use."""
        with self.lock:
            with self.sessions() as db:
                trader = db.scalar(select(Trader.id).where(Trader.user_id == user_id))
                found = db.scalar(select(Portfolio.id).where(
                    Portfolio.trader_id == trader, Portfolio.final_value.is_(None))) if trader else None
            if found:
                return found
            if trader:
                return self.open_portfolio(trader, DEFAULT_CASH_PAISE)
            return self.add_trader(name, DEFAULT_CASH_PAISE, user_id=user_id)

    # --- seasons ----------------------------------------------------------
    def season(self, db) -> Season:
        """The current season. The first one starts when it is first needed."""
        return db.scalar(select(Season).where(Season.status == "OPEN")) or self._start_season(db)

    def _start_season(self, db) -> Season:
        now = self.clock()
        season = Season(starts_at=now, ends_at=season_end(now), after_trade=db.scalar(select(func.max(Trade.id))) or 0)
        db.add(season)
        db.flush()
        return season

    def season_over(self) -> bool:
        with self.lock, self.sessions.begin() as db:
            return self.clock() >= self.season(db).ends_at

    def next_season(self) -> None:
        """End the current season: cancel what is still waiting, record what everyone has, and start
        the next one. Nobody has a portfolio in it until one is opened."""
        with self._saving() as db:
            season, now = self.season(db), self.clock()
            for order in db.scalars(select(ExchangeOrder).where(IS_OPEN)):
                order.status, order.reason, order.closed_at = "CANCELLED", "The season ended", now
            prices = {stock: self._closing_price(db, season, stock) for stock in db.scalars(select(Stock.id))}
            worth = {}
            for position in db.scalars(select(Position).join(Portfolio).where(Portfolio.season_id == season.id)):
                position.reserved = 0
                price = prices[position.stock_id]
                worth[position.portfolio_id] = worth.get(position.portfolio_id, 0) + (
                    position.cost if price is None else position.quantity * price)
            for portfolio in db.scalars(select(Portfolio).where(Portfolio.season_id == season.id)):
                portfolio.reserved = 0
                portfolio.final_value = portfolio.cash + worth.get(portfolio.id, 0)
            season.status, season.ended_at = "ENDED", now
            db.flush()
            self._start_season(db)
            self.books.clear()

    @staticmethod
    def _closing_price(db, season: Season, stock_id: int) -> int | None:
        """The average price per share just before trading stopped, or None if there were no trades."""
        trades = Trade.stock_id == stock_id, Trade.id > season.after_trade
        last = db.scalar(select(Trade.executed_at).where(*trades).order_by(Trade.id.desc()).limit(1))
        if last is None:
            return None
        value, quantity = db.execute(select(func.sum(Trade.price * Trade.quantity), func.sum(Trade.quantity)).where(
            *trades, Trade.executed_at > last - CLOSING_WINDOW)).one()
        return round(int(value) / int(quantity))

    def depth(self, stock_id: int, side: str, levels: int) -> list[Level]:
        with self.lock, self.sessions() as db:
            return self._book(db, db.get(Stock, stock_id)).depth(side, levels)

    def spendable(self, portfolio_id: int, stock_id: int) -> int:
        with self.lock, self.sessions() as db:
            return self._holders(db, stock_id, [portfolio_id])[portfolio_id].spendable()

    # --- orders -----------------------------------------------------------
    def place(self, portfolio_id: int, stock_id: int, side: str, quantity: int,
              limit_price: int | None = None, client_key: str | None = None, why: str | None = None) -> ExchangeOrder:
        """Place a limit order, or a market order if there is no limit price.

        Sending the same `client_key` again returns the first order instead of placing another.
        `why` marks it as the work of a user's strategy."""
        with self._saving() as db:
            stock = db.get(Stock, stock_id)
            if not stock:
                raise ExchangeError("Unknown stock", 404)
            me = self._holders(db, stock_id, [portfolio_id]).get(portfolio_id)
            if not me:
                raise ExchangeError("Unknown portfolio", 404)
            if client_key is not None and (earlier := db.scalar(select(ExchangeOrder).where(
                    ExchangeOrder.portfolio_id == portfolio_id, ExchangeOrder.client_key == client_key))):
                if (earlier.stock_id, earlier.side, earlier.quantity, earlier.limit_price) != \
                        (stock_id, side, quantity, limit_price):
                    raise ExchangeError("This request was already used for a different order", 409)
                return earlier
            if me.portfolio.final_value is not None:
                raise ExchangeError("That season has ended. Try again in the new one.", 409)
            if stock.status != "OPEN":
                raise ExchangeError(f"Trading in {stock.symbol} is paused", 409)
            book = self._book(db, stock)
            try:
                book.check(side, limit_price, quantity)
            except ValueError as error:
                raise ExchangeError(str(error)) from None
            if quantity > MAX_QUANTITY or (limit_price or 0) > MAX_PRICE:
                raise ExchangeError("That order is too large")

            budget = None
            if side == SELL:
                free = me.position.quantity - me.position.reserved
                if quantity > free:
                    raise ExchangeError(f"You have {free} {stock.symbol} shares available to sell")
            elif limit_price is None:
                budget = me.spendable()
            else:
                needed = limit_price * quantity
                needed += me.fee(BUY, needed)
                free = me.portfolio.cash - me.portfolio.reserved
                if needed > free:
                    raise ExchangeError(f"Not enough cash: this needs {rupees(needed)} "
                                        f"and you have {rupees(free)} available")

            # From here the order is accepted. Any failure undoes everything (see _saving).
            now = self.clock()
            placed = book.place(portfolio_id, side, limit_price, quantity, budget)
            order = ExchangeOrder(
                portfolio_id=portfolio_id, stock_id=stock_id, sequence=placed.sequence, side=side,
                type="MARKET" if limit_price is None else "LIMIT", limit_price=limit_price,
                quantity=quantity, filled=0, value=0, fees=0, status=placed.status, client_key=client_key,
                reason=self._reason(side, placed.stopped), created_at=now,
                closed_at=None if placed.status == "OPEN" else now)
            makers = {o.sequence: o for o in self._load(
                db, select(ExchangeOrder).where(ExchangeOrder.stock_id == stock_id),
                ExchangeOrder.sequence, [f.maker for f in placed.fills])}
            holders = self._holders(db, stock_id, {o.portfolio_id for o in makers.values()})
            trades = []
            for fill in placed.fills:
                maker = makers[fill.maker]
                if maker.status != "OPEN":
                    raise RuntimeError(f"The order book has order {maker.id}, which is already closed")
                them = holders[maker.portfolio_id]
                held = them.held_for(maker)
                fees = {maker.side: them.settle(maker, fill.price, fill.quantity),
                        side: me.settle(order, fill.price, fill.quantity)}
                if maker.filled == maker.quantity:
                    maker.status, maker.closed_at = "FILLED", now
                them.reserve(maker.side, them.held_for(maker) - held)
                ours = {maker.side: maker, side: order}
                trades.append((fill, ours[BUY], ours[SELL], fees))
            me.reserve(side, me.held_for(order))

            db.add(order)
            if trades:  # buyers may be getting their first shares of this stock
                db.add_all(h.position for h in (me, *holders.values()))
            db.flush()  # gives the order its id
            if why:
                db.add(StrategyOrder(order_id=order.id, why=why))
            if trades:
                last = db.scalar(select(func.max(Trade.sequence)).where(Trade.stock_id == stock_id)) or 0
                db.execute(insert(Trade), [
                    dict(stock_id=stock_id, sequence=last + i, buy_order_id=buy.id, sell_order_id=sell.id,
                         price=fill.price, quantity=fill.quantity, taker_side=side,
                         buy_fee=fees[BUY], sell_fee=fees[SELL], executed_at=now)
                    for i, (fill, buy, sell, fees) in enumerate(trades, 1)])
            return order

    def cancel(self, portfolio_id: int, order_id: int) -> ExchangeOrder:
        with self._saving() as db:
            order = db.get(ExchangeOrder, order_id)
            if not order or order.portfolio_id != portfolio_id:
                raise ExchangeError("Order not found", 404)
            if order.status != "OPEN":
                raise ExchangeError(f"Order is already {order.status.lower()}", 409)
            book = self._book(db, db.get(Stock, order.stock_id))
            me = self._holders(db, order.stock_id, [portfolio_id])[portfolio_id]
            me.reserve(order.side, -me.held_for(order))
            order.status, order.reason, order.closed_at = "CANCELLED", "Cancelled by you", self.clock()
            book.cancel(order.sequence)
            return order

    # --- helpers ----------------------------------------------------------
    @contextmanager
    def _saving(self):
        """One change at a time, saved in full or not at all."""
        with self.lock:
            try:
                # Without no_autoflush, a query could write half-settled balances.
                with self.sessions.begin() as db, db.no_autoflush:
                    yield db
                self.version += 1
            except ExchangeError:
                raise
            except BaseException:
                self.books.clear()  # they may be ahead of the database now
                raise

    def _book(self, db, stock: Stock) -> OrderBook:
        if stock.id not in self.books:
            last = db.scalar(select(func.max(ExchangeOrder.sequence)).where(ExchangeOrder.stock_id == stock.id))
            waiting = db.scalars(select(ExchangeOrder).where(
                ExchangeOrder.stock_id == stock.id, IS_OPEN))
            self.books[stock.id] = OrderBook(stock.tick_size, last or 0, [
                Order(o.sequence, o.portfolio_id, o.side, o.limit_price, o.quantity - o.filled) for o in waiting])
        return self.books[stock.id]

    def _holders(self, db, stock_id: int, portfolio_ids: Collection[int]) -> dict[int, Holder]:
        kinds = dict(self._load(db, select(Portfolio.id, Trader.kind).join(Trader), Portfolio.id, portfolio_ids, rows=True))
        portfolios = self._load(db, select(Portfolio), Portfolio.id, portfolio_ids)
        positions = {p.portfolio_id: p for p in self._load(
            db, select(Position).where(Position.stock_id == stock_id), Position.portfolio_id, portfolio_ids)}
        return {p.id: Holder(p, positions.get(p.id) or Position(
            portfolio_id=p.id, stock_id=stock_id, starting_quantity=0, quantity=0, reserved=0, cost=0, realized_pnl=0),
            kinds[p.id] == "USER") for p in portfolios}

    @staticmethod
    def _load(db, query, column, keys: Collection[int], rows: bool = False) -> list:
        """All rows whose `column` is in `keys`, in batches because databases limit query size."""
        keys, found = list(keys), []
        for start in range(0, len(keys), 1000):
            batch = query.where(column.in_(keys[start:start + 1000]))
            found += db.execute(batch).all() if rows else db.scalars(batch)
        return found

    @staticmethod
    def _reason(side: str, stopped: str | None) -> str | None:
        return {None: None, "SELF": "The rest would have traded with your own order",
                "CASH": "The rest cost more than your available cash",
                "EMPTY": "Nobody else was selling" if side == BUY else "Nobody else was buying"}[stopped]
