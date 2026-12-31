"""What the exchange page shows. Reads only; amounts are in rupees and times in seconds."""
from bisect import bisect_right
from dataclasses import dataclass

from sqlalchemy import select

from ..broker import charges
from .book import BUY, SELL
from .bots import START_PRICE
from .engine import Exchange
from .tables import ExchangeOrder, Portfolio, Position, Season, Stock, Trade

SECOND = 1_000_000
MINUTE = 60 * SECOND
DAY = 24 * 60 * MINUTE


@dataclass(slots=True)
class Candle:
    open: int
    high: int
    low: int
    close: int
    volume: int


@dataclass
class Prices:
    """The last price in each minute that had trades, oldest first."""
    ends: list[int]  # when each minute was over
    closes: list[int]
    before: int  # the price before all of them

    def at(self, time: int) -> int:
        i = bisect_right(self.ends, time)
        return self.closes[i - 1] if i else self.before


class History:
    """The season's trades in the past day, as one candle per minute. Each look only reads trades made since the
    last one, so it stays quick however many there are."""

    def __init__(self, stock_id: int, season_id: int | None = None, start: int = 0):
        self.stock_id, self.season_id = stock_id, season_id
        self.start = start  # sequence of the last trade before the season, which begins at START_PRICE
        self.minutes: dict[int, Candle] = {}  # oldest first
        self.last = None  # sequence of the newest trade included
        self.before = START_PRICE  # the last price before the oldest candle

    def catch_up(self, db, now: int) -> None:
        trades = select(Trade.sequence, Trade.price, Trade.quantity, Trade.executed_at).where(
            Trade.stock_id == self.stock_id).order_by(Trade.sequence)
        if self.last is None:
            older = db.execute(select(Trade.sequence, Trade.price).where(
                Trade.stock_id == self.stock_id, Trade.executed_at < now - DAY)
                .order_by(Trade.executed_at.desc(), Trade.sequence.desc()).limit(1)).first()
            self.last, self.before = older if older and older.sequence > self.start else (self.start, START_PRICE)
        for sequence, price, quantity, at in db.execute(trades.where(Trade.sequence > self.last)):
            minute = at - at % MINUTE
            if candle := self.minutes.get(minute):
                candle.high, candle.low = max(candle.high, price), min(candle.low, price)
                candle.close = price
                candle.volume += quantity
            else:
                self.minutes[minute] = Candle(price, price, price, price, quantity)
            self.last = sequence
        while self.minutes and (oldest := next(iter(self.minutes))) < now - DAY:
            self.before = self.minutes.pop(oldest).close


class ExchangeView:
    def __init__(self, exchange: Exchange, stock_id: int):
        self.exchange, self.stock_id = exchange, stock_id
        self.cached = (None, None)
        self.history = History(stock_id)

    def _season(self, db) -> Season:
        season = self.exchange.season(db)
        if self.history.season_id != season.id:
            start = db.scalar(select(Trade.sequence).where(Trade.stock_id == self.stock_id, Trade.id <= season.after_trade)
                              .order_by(Trade.id.desc()).limit(1)) if season.after_trade else 0
            self.history = History(self.stock_id, season.id, start or 0)
        return season

    def prices(self) -> Prices:
        """This season's prices over the past day, for the strategies."""
        with self.exchange.lock, self.exchange.sessions() as db:
            self._season(db)
            self.history.catch_up(db, self.exchange.clock())
            minutes = self.history.minutes
            return Prices([at + MINUTE for at in minutes], [c.close for c in minutes.values()], self.history.before)

    def everything(self, portfolio_id: int) -> dict:
        with self.exchange.lock:  # so the book, trades and balances are from the same moment
            market = self.market()
            return {"market": market, "account": self.account(portfolio_id, round(market["price"] * 100))}

    def market(self) -> dict:
        """The same for everyone, so it is worked out once per change."""
        now = self.exchange.clock()
        key = (self.exchange.version, now // MINUTE)
        if self.cached[0] == key:
            return self.cached[1]
        with self.exchange.sessions() as db:
            stock = db.get(Stock, self.stock_id)
            season = self._season(db)
            latest = db.scalars(select(Trade).where(Trade.stock_id == self.stock_id, Trade.sequence > self.history.start)
                                .order_by(Trade.sequence.desc()).limit(20)).all()
            self.history.catch_up(db, now)
        candles, base = self.history.minutes.values(), self.history.before
        price = latest[0].price if latest else START_PRICE
        view = {
            "symbol": stock.symbol, "name": stock.name, "open": stock.status == "OPEN",
            "season": {"number": season.id, "ends_at": season.ends_at // SECOND},
            "tick": stock.tick_size / 100, "price": price / 100,
            "change": (price - base) / 100, "change_pct": round((price - base) * 100 / base, 2),
            "high": max(c.high for c in candles) / 100 if candles else None,
            "low": min(c.low for c in candles) / 100 if candles else None, "volume": sum(c.volume for c in candles),
            "buyers": self._levels(BUY), "sellers": self._levels(SELL),
            "trades": [{"id": t.sequence, "price": t.price / 100, "quantity": t.quantity, "side": t.taker_side,
                        "time": t.executed_at // SECOND} for t in latest],
        }
        self.cached = key, view
        return view

    def _levels(self, side: str) -> list[dict]:
        return [{"price": level.price / 100, "quantity": level.quantity}
                for level in self.exchange.depth(self.stock_id, side, 5)]

    def account(self, portfolio_id: int, price: int) -> dict:
        with self.exchange.sessions() as db:
            portfolio = db.get(Portfolio, portfolio_id)
            position = db.get(Position, (portfolio_id, self.stock_id))
            orders = db.scalars(select(ExchangeOrder).where(ExchangeOrder.portfolio_id == portfolio_id)
                                .order_by((ExchangeOrder.status == "OPEN").desc(), ExchangeOrder.id.desc()).limit(100)).all()
        shares, held, cost, realized = (position.quantity, position.reserved, position.cost, position.realized_pnl) \
            if position else (0, 0, 0, 0)
        worth = shares * price
        total = portfolio.cash + worth
        return {
            "starting_cash": portfolio.starting_cash / 100, "cash": portfolio.cash / 100,
            "available_cash": (portfolio.cash - portfolio.reserved) / 100,
            "shares": shares, "free_shares": shares - held,
            "avg_cost": round(cost / shares / 100, 2) if shares else None, "value": worth / 100,
            "unrealized_pnl": (worth - cost) / 100, "realized_pnl": realized / 100,
            "total_value": total / 100, "total_pnl": (total - portfolio.starting_cash) / 100,
            "orders": [self.order(o) for o in orders],
        }

    @staticmethod
    def order(o: ExchangeOrder) -> dict:
        return {"id": o.id, "side": o.side, "type": o.type, "quantity": o.quantity, "filled": o.filled,
                "limit_price": o.limit_price / 100 if o.limit_price else None,
                "avg_price": round(o.value / o.filled / 100, 2) if o.filled else None,
                "charges": o.fees / 100, "status": o.status, "reason": o.reason, "created_at": o.created_at // SECOND}

    def candles(self, minutes: int) -> list[dict]:
        """One candle for each recent minute that had trades."""
        now = self.exchange.clock()
        with self.exchange.lock, self.exchange.sessions() as db:
            self._season(db)
            self.history.catch_up(db, now)
            return [{"time": at // SECOND, "open": c.open / 100, "high": c.high / 100, "low": c.low / 100,
                     "close": c.close / 100, "volume": c.volume}
                    for at, c in self.history.minutes.items() if at > now - minutes * MINUTE]

    def preview(self, portfolio_id: int, side: str, quantity: int, limit: int | None) -> dict:
        """What an order would cost. For a market order it is an estimate from the book right now,
        and `short` says why it would stop early: CASH or EMPTY."""
        value, filled, short = 0, 0, None
        if limit is not None:
            value, filled = limit * quantity, quantity
        else:
            budget = self.exchange.spendable(portfolio_id, self.stock_id) if side == BUY else None
            for level in self.exchange.depth(self.stock_id, SELL if side == BUY else BUY, 1000):
                take = want = min(level.quantity, quantity - filled)
                if budget is not None:
                    take = min(want, (budget - value) // level.price)
                value += take * level.price
                filled += take
                if take < want:
                    short = "CASH"
                    break
            if filled < quantity and not short:
                short = "EMPTY"
        fee = charges(side, value)
        return {"quantity": filled, "short": short, "avg_price": round(value / filled / 100, 2) if filled else None,
                "value": value / 100, "charges": fee / 100, "total": (value + fee if side == BUY else value - fee) / 100}
