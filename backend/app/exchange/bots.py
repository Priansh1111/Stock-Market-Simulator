"""The exchange's first stock, and the bot that makes sure there is always someone to trade with."""
import logging

from sqlalchemy import select

from .book import BUY, SELL
from .engine import Exchange, ExchangeError
from .tables import Bot, ExchangeOrder, Portfolio, Position, Stock, Trader

log = logging.getLogger("simulator")

SYMBOL, NAME = "DEMO", "Demo Industries"
START_PRICE = 100_00
BOT_SHARES, BOT_CASH = 10_00_000, 10_00_00_000_00  # 10 lakh shares and Rs 10 crore
MAKER = {
    "stock": SYMBOL,
    "price": START_PRICE,
    "gap": 10,  # paise from the middle price to the best offer on each side
    "step": 10,  # paise between one offer and the next
    "levels": 5,
    "size": 100,  # shares at the best price; twice that at the next, and so on
    "shares_per_tick": 500,  # the price moves one tick for every 500 shares bought from or sold to the bot
}


def open_exchange(exchange: Exchange) -> int:
    """Create the stock and its bot the first time. Returns the stock's id."""
    with exchange.sessions() as db:
        stock_id = db.scalar(select(Stock.id).where(Stock.symbol == SYMBOL))
        has_bot = db.scalar(select(Bot.trader_id))
    stock_id = stock_id or exchange.add_stock(SYMBOL, NAME)
    if not has_bot:
        exchange.add_trader("Market maker", BOT_CASH, shares={stock_id: (BOT_SHARES, START_PRICE)},
                            strategy="MARKET_MAKER", settings=MAKER)
    return stock_id


def load_makers(exchange: Exchange) -> list["MarketMaker"]:
    with exchange.sessions() as db:
        stocks = {s.symbol: s for s in db.scalars(select(Stock))}
        bots = db.execute(select(Bot, Portfolio.id).join(Trader, Trader.id == Bot.trader_id)
                          .join(Portfolio, Portfolio.trader_id == Trader.id)
                          .where(Bot.enabled, Bot.strategy == "MARKET_MAKER")).all()
        return [MarketMaker(exchange, portfolio, stocks[bot.settings["stock"]], bot.settings) for bot, portfolio in bots]


class MarketMaker:
    """Always offers to buy a little below a middle price and to sell a little above it.

    The middle price depends only on how many shares the bot holds: it rises as people buy from
    the bot and falls as they sell to it. Its orders go through the exchange like anyone else's."""

    def __init__(self, exchange: Exchange, portfolio_id: int, stock: Stock, settings: dict):
        self.exchange, self.portfolio_id, self.settings = exchange, portfolio_id, settings
        self.stock_id, self.tick = stock.id, stock.tick_size
        self.seen = None  # the exchange's version when the offers were last right

    def offers(self, extra_shares: int) -> dict[tuple[str, int], int]:
        """The offers it wants, as (side, price) -> shares, given its shares above the starting number."""
        s = self.settings
        middle = s["price"] - int(extra_shares / s["shares_per_tick"]) * self.tick
        wanted = {}
        for i in range(s["levels"]):
            away, size = s["gap"] + i * s["step"], s["size"] * (i + 1)
            for side, price in ((BUY, middle - away), (SELL, middle + away)):
                if price > 0:
                    wanted[side, price] = size
        return wanted

    def step(self) -> None:
        """Cancel offers at the wrong price and top up the rest. Does nothing if nothing has changed."""
        if self.exchange.version == self.seen:
            return
        with self.exchange.lock:  # nobody sees the book while it is half changed
            with self.exchange.sessions() as db:
                position = db.get(Position, (self.portfolio_id, self.stock_id))
                waiting = db.scalars(select(ExchangeOrder).where(
                    ExchangeOrder.portfolio_id == self.portfolio_id, ExchangeOrder.stock_id == self.stock_id,
                    ExchangeOrder.status == "OPEN")).all()
            missing = self.offers(position.quantity - position.starting_quantity)
            for order in waiting:
                if (order.side, order.limit_price) in missing:
                    missing[order.side, order.limit_price] -= order.quantity - order.filled
                else:
                    self.exchange.cancel(self.portfolio_id, order.id)
            traded = False
            for (side, price), quantity in missing.items():
                if quantity > 0:
                    try:
                        order = self.exchange.place(self.portfolio_id, self.stock_id, side, quantity, price)
                        traded = traded or order.filled > 0
                    except ExchangeError as error:  # out of cash or shares, or trading is paused
                        log.warning("the market maker couldn't offer: %s", error)
            # Trading with someone's waiting order changes its own shares, so look again next time.
            self.seen = None if traded else self.exchange.version
