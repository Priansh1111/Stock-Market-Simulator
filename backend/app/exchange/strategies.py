"""Users' own trading strategies: rules picked from a form, tried on past prices, then left to trade.

A strategy is only ever data. It can't run code, and its orders go through the exchange like anyone
else's, from its owner's own portfolio. It keeps count of the shares it bought and never sells others.
"""
import logging
import random
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select

from ..broker import charges, rupees
from ..config import DEFAULT_CASH_PAISE
from .book import BUY, SELL
from .bots import MAKER
from .engine import Exchange, ExchangeError
from .tables import ExchangeOrder, Portfolio, Position, Strategy, StrategyOrder
from .views import MINUTE, SECOND, ExchangeView, Prices

log = logging.getLogger("simulator")

ENOUGH = 30  # minutes of prices needed for a test to mean anything
SHOWN = 50  # orders listed on the page

Percent = Annotated[Decimal, Field(ge=Decimal("0.1"), le=50, decimal_places=2)]


class Signal(BaseModel):
    """FALLS and RISES need a percentage and a number of minutes, BELOW and ABOVE a price."""
    when: Literal["FALLS", "RISES", "BELOW", "ABOVE"]
    percent: Percent | None = None
    minutes: int | None = Field(None, ge=1, le=120)
    price: Annotated[Decimal, Field(gt=0, le=1_000_000, decimal_places=2)] | None = None

    @model_validator(mode="after")
    def check(self):
        moves = self.when in ("FALLS", "RISES")
        if (self.percent is not None, self.minutes is not None, self.price is not None) != (moves, moves, not moves):
            raise ValueError("FALLS and RISES need percent and minutes, BELOW and ABOVE need price")
        return self


class Rules(BaseModel):
    buy: Signal
    # It sells everything it holds as soon as any one of these three is true.
    take_profit: Percent | None = None  # above what it paid, charges included
    stop_loss: Percent | None = None  # below what it paid
    sell: Signal | None = None
    quantity: int = Field(ge=1, le=10_000)  # shares in each buy
    most: int = Field(ge=1, le=10_000)  # shares it may hold
    wait: int = Field(ge=1, le=1440)  # minutes between one buy and the next

    @model_validator(mode="after")
    def check(self):
        if self.take_profit is None and self.stop_loss is None and self.sell is None:
            raise ValueError("Choose at least one reason to sell")
        if self.most < self.quantity:
            raise ValueError("most must be at least quantity")
        return self


@dataclass
class Tally:
    """What a strategy holds and has made so far, from its own orders only. Amounts are in paise."""
    shares: int = 0
    cost: int = 0  # paid for the shares it still holds, charges included
    realized: int = 0
    charges: int = 0
    buys: int = 0
    sells: int = 0
    bought: int = 0  # shares, over all its orders
    sold: int = 0
    bought_at: int | None = None

    def add(self, side: str, quantity: int, value: int, fees: int, at: int) -> None:
        if side == BUY:
            self.bought_at = at  # even if nobody was selling, so it doesn't try again at once
        if not quantity:
            return
        self.charges += fees
        if side == BUY:
            self.shares += quantity
            self.cost += value + fees
            self.buys += 1
            self.bought += quantity
        else:
            cost = self.cost * quantity // self.shares
            self.shares -= quantity
            self.cost -= cost
            self.realized += value - fees - cost
            self.sells += 1
            self.sold += quantity

    def keep(self, owned: int) -> None:
        """Forget shares its owner has sold by hand."""
        if self.shares > owned:
            self.cost = self.cost * owned // self.shares
            self.shares = owned

    def gain(self, price: int) -> float:
        return change(self.cost, self.shares * price)


def change(before: int, now: int) -> float:
    return round((now - before) * 100 / before, 2)  # rounded, so that rules act on the number people see


def moved(percent: float, words=("up", "down")) -> str:
    return f"{words[percent < 0]} {abs(percent):.2f}%"


def met(signal: Signal, price: int, prices: Prices, now: int) -> str | None:
    """Why the signal is true at this moment, or None if it isn't."""
    if signal.when in ("BELOW", "ABOVE"):
        limit = int(signal.price * 100)
        if (price < limit) if signal.when == "BELOW" else (price > limit):
            return f"The price was {rupees(price)}, {signal.when.lower()} {rupees(limit)}"
        return None
    move = change(prices.at(now - signal.minutes * MINUTE), price)
    if (-move if signal.when == "FALLS" else move) >= float(signal.percent):
        return f"The price {moved(move, ('rose', 'fell'))} in {count(signal.minutes, 'minute')}"


def decide(rules: Rules, tally: Tally, price: int, prices: Prices, now: int) -> tuple[str, int, str] | None:
    """What to do now, as (side, shares, why). Tests on past prices and live trading both ask this."""
    if tally.shares:
        gain = tally.gain(price)
        why = None
        if rules.take_profit is not None and gain >= float(rules.take_profit) or \
                rules.stop_loss is not None and -gain >= float(rules.stop_loss):
            why = f"Its shares were {moved(gain)} on what it paid"
        elif rules.sell:
            why = met(rules.sell, price, prices, now)
        if why:
            return SELL, tally.shares, why
    if tally.shares + rules.quantity <= rules.most and not buy_wait(rules, tally, now) \
            and (why := met(rules.buy, price, prices, now)):
        return BUY, rules.quantity, why


def buy_wait(rules: Rules, tally: Tally, now: int) -> int:
    """How long until it may buy again."""
    return max(0, tally.bought_at + rules.wait * MINUTE - now) if tally.bought_at else 0


def count(n: int, thing: str) -> str:
    return f"{n} {thing}{'' if n == 1 else 's'}"


def in_words(rules: Rules) -> str:
    def trigger(s: Signal) -> str:
        if s.when in ("BELOW", "ABOVE"):
            return f"the price is {s.when.lower()} {rupees(int(s.price * 100))}"
        return f"the price {s.when.lower()} {s.percent.normalize():f}% in {count(s.minutes, 'minute')}"

    exits = [f"they are {word} {percent.normalize():f}%" for word, percent in (("up", rules.take_profit), ("down", rules.stop_loss)) if percent]
    exits += [trigger(rules.sell)] if rules.sell else []
    often = "a minute" if rules.wait == 1 else f"every {count(rules.wait, 'minute')}"
    return f"Buys {count(rules.quantity, 'share')} when {trigger(rules.buy)}, at most once {often}, and holds up to {rules.most}. " \
           f"Sells them all when {', or when '.join(exits)}."


def try_out(rules: Rules, prices: Prices) -> dict:
    """What the rules would have done with fresh cash over these prices, looking once a minute."""
    if len(prices.ends) < ENOUGH:
        raise ExchangeError(f"There {'is' if len(prices.ends) == 1 else 'are'} only {count(len(prices.ends), 'minute')} of "
                            f"trading to test on so far. Try again when there are {ENOUGH}.", 409)
    tally, cash, orders, won = Tally(), DEFAULT_CASH_PAISE, [], 0
    for now, price in zip(prices.ends, prices.closes):
        move = decide(rules, tally, price, prices, now)
        if not move:
            continue
        side, quantity, why = move
        # Nobody is there to trade with, so assume the market maker's usual offers, which get worse with size.
        away = MAKER["gap"] + quantity // MAKER["size"] * MAKER["step"] // 2
        paid = max(1, price + away if side == BUY else price - away)
        value = paid * quantity
        fees = charges(side, value)
        if side == BUY and value + fees > cash:
            continue
        cash += -value - fees if side == BUY else value - fees
        before = tally.realized
        tally.add(side, quantity, value, fees, now)
        won += tally.realized > before
        orders.append({"time": now // SECOND, "side": side, "quantity": quantity, "price": paid / 100, "why": why,
                       "profit": (tally.realized - before) / 100 if side == SELL else None})
    first, last = prices.closes[0], prices.closes[-1]
    return {"from": prices.ends[0] // SECOND - 60, "to": prices.ends[-1] // SECOND, "minutes": len(prices.ends),
            "first_price": first / 100, "last_price": last / 100, "price_pct": change(first, last),
            "result": result(tally, last), "won": won, "orders": orders[::-1][:SHOWN]}


def result(tally: Tally, price: int) -> dict:
    unrealized = tally.shares * price - tally.cost
    return {"total": (tally.realized + unrealized) / 100, "realized": tally.realized / 100, "unrealized": unrealized / 100,
            "shares": tally.shares, "avg_cost": round(tally.cost / tally.shares / 100, 2) if tally.shares else None,
            "charges": tally.charges / 100, "buys": tally.buys, "sells": tally.sells}


@dataclass
class Run:
    """A strategy that is trading now."""
    portfolio_id: int
    rules: Rules
    tally: Tally
    quiet_until: int = 0
    short_of_cash: bool = False


class Strategies:
    def __init__(self, exchange: Exchange, view: ExchangeView, shuffle: Callable[[list], None] = random.shuffle):
        self.exchange, self.view, self.shuffle = exchange, view, shuffle
        self.runs: dict[int, Run] = {}  # by portfolio
        self.load()

    def load(self) -> None:
        """Pick up every strategy that is trading in the current season. The others ended with theirs."""
        with self.exchange.lock, self.exchange.sessions() as db:
            running = db.scalars(select(Strategy).join(Portfolio, Portfolio.id == Strategy.portfolio_id)
                                 .where(Portfolio.final_value.is_(None))).all()
            self.runs = {s.portfolio_id: Run(s.portfolio_id, Rules(**s.rules), self._tally(db, s.portfolio_id)) for s in running}

    @staticmethod
    def _orders(portfolio_id: int):
        return select(ExchangeOrder, StrategyOrder.why).join(StrategyOrder, StrategyOrder.order_id == ExchangeOrder.id).where(
            ExchangeOrder.portfolio_id == portfolio_id)

    def _tally(self, db, portfolio_id: int) -> Tally:
        tally = Tally()
        for order, _ in db.execute(self._orders(portfolio_id).order_by(ExchangeOrder.id)):
            tally.add(order.side, order.filled, order.value, order.fees, order.created_at)
        position = db.get(Position, (portfolio_id, self.view.stock_id))
        tally.keep(position.quantity if position else 0)
        return tally

    # --- the owner's side -------------------------------------------------
    def start(self, portfolio_id: int, rules: Rules) -> None:
        """Start trading by these rules, or switch to them."""
        with self.exchange.lock:
            with self.exchange.sessions.begin() as db:
                portfolio = db.get(Portfolio, portfolio_id)
                if portfolio.final_value is not None:
                    raise ExchangeError("That season has ended. Try again in the new one.", 409)
                strategy = db.get(Strategy, portfolio.trader_id) or Strategy(trader_id=portfolio.trader_id)
                strategy.rules, strategy.portfolio_id = rules.model_dump(mode="json"), portfolio_id
                strategy.started_at = self.exchange.clock()
                db.add(strategy)
                run = Run(portfolio_id, rules, self._tally(db, portfolio_id))
            self.runs[portfolio_id] = run

    def stop(self, portfolio_id: int) -> None:
        """Stop trading. The rules are remembered, and any shares stay in the portfolio."""
        with self.exchange.lock:
            with self.exchange.sessions.begin() as db:
                if strategy := db.get(Strategy, db.get(Portfolio, portfolio_id).trader_id):
                    strategy.portfolio_id = None
            self.runs.pop(portfolio_id, None)

    def test(self, rules: Rules) -> dict:
        with self.exchange.lock:
            prices = self.view.prices()
        return try_out(rules, prices)

    def status(self, portfolio_id: int) -> dict:
        with self.exchange.lock, self.exchange.sessions() as db:
            strategy = db.get(Strategy, db.get(Portfolio, portfolio_id).trader_id)
            run = self.runs.get(portfolio_id)
            prices, now = self.view.prices(), self.exchange.clock()
            orders = db.execute(self._orders(portfolio_id).order_by(ExchangeOrder.id.desc()).limit(SHOWN)).all()
            tally = None
            if orders:
                tally = self._tally(db, portfolio_id) if not run else run.tally
                position = db.get(Position, (portfolio_id, self.view.stock_id))
                tally.keep(position.quantity if position else 0)
            price = prices.at(now + MINUTE)
            return {
                "rules": strategy.rules if strategy else None, "words": in_words(Rules(**strategy.rules)) if strategy else None,
                # False once the owner has sold some of its shares by hand.
                "whole": bool(tally) and tally.bought - tally.sold == tally.shares, "running": run is not None,
                "started_at": strategy.started_at // SECOND if run else None,
                "season_ended": bool(strategy and strategy.portfolio_id and not run),
                "doing": self._doing(run, price, prices, now) if run else [],
                "result": result(tally, price) if tally else None,
                "orders": [self.view.order(order) | {"why": why} for order, why in orders],
            }

    @staticmethod
    def _doing(run: Run, price: int, prices: Prices, now: int) -> list[str]:
        """What it is watching, in words."""
        rules, tally = run.rules, run.tally
        lines = [f"The price is {rupees(price)}."]
        for minutes in sorted({s.minutes for s in (rules.buy, rules.sell) if s and s.minutes}):
            lines.append(f"Compared with {count(minutes, 'minute')} ago, it is {moved(change(prices.at(now - minutes * MINUTE), price))}.")
        if tally.shares:
            lines.append(f"It holds {count(tally.shares, 'share')}, {moved(tally.gain(price))} on what it paid.")
        else:
            lines.append("It holds no shares, so it's waiting to buy.")
        if tally.shares + rules.quantity > rules.most:
            lines.append("It won't buy more until it has sold, because of your limit.")
        elif run.short_of_cash:
            lines.append("There wasn't enough free cash for its last try to buy.")
        elif left := buy_wait(rules, tally, now):
            lines.append(f"It can buy again in {count(-(-left // MINUTE), 'minute')}.")
        return lines

    # --- trading ----------------------------------------------------------
    def step(self) -> None:
        """Give every running strategy a turn, in a random order so nobody is always first."""
        if not self.runs:
            return
        with self.exchange.lock:
            prices, runs = self.view.prices(), list(self.runs.values())
        self.shuffle(runs)
        for run in runs:
            try:
                with self.exchange.lock:  # its owner can't stop it halfway through a turn
                    if self.runs.get(run.portfolio_id) is run:
                        self._turn(run, prices)
            except Exception as error:  # one strategy's trouble must not stop the others
                run.quiet_until = self.exchange.clock() + MINUTE
                if not isinstance(error, ExchangeError):  # those are expected, such as when trading is paused
                    log.exception("a user's strategy failed")

    def _turn(self, run: Run, prices: Prices) -> None:
        now = self.exchange.clock()
        if now < run.quiet_until:
            return
        with self.exchange.sessions() as db:
            position = db.get(Position, (run.portfolio_id, self.view.stock_id))
        run.tally.keep(position.quantity if position else 0)
        move = decide(run.rules, run.tally, prices.at(now + MINUTE), prices, now)
        if not move:
            return
        side, quantity, why = move
        if side == SELL:  # some may be promised to an order its owner placed
            quantity = min(quantity, position.quantity - position.reserved)
            if not quantity:
                return
        possible = self.view.preview(run.portfolio_id, side, quantity, None)
        run.short_of_cash = possible["short"] == "CASH"
        if run.short_of_cash or not possible["quantity"]:
            return
        order = self.exchange.place(run.portfolio_id, self.view.stock_id, side, quantity, why=why)
        run.tally.add(side, order.filled, order.value, order.fees, order.created_at)
        if not order.filled:  # its owner's own order was in the way
            run.quiet_until = now + MINUTE
