"""Tables. All money and prices are integers in paise; all times are epoch seconds
on the replay clock."""
from sqlalchemy import ForeignKey, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from sqlalchemy.pool import StaticPool


class Base(DeclarativeBase):
    pass


class Bar(Base):
    __tablename__ = "bars"
    symbol: Mapped[str] = mapped_column(primary_key=True)
    interval: Mapped[str] = mapped_column(primary_key=True)  # "2m" or "1d"
    ts: Mapped[int] = mapped_column(primary_key=True)
    open: Mapped[int]
    high: Mapped[int]
    low: Mapped[int]
    close: Mapped[int]
    volume: Mapped[int]


class User(Base):
    __tablename__ = "users"
    # Ids are never reused, so a new user can't inherit a deleted one's portfolio.
    __table_args__ = {"sqlite_autoincrement": True}
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(unique=True)
    name: Mapped[str]
    password_hash: Mapped[str]
    created_at: Mapped[int]  # real time


class LoginSession(Base):
    __tablename__ = "sessions"
    id: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[int]
    expires_at: Mapped[int]


class Account(Base):
    """One simulation run. Resetting closes it and starts another."""
    __tablename__ = "accounts"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(index=True)
    active: Mapped[bool] = mapped_column(default=True)
    starting_cash: Mapped[int]
    cash: Mapped[int]
    realized_pnl: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[int]


class Holding(Base):
    __tablename__ = "holdings"
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), primary_key=True)
    symbol: Mapped[str] = mapped_column(primary_key=True)
    quantity: Mapped[int]
    invested: Mapped[int]  # total cost including charges


class Order(Base):
    __tablename__ = "orders"
    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    symbol: Mapped[str]
    side: Mapped[str]  # BUY / SELL
    type: Mapped[str]  # MARKET / LIMIT
    quantity: Mapped[int]
    limit_price: Mapped[int | None]
    status: Mapped[str] = mapped_column(index=True)  # OPEN / FILLED / CANCELLED / REJECTED
    reserved: Mapped[int] = mapped_column(default=0)  # cash held for an open buy
    checked_to: Mapped[int]  # prices up to here have been matched already
    created_at: Mapped[int]
    filled_at: Mapped[int | None]
    fill_price: Mapped[int | None]
    charges: Mapped[int | None]
    realized_pnl: Mapped[int | None]
    reason: Mapped[str | None]


class Award(Base):
    """Something earned once, e.g. "mission:first_buy" or "daily:2026-12-30"."""
    __tablename__ = "awards"
    user_id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(primary_key=True)
    xp: Mapped[int]
    detail: Mapped[int | None]  # quiz score in percent, or the daily choice
    earned_at: Mapped[int]  # real time, not replay time


def make_sessions(url: str):
    args = {"connect_args": {"check_same_thread": False}}
    if url == "sqlite://":
        args["poolclass"] = StaticPool
    engine = create_engine(url, **args)

    @event.listens_for(engine, "connect")
    def pragmas(conn, _):
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")

    Base.metadata.create_all(engine)
    for table in Base.metadata.tables.values():  # create_all skips new indexes on tables that already exist
        for index in table.indexes:
            index.create(engine, checkfirst=True)
    return sessionmaker(engine, expire_on_commit=False)
