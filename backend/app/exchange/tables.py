"""Tables for the exchange, where users and bots trade with each other.

See docs/exchange-tables.md for the reasoning.

Prices and money are whole paise, times are microseconds since 1970, and anything that
can grow large is 64-bit. The CHECK rules are a last line of defence: a bug in the
matching code should fail loudly here instead of inventing money or shares.
"""
from typing import Any

from sqlalchemy import JSON, BigInteger, CheckConstraint, ForeignKey, Index, Integer, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base

# SQLite only numbers rows automatically for a plain INTEGER key.
BigId = BigInteger().with_variant(Integer, "sqlite")


def one_of(column: str, *values: str) -> CheckConstraint:
    return CheckConstraint(f"{column} IN ({', '.join(repr(v) for v in values)})", name=f"{column}_known")


class Stock(Base):
    __tablename__ = "ex_stocks"
    id: Mapped[int] = mapped_column(primary_key=True)
    symbol: Mapped[str] = mapped_column(unique=True)
    name: Mapped[str]
    tick_size: Mapped[int] = mapped_column(default=5)  # prices move in steps of 5 paise
    status: Mapped[str] = mapped_column(default="OPEN")
    __table_args__ = (one_of("status", "OPEN", "HALTED"),
                      CheckConstraint("tick_size > 0", name="tick_positive"))


class Trader(Base):
    """Anyone who can place orders. The matching code never needs to know which kind."""
    __tablename__ = "ex_traders"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str]
    name: Mapped[str]
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), unique=True)
    created_at: Mapped[int] = mapped_column(BigInteger)
    __table_args__ = (one_of("kind", "USER", "BOT"),
                      CheckConstraint("(kind = 'USER') = (user_id IS NOT NULL)", name="user_link"))


class Bot(Base):
    __tablename__ = "ex_bots"
    trader_id: Mapped[int] = mapped_column(ForeignKey("ex_traders.id"), primary_key=True)
    strategy: Mapped[str]
    settings: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(default=True)
    __table_args__ = (one_of("strategy", "MARKET_MAKER", "NOISE", "MOMENTUM"),)


class Season(Base):
    """A stretch of trading that everyone starts afresh. Its number is its id."""
    __tablename__ = "ex_seasons"
    id: Mapped[int] = mapped_column(primary_key=True)
    starts_at: Mapped[int] = mapped_column(BigInteger)
    ends_at: Mapped[int] = mapped_column(BigInteger)  # planned
    status: Mapped[str] = mapped_column(default="OPEN")
    ended_at: Mapped[int | None] = mapped_column(BigInteger)
    after_trade: Mapped[int] = mapped_column(BigInteger, default=0)  # id of the last trade before it
    __table_args__ = (one_of("status", "OPEN", "ENDED"),
                      CheckConstraint("ends_at > starts_at", name="season_length"),
                      CheckConstraint("(status = 'OPEN') = (ended_at IS NULL)", name="ended_time"),
                      Index("ex_seasons_one_open", "status", unique=True,
                            sqlite_where=text("status = 'OPEN'"), postgresql_where=text("status = 'OPEN'")))


class Player(Base):
    """A user who chose to appear on the leaderboard, and the name shown there."""
    __tablename__ = "ex_players"
    trader_id: Mapped[int] = mapped_column(ForeignKey("ex_traders.id"), primary_key=True)
    name: Mapped[str]
    key: Mapped[str] = mapped_column(unique=True)  # the name without capitals, so "Asha" and "ASHA" clash
    joined_at: Mapped[int] = mapped_column(BigInteger)


class Portfolio(Base):
    """A trader's cash in one season. `reserved` is the part promised to open buy orders."""
    __tablename__ = "ex_portfolios"
    id: Mapped[int] = mapped_column(primary_key=True)
    trader_id: Mapped[int] = mapped_column(ForeignKey("ex_traders.id"))
    season_id: Mapped[int] = mapped_column(ForeignKey("ex_seasons.id"))
    starting_cash: Mapped[int] = mapped_column(BigInteger)
    cash: Mapped[int] = mapped_column(BigInteger)
    reserved: Mapped[int] = mapped_column(BigInteger, default=0)
    # Cash plus shares when the season ended. Once set, the portfolio can't trade any more.
    final_value: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[int] = mapped_column(BigInteger)
    __table_args__ = (UniqueConstraint("season_id", "trader_id"), Index("ex_portfolios_by_trader", "trader_id"),
                      CheckConstraint("final_value IS NULL OR reserved = 0", name="ended_holds_nothing"),
                      CheckConstraint("starting_cash >= 0", name="starting_cash_valid"),
                      CheckConstraint("reserved >= 0 AND reserved <= cash", name="cash_covers_orders"))


class Position(Base):
    """Shares held. `reserved` is the part promised to open sell orders."""
    __tablename__ = "ex_positions"
    portfolio_id: Mapped[int] = mapped_column(ForeignKey("ex_portfolios.id"), primary_key=True)
    stock_id: Mapped[int] = mapped_column(ForeignKey("ex_stocks.id"), primary_key=True)
    starting_quantity: Mapped[int] = mapped_column(BigInteger, default=0)  # shares issued, not bought
    quantity: Mapped[int] = mapped_column(BigInteger)
    reserved: Mapped[int] = mapped_column(BigInteger, default=0)
    cost: Mapped[int] = mapped_column(BigInteger, default=0)  # paid for the shares still held
    realized_pnl: Mapped[int] = mapped_column(BigInteger, default=0)
    __table_args__ = (CheckConstraint("starting_quantity >= 0 AND cost >= 0", name="amounts_valid"),
                      CheckConstraint("reserved >= 0 AND reserved <= quantity", name="shares_cover_orders"))


class ExchangeOrder(Base):
    __tablename__ = "ex_orders"
    id: Mapped[int] = mapped_column(BigId, primary_key=True)
    portfolio_id: Mapped[int] = mapped_column(ForeignKey("ex_portfolios.id"))
    stock_id: Mapped[int] = mapped_column(ForeignKey("ex_stocks.id"))
    # The order in which the exchange accepted it. This, not the clock, decides time priority.
    sequence: Mapped[int] = mapped_column(BigInteger)
    side: Mapped[str]
    type: Mapped[str]
    limit_price: Mapped[int | None] = mapped_column(BigInteger)
    quantity: Mapped[int] = mapped_column(BigInteger)
    filled: Mapped[int] = mapped_column(BigInteger, default=0)
    # Totals over all of the order's trades. Charges are worked out on the total, so an order
    # that fills in many pieces costs the same as one that fills at once.
    value: Mapped[int] = mapped_column(BigInteger, default=0)
    fees: Mapped[int] = mapped_column(BigInteger, default=0)
    status: Mapped[str] = mapped_column(default="OPEN")
    reason: Mapped[str | None]  # why it was cancelled, in words for the user
    # Chosen by the sender, so a retry after a lost reply can't place the order twice.
    client_key: Mapped[str | None]
    created_at: Mapped[int] = mapped_column(BigInteger)
    closed_at: Mapped[int | None] = mapped_column(BigInteger)
    __table_args__ = (
        one_of("side", "BUY", "SELL"), one_of("type", "LIMIT", "MARKET"),
        one_of("status", "OPEN", "FILLED", "CANCELLED"),
        CheckConstraint("quantity > 0 AND filled >= 0 AND filled <= quantity", name="filled_valid"),
        CheckConstraint("value >= 0 AND fees >= 0 AND (filled = 0) = (value = 0)", name="totals_valid"),
        CheckConstraint("(status = 'FILLED') = (filled = quantity)", name="filled_means_all"),
        CheckConstraint("(status = 'OPEN') = (closed_at IS NULL)", name="closed_time"),
        CheckConstraint("(type = 'LIMIT') = (limit_price IS NOT NULL)", name="limit_has_price"),
        CheckConstraint("limit_price IS NULL OR limit_price > 0", name="price_positive"),
        # Market orders trade at once and drop what is left; they never wait in the book.
        CheckConstraint("type = 'LIMIT' OR status <> 'OPEN'", name="market_never_waits"),
        UniqueConstraint("stock_id", "sequence"),
        UniqueConstraint("portfolio_id", "client_key"),
        Index("ex_orders_by_portfolio", "portfolio_id", "id"),
        # The live order book, small and already in matching order. Used to rebuild it on restart.
        Index("ex_orders_book", "stock_id", "side", "limit_price", "sequence",
              sqlite_where=text("status = 'OPEN'"), postgresql_where=text("status = 'OPEN'")),
        # One trader's waiting orders. Bots look at theirs every few seconds.
        Index("ex_orders_waiting", "portfolio_id", "stock_id",
              sqlite_where=text("status = 'OPEN'"), postgresql_where=text("status = 'OPEN'")),
    )


class Strategy(Base):
    """A user's own trading rules. See strategies.py."""
    __tablename__ = "ex_strategies"
    trader_id: Mapped[int] = mapped_column(ForeignKey("ex_traders.id"), primary_key=True)
    rules: Mapped[dict[str, Any]] = mapped_column(JSON)
    # The portfolio it trades, or none while it is stopped. When the season ends, it stops with it.
    portfolio_id: Mapped[int | None] = mapped_column(ForeignKey("ex_portfolios.id"))
    started_at: Mapped[int] = mapped_column(BigInteger)


class StrategyOrder(Base):
    """Marks an order that a user's strategy placed, and why."""
    __tablename__ = "ex_strategy_orders"
    order_id: Mapped[int] = mapped_column(ForeignKey("ex_orders.id"), primary_key=True, autoincrement=False)
    why: Mapped[str]


# Spelled out rather than sent as a parameter, because databases only use the two indexes above
# when they can see that the query is about open orders.
IS_OPEN = text("ex_orders.status = 'OPEN'")


class Trade(Base):
    """One match between a buyer and a seller. Never edited or deleted."""
    __tablename__ = "ex_trades"
    id: Mapped[int] = mapped_column(BigId, primary_key=True)
    stock_id: Mapped[int] = mapped_column(ForeignKey("ex_stocks.id"))
    sequence: Mapped[int] = mapped_column(BigInteger)
    buy_order_id: Mapped[int] = mapped_column(ForeignKey("ex_orders.id"), index=True)
    sell_order_id: Mapped[int] = mapped_column(ForeignKey("ex_orders.id"), index=True)
    price: Mapped[int] = mapped_column(BigInteger)
    quantity: Mapped[int] = mapped_column(BigInteger)
    taker_side: Mapped[str]  # whose arriving order caused the trade
    buy_fee: Mapped[int] = mapped_column(BigInteger, default=0)
    sell_fee: Mapped[int] = mapped_column(BigInteger, default=0)
    executed_at: Mapped[int] = mapped_column(BigInteger)
    __table_args__ = (
        one_of("taker_side", "BUY", "SELL"),
        CheckConstraint("price > 0 AND quantity > 0", name="trade_positive"),
        CheckConstraint("buy_fee >= 0 AND sell_fee >= 0", name="fees_valid"),
        CheckConstraint("buy_order_id <> sell_order_id", name="two_orders"),
        UniqueConstraint("stock_id", "sequence"),
        Index("ex_trades_by_time", "stock_id", "executed_at"),
    )
