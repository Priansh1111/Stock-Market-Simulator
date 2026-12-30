"""Virtual accounts: orders, fills, cash and holdings. Delivery trades only."""
import threading

from sqlalchemy import func, select

from .config import DEFAULT_CASH_PAISE, INSTRUMENTS
from .db import Account, Holding, Order
from .market import Market


class BrokerError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def charges(side: str, value: int) -> int:
    """Approximate NSE delivery charges at a zero-brokerage broker, in paise."""
    stt = value * 0.001
    exchange = value * 0.0000297
    sebi = value * 0.000001
    stamp = value * 0.00015 if side == "BUY" else 0
    gst = (exchange + sebi) * 0.18
    return round(stt + exchange + sebi + stamp + gst)


def rupees(paise: int) -> str:
    """12345678900 -> ₹12,34,56,789.00 (Indian digit grouping)."""
    whole, part = divmod(paise, 100)
    head, tail = str(whole)[:-3], str(whole)[-3:]
    groups = []
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    return f"₹{','.join(groups + [tail])}.{part:02d}"


class Broker:
    def __init__(self, sessions, market: Market):
        self.sessions = sessions
        self.market = market
        # Requests and the matching loop run on different threads of one process.
        self.lock = threading.RLock()

    # --- accounts ---------------------------------------------------------
    def _account(self, db, user_id: int) -> Account:
        acc = db.scalar(select(Account).where(Account.user_id == user_id, Account.active))
        return acc or self._new_account(db, user_id, DEFAULT_CASH_PAISE)

    def _new_account(self, db, user_id: int, cash: int) -> Account:
        acc = Account(user_id=user_id, active=True, starting_cash=cash, cash=cash,
                      realized_pnl=0, created_at=self.market.clock())
        db.add(acc)
        db.flush()
        return acc

    def reset(self, user_id: int, cash: int) -> dict:
        with self.lock, self.sessions.begin() as db:
            old = self._account(db, user_id)
            old.active = False
            for o in db.scalars(select(Order).where(Order.account_id == old.id,
                                                    Order.status == "OPEN")):
                self._close(o, "CANCELLED", "Account was reset")
            self._new_account(db, user_id, cash)
        return self.portfolio(user_id)

    def _reserved(self, db, acc: Account) -> int:
        return db.scalar(select(func.coalesce(func.sum(Order.reserved), 0)).where(
            Order.account_id == acc.id, Order.status == "OPEN"))

    def portfolio(self, user_id: int) -> dict:
        with self.lock, self.sessions.begin() as db:
            acc = self._account(db, user_id)
            reserved = self._reserved(db, acc)
            rows, invested, value = [], 0, 0
            for h in db.scalars(select(Holding).where(Holding.account_id == acc.id)
                                .order_by(Holding.symbol)):
                price = self.market.price(h.symbol)
                worth = price * h.quantity if price is not None else h.invested
                invested += h.invested
                value += worth
                rows.append({
                    "symbol": h.symbol, "name": INSTRUMENTS[h.symbol][1],
                    "quantity": h.quantity, "avg_cost": round(h.invested / h.quantity / 100, 2),
                    "price": price / 100 if price is not None else None,
                    "invested": h.invested / 100, "value": worth / 100,
                    "pnl": (worth - h.invested) / 100,
                    "pnl_pct": round((worth - h.invested) * 100 / h.invested, 2),
                })
            total = acc.cash + value
            return {
                "starting_cash": acc.starting_cash / 100, "cash": acc.cash / 100,
                "available_cash": (acc.cash - reserved) / 100,
                "invested": invested / 100, "holdings_value": value / 100,
                "unrealized_pnl": (value - invested) / 100,
                "realized_pnl": acc.realized_pnl / 100,
                "total_value": total / 100,
                "total_pnl": (total - acc.starting_cash) / 100,
                "total_pnl_pct": round((total - acc.starting_cash) * 100 / acc.starting_cash, 2),
                "holdings": rows,
            }

    # --- orders -----------------------------------------------------------
    def place(self, user_id: int, symbol: str, side: str, type_: str, quantity: int,
              limit: int | None) -> dict:
        if symbol not in INSTRUMENTS:
            raise BrokerError(f"Unknown symbol {symbol}", 404)
        if not INSTRUMENTS[symbol][3]:
            raise BrokerError(f"{symbol} is an index and can't be traded directly")
        price = self.market.price(symbol)
        if price is None:
            raise BrokerError(f"No price for {symbol} yet, try again shortly", 503)
        with self.lock, self.sessions.begin() as db:
            acc = self._account(db, user_id)
            reserved = 0
            if side == "BUY":
                value = (limit or price) * quantity
                reserved = value + charges("BUY", value)
                available = acc.cash - self._reserved(db, acc)
                if reserved > available:
                    raise BrokerError(f"Not enough cash: this needs {rupees(reserved)} "
                                      f"and you have {rupees(available)} available")
            else:
                held = db.get(Holding, (acc.id, symbol))
                pending = db.scalar(select(func.coalesce(func.sum(Order.quantity), 0)).where(
                    Order.account_id == acc.id, Order.symbol == symbol,
                    Order.side == "SELL", Order.status == "OPEN"))
                free = (held.quantity if held else 0) - pending
                if quantity > free:
                    raise BrokerError(f"You have {free} {symbol} shares available to sell")
            now = self.market.clock()
            order = Order(account_id=acc.id, symbol=symbol, side=side, type=type_,
                          quantity=quantity, limit_price=limit, status="OPEN",
                          reserved=reserved, checked_to=now, created_at=now)
            db.add(order)
            db.flush()
            if self.market.is_open(symbol):
                price = self.market.price(symbol)
                if self._match(order, price, price, price) is not None:
                    self._fill(db, order, price, now)
            return self._view(order)

    def preview(self, symbol: str, side: str, quantity: int, limit: int | None) -> dict:
        price = limit or self.market.price(symbol)
        if price is None:
            raise BrokerError(f"No price for {symbol} yet, try again shortly", 503)
        value = price * quantity
        fee = charges(side, value)
        return {"price": price / 100, "value": value / 100, "charges": fee / 100,
                "total": (value + fee if side == "BUY" else value - fee) / 100}

    def cancel(self, user_id: int, order_id: int) -> dict:
        with self.lock, self.sessions.begin() as db:
            order = db.get(Order, order_id)
            if not order or order.account_id != self._account(db, user_id).id:
                raise BrokerError("Order not found", 404)
            if order.status != "OPEN":
                raise BrokerError(f"Order is already {order.status.lower()}", 409)
            self._close(order, "CANCELLED", "Cancelled by you")
            return self._view(order)

    def orders(self, user_id: int, limit: int = 200) -> list[dict]:
        with self.lock, self.sessions.begin() as db:
            acc = self._account(db, user_id)
            return [self._view(o) for o in db.scalars(
                select(Order).where(Order.account_id == acc.id)
                .order_by(Order.id.desc()).limit(limit))]

    def match_open_orders(self) -> int:
        """Fill waiting orders against every price since each was last checked, so
        orders still fill correctly if the server was off for a while."""
        filled = 0
        with self.lock, self.sessions.begin() as db:
            now = self.market.clock()
            for o in db.scalars(select(Order).where(Order.status == "OPEN").order_by(Order.id)):
                upto = min(now, self.market.data_end(o.symbol))
                if upto <= o.checked_to:
                    continue
                for ts, first, low, high in self.market.segments(o.symbol, o.checked_to, upto):
                    price = self._match(o, first, low, high)
                    if price is not None:
                        self._fill(db, o, price, ts)
                        filled += o.status == "FILLED"
                        break
                o.checked_to = upto
        return filled

    @staticmethod
    def _match(o: Order, first: int, low: int, high: int) -> int | None:
        if o.type == "MARKET":
            return first
        if o.side == "BUY":
            return min(first, o.limit_price) if low <= o.limit_price else None
        return max(first, o.limit_price) if high >= o.limit_price else None

    @staticmethod
    def _close(o: Order, status: str, reason: str | None = None) -> None:
        o.status, o.reason, o.reserved = status, reason, 0

    def _fill(self, db, o: Order, price: int, ts: int) -> None:
        acc = db.get(Account, o.account_id)
        held = db.get(Holding, (acc.id, o.symbol))
        value = price * o.quantity
        fee = charges(o.side, value)
        if o.side == "BUY":
            others = self._reserved(db, acc) - o.reserved
            if value + fee > acc.cash - others:
                # A market order queued overnight can open above what was set aside.
                self._close(o, "REJECTED", "Price rose above your available cash")
                return
            acc.cash -= value + fee
            if held:
                held.quantity += o.quantity
                held.invested += value + fee
            else:
                db.add(Holding(account_id=acc.id, symbol=o.symbol, quantity=o.quantity,
                               invested=value + fee))
        else:
            cost = round(held.invested * o.quantity / held.quantity)
            o.realized_pnl = value - fee - cost
            acc.cash += value - fee
            acc.realized_pnl += o.realized_pnl
            held.quantity -= o.quantity
            held.invested -= cost
            if held.quantity == 0:
                db.delete(held)
        o.fill_price, o.charges, o.filled_at = price, fee, ts
        self._close(o, "FILLED")
        db.flush()

    @staticmethod
    def _view(o: Order) -> dict:
        amount = lambda p: None if p is None else p / 100
        return {"id": o.id, "symbol": o.symbol, "side": o.side, "type": o.type,
                "quantity": o.quantity, "limit_price": amount(o.limit_price),
                "status": o.status, "reason": o.reason, "fill_price": amount(o.fill_price),
                "charges": amount(o.charges), "realized_pnl": amount(o.realized_pnl),
                "created_at": o.created_at, "filled_at": o.filled_at}
