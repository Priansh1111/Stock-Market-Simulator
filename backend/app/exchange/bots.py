"""The exchange's first stock, and the bots that trade it so the market is never empty or still.

Bots have no special access: their orders go through the exchange like anyone else's. Each bot's
`step` is called about once a second.
"""
import logging
import random

from sqlalchemy import select

from .book import BUY, SELL
from .engine import Exchange, ExchangeError, season_end
from .tables import IS_OPEN, Bot, ExchangeOrder, Portfolio, Position, Stock, Trader
from .upgrade import add_seasons

log = logging.getLogger("simulator")

SYMBOL, NAME = "DEMO", "Demo Industries"
START_PRICE = 100_00
BOT_SHARES, BOT_CASH = 10_00_000, 10_00_00_000_00  # each bot gets 10 lakh shares and Rs 10 crore

MAKER = {
    "stock": SYMBOL,
    "price": START_PRICE,
    "gap": 10,  # paise from the middle price to the best offer on each side
    "step": 10,  # paise between one offer and the next
    "levels": 5,
    "size": 300,  # shares at each price
    # The middle price moves one step for this many shares bought from or sold to the bot. Keep it
    # above `size`: otherwise a big order moves the price so far that selling straight back pays.
    "shares_per_step": 400,
}
NOISE = {
    "stock": SYMBOL,
    "every": 6,  # seconds between orders, on average
    "smallest": 10, "largest": 150,  # shares per order
    "limit_orders": 0.3,  # the share of its orders that wait at a price; the rest are market orders
    "patience": 60,  # seconds before it gives up on a waiting order
    "mood": 0.3,  # how far its mood can tilt it towards buying or selling (0.5 would be always)
    "mood_lasts": 300,  # seconds, on average
    "drift": 15_000,  # shares above or below its starting number at which it only goes back
}
TREND = {
    "stock": SYMBOL,
    "every": 4,
    "smallest": 50, "largest": 150,
    "fast": 20, "slow": 120,  # seconds covered by the two averages it compares
    "signal": 20,  # paise between them before it believes in a trend
    "most": 3_000,  # shares it will add to or sell from its starting number
}
# name -> (strategy, settings). The settings in the database follow these at every start; to stop
# a bot, set `enabled` to false on its row in ex_bots.
HOUSE_BOTS = {
    "Market maker": ("MARKET_MAKER", MAKER),
    "Random trader 1": ("NOISE", NOISE),
    "Random trader 2": ("NOISE", NOISE),
    "Random trader 3": ("NOISE", NOISE),
    "Trend follower 1": ("MOMENTUM", TREND),
    "Trend follower 2": ("MOMENTUM", TREND | {"fast": 60, "slow": 300}),
}


def open_exchange(exchange: Exchange) -> int:
    """Get everything ready to trade: the stock, the current season, and every bot with a fresh
    portfolio in it. Safe to repeat. Returns the stock's id."""
    now = exchange.clock()
    add_seasons(exchange.sessions.kw["bind"], now, season_end(now))
    if exchange.season_over():
        exchange.next_season()
    with exchange.sessions.begin() as db:
        stock_id = db.scalar(select(Stock.id).where(Stock.symbol == SYMBOL))
        have = {name: bot for name, bot in db.execute(select(Trader.name, Bot).join(Bot, Bot.trader_id == Trader.id))}
        for name in have.keys() & HOUSE_BOTS.keys():
            have[name].settings = HOUSE_BOTS[name][1]
        playing = set(db.scalars(select(Portfolio.trader_id).where(Portfolio.final_value.is_(None))))
    stock_id = stock_id or exchange.add_stock(SYMBOL, NAME)
    for name, (strategy, settings) in HOUSE_BOTS.items():
        shares = {stock_id: (BOT_SHARES, START_PRICE)}
        if name not in have:
            exchange.add_trader(name, BOT_CASH, shares=shares, strategy=strategy, settings=settings)
        elif have[name].trader_id not in playing:
            exchange.open_portfolio(have[name].trader_id, BOT_CASH, shares)
    return stock_id


def load_bots(exchange: Exchange) -> list["TradingBot"]:
    kinds = {"MARKET_MAKER": MarketMaker, "NOISE": RandomTrader, "MOMENTUM": TrendFollower}
    with exchange.sessions() as db:
        stocks = {s.symbol: s for s in db.scalars(select(Stock))}
        bots = db.execute(select(Bot, Portfolio.id).join(Trader, Trader.id == Bot.trader_id)
                          .join(Portfolio, Portfolio.trader_id == Trader.id)
                          .where(Bot.enabled, Portfolio.final_value.is_(None)).order_by(Bot.trader_id)).all()
        return [kinds[bot.strategy](exchange, portfolio, stocks[bot.settings["stock"]], bot.settings)
                for bot, portfolio in bots]


class TradingBot:
    def __init__(self, exchange: Exchange, portfolio_id: int, stock: Stock, settings: dict,
                 rng: random.Random | None = None):
        self.exchange, self.portfolio_id, self.settings = exchange, portfolio_id, settings
        self.stock_id, self.tick = stock.id, stock.tick_size
        self.rng = rng or random.Random()

    def step(self) -> None:
        raise NotImplementedError

    def look(self) -> tuple[int, list[ExchangeOrder]]:
        """Its shares above (or below) the number it started with, and its waiting orders."""
        with self.exchange.sessions() as db:
            position = db.get(Position, (self.portfolio_id, self.stock_id))
            waiting = db.scalars(select(ExchangeOrder).where(
                ExchangeOrder.portfolio_id == self.portfolio_id, ExchangeOrder.stock_id == self.stock_id, IS_OPEN)).all()
            return position.quantity - position.starting_quantity, list(waiting)

    def best_prices(self) -> tuple[int, int] | None:
        """The best price to sell at and to buy at, or None if either side is empty."""
        with self.exchange.lock:
            buyers, sellers = (self.exchange.depth(self.stock_id, side, 1) for side in (BUY, SELL))
        return (buyers[0].price, sellers[0].price) if buyers and sellers else None

    def place(self, side: str, quantity: int, price: int | None = None) -> ExchangeOrder | None:
        try:
            return self.exchange.place(self.portfolio_id, self.stock_id, side, quantity, price)
        except ExchangeError as error:  # out of cash or shares, or trading is paused
            log.warning("bot %s couldn't place an order: %s", self.portfolio_id, error)

    def acts_now(self) -> bool:
        """True once every `every` steps on average, at unpredictable moments."""
        return self.rng.random() < 1 / self.settings["every"]

    def size(self) -> int:
        return self.rng.randint(self.settings["smallest"], self.settings["largest"])


class MarketMaker(TradingBot):
    """Always offers to buy a little below a middle price and to sell a little above it.

    The middle price depends only on how many shares the bot holds: it rises as people buy from
    the bot and falls as they sell to it."""

    seen = None  # the exchange's version when the offers were last right

    def offers(self, extra_shares: int) -> dict[tuple[str, int], int]:
        """The offers it wants, as (side, price) -> shares."""
        s = self.settings
        # Moving a whole step at a time keeps most offers in place when the price changes.
        middle = s["price"] - int(extra_shares / s["shares_per_step"]) * s["step"]
        wanted = {}
        for i in range(s["levels"]):
            away = s["gap"] + i * s["step"]
            for side, price in ((BUY, middle - away), (SELL, middle + away)):
                if price > 0:
                    wanted[side, price] = s["size"]
        return wanted

    def step(self) -> None:
        """Cancel offers at the wrong price and top up the rest. Does nothing if nothing has changed."""
        if self.exchange.version == self.seen:
            return
        with self.exchange.lock:  # nobody sees the book while it is half changed
            extra, waiting = self.look()
            missing = self.offers(extra)
            for order in waiting:
                if (order.side, order.limit_price) in missing:
                    missing[order.side, order.limit_price] -= order.quantity - order.filled
                else:
                    self.exchange.cancel(self.portfolio_id, order.id)
            traded = False
            for (side, price), quantity in missing.items():
                if quantity > 0:
                    order = self.place(side, quantity, price)
                    traded = traded or bool(order and order.filled)
            # Trading with someone's waiting order changes its own shares, so look again next time.
            self.seen = None if traded else self.exchange.version


class RandomTrader(TradingBot):
    """Buys and sells at random, like a crowd with no plan.

    It has a mood that lasts a few minutes and makes one side likelier, which is what gives the
    price short trends. The further it gets from its starting shares, the likelier it goes back."""

    mood = None

    def chance_to_buy(self, extra_shares: int) -> float:
        return min(1, max(0, 0.5 + self.mood - 0.5 * extra_shares / self.settings["drift"]))

    def step(self) -> None:
        s = self.settings
        if self.mood is None or self.rng.random() < 1 / s["mood_lasts"]:
            self.mood = self.rng.uniform(-s["mood"], s["mood"])
        if not self.acts_now():
            return
        extra, waiting = self.look()
        for order in waiting:
            if order.created_at < self.exchange.clock() - s["patience"] * 1_000_000:
                try:
                    self.exchange.cancel(self.portfolio_id, order.id)
                except ExchangeError:
                    pass  # it traded a moment ago
        side = BUY if self.rng.random() < self.chance_to_buy(extra) else SELL
        price = None
        if self.rng.random() < s["limit_orders"]:
            best = self.best_prices()
            if not best:
                return
            # From two ticks behind the best offer on its own side to one tick ahead of it.
            ahead = self.rng.randint(-2, 1) * self.tick
            price = best[0] + ahead if side == BUY else best[1] - ahead
            if price <= 0:
                return
        self.place(side, self.size(), price)


class TrendFollower(TradingBot):
    """Buys when the price has been rising and sells when it has been falling.

    It compares a quick average of the price with a slow one: well above means a rising trend."""

    fast = slow = None

    def watch(self, price: float) -> float:
        """Take in the latest price. Returns how far the quick average is above the slow one."""
        if self.fast is None:
            self.fast = self.slow = price
        self.fast += (price - self.fast) * 2 / (self.settings["fast"] + 1)
        self.slow += (price - self.slow) * 2 / (self.settings["slow"] + 1)
        return self.fast - self.slow

    def step(self) -> None:
        s, best = self.settings, self.best_prices()
        if not best:
            return
        trend = self.watch(sum(best) / 2)
        if abs(trend) < s["signal"] or not self.acts_now():
            return
        extra, _ = self.look()
        room = s["most"] - extra if trend > 0 else s["most"] + extra
        if room > 0:
            self.place(BUY if trend > 0 else SELL, min(self.size(), room))
