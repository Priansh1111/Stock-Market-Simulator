"""What the exchange page shows. Reads only; amounts are in rupees and times in seconds."""
from sqlalchemy import func, select

from ..broker import charges
from .book import BUY, SELL
from .bots import START_PRICE
from .engine import Exchange
from .tables import ExchangeOrder, Portfolio, Position, Stock, Trade

SECOND = 1_000_000
MINUTE = 60 * SECOND
DAY = 24 * 60 * MINUTE


class ExchangeView:
    def __init__(self, exchange: Exchange, stock_id: int):
        self.exchange, self.stock_id = exchange, stock_id
        self.cached = (None, None)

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
            latest = db.scalars(select(Trade).where(Trade.stock_id == self.stock_id)
                                .order_by(Trade.sequence.desc()).limit(20)).all()
            recent = Trade.stock_id == self.stock_id, Trade.executed_at >= now - DAY
            high, low, volume, first = db.execute(select(
                func.max(Trade.price), func.min(Trade.price), func.sum(Trade.quantity), func.min(Trade.sequence)).where(*recent)).one()
            # The price a day ago is the last one before today's first trade.
            before = db.scalar(select(Trade.price).where(
                Trade.stock_id == self.stock_id, Trade.sequence == first - 1)) if first else None
        price = latest[0].price if latest else START_PRICE
        base = before or (START_PRICE if first else price)
        view = {
            "symbol": stock.symbol, "name": stock.name, "open": stock.status == "OPEN",
            "tick": stock.tick_size / 100, "price": price / 100,
            "change": (price - base) / 100, "change_pct": round((price - base) * 100 / base, 2),
            "high": high / 100 if high else None, "low": low / 100 if low else None, "volume": int(volume or 0),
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

    def candles(self) -> list[dict]:
        """One candle for each minute of the past day that had trades."""
        minute = (Trade.executed_at - Trade.executed_at % MINUTE).label("minute")
        with self.exchange.sessions() as db:
            rows = db.execute(select(
                minute, func.max(Trade.price), func.min(Trade.price), func.sum(Trade.quantity),
                func.min(Trade.sequence), func.max(Trade.sequence))
                .where(Trade.stock_id == self.stock_id, Trade.executed_at >= self.exchange.clock() - DAY)
                .group_by(minute).order_by(minute)).all()
            ends = {n for row in rows for n in row[4:]}
            prices = {sequence: price for start in range(0, len(ends), 1000) for sequence, price in db.execute(
                select(Trade.sequence, Trade.price).where(
                    Trade.stock_id == self.stock_id, Trade.sequence.in_(sorted(ends)[start:start + 1000])))}
        return [{"time": at // SECOND, "open": prices[first] / 100, "high": high / 100, "low": low / 100,
                 "close": prices[last] / 100, "volume": int(volume)} for at, high, low, volume, first, last in rows]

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
