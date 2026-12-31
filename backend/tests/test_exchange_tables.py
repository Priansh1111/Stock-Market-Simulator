import pytest
from sqlalchemy import insert, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateIndex, CreateTable

from app.db import Base, make_sessions
from app.exchange.tables import IS_OPEN, Bot, ExchangeOrder, Portfolio, Position, Season, Stock, Trade, Trader

ORDER = dict(portfolio_id=1, stock_id=1, sequence=1, side="BUY", type="LIMIT", limit_price=10000,
             quantity=10, filled=0, status="OPEN", client_key=None, created_at=1, closed_at=None)
TRADE = dict(stock_id=1, sequence=1, buy_order_id=1, sell_order_id=2, price=10000, quantity=5,
             taker_side="SELL", buy_fee=0, sell_fee=0, executed_at=1)


@pytest.fixture
def db():
    with make_sessions("sqlite://")() as s:
        s.execute(insert(Stock).values(id=1, symbol="DEMO", name="Demo Ltd"))
        s.execute(text("INSERT INTO users (id, email, name, password_hash, created_at) VALUES (1,'a@b.c','A','x',1)"))
        s.execute(insert(Trader), [dict(id=1, kind="USER", name="A", user_id=1, created_at=1),
                                   dict(id=2, kind="BOT", name="Maker", user_id=None, created_at=1)])
        s.execute(insert(Bot).values(trader_id=2, strategy="MARKET_MAKER", settings={"spread": 10}))
        s.execute(insert(Season).values(id=1, starts_at=1, ends_at=2))
        s.execute(insert(Portfolio), [dict(id=i, trader_id=i, season_id=1, starting_cash=10**12, cash=10**12, created_at=1) for i in (1, 2)])
        s.execute(insert(Position).values(portfolio_id=2, stock_id=1, starting_quantity=1000, quantity=1000))
        s.commit()
        yield s


def refused(db, table, **row):
    with pytest.raises(IntegrityError):
        db.execute(insert(table).values(**row))
    db.rollback()


def test_valid_orders_and_trade(db):
    for i, change in enumerate([{}, {"side": "SELL", "portfolio_id": 2},
                                {"filled": 10, "value": 10, "status": "FILLED", "closed_at": 2},
                                {"filled": 4, "value": 4, "status": "CANCELLED", "closed_at": 2},
                                {"type": "MARKET", "limit_price": None, "filled": 3, "value": 3, "status": "CANCELLED", "closed_at": 1}]):
        db.execute(insert(ExchangeOrder).values(**ORDER | change | {"sequence": i + 1}))
    db.execute(insert(Trade).values(**TRADE))
    db.commit()


@pytest.mark.parametrize("change", [
    {"quantity": 0}, {"filled": 11, "value": 11}, {"filled": -1, "value": 1}, {"filled": 5}, {"value": 5}, {"fees": -1}, {"side": "HOLD"}, {"status": "LOST"},
    {"limit_price": None}, {"limit_price": 0}, {"filled": 10, "value": 10}, {"closed_at": 5},
    {"status": "FILLED", "filled": 9, "value": 9, "closed_at": 5}, {"status": "CANCELLED"},
    {"type": "MARKET", "limit_price": None}, {"type": "MARKET", "filled": 10, "value": 10, "status": "FILLED", "closed_at": 1},
    {"portfolio_id": 99}, {"stock_id": 99}])
def test_impossible_orders_are_refused(db, change):
    refused(db, ExchangeOrder, **ORDER | change)


def test_sequence_and_retry_key_are_unique(db):
    db.execute(insert(ExchangeOrder).values(**ORDER | {"client_key": "abc"}))
    db.commit()
    refused(db, ExchangeOrder, **ORDER)
    refused(db, ExchangeOrder, **ORDER | {"sequence": 2, "client_key": "abc"})
    db.execute(insert(ExchangeOrder).values(**ORDER | {"sequence": 2, "client_key": "abc", "portfolio_id": 2}))


@pytest.mark.parametrize("change", [{"price": 0}, {"quantity": 0}, {"sell_order_id": 1}, {"buy_fee": -1},
                                    {"taker_side": "X"}, {"buy_order_id": 99}])
def test_impossible_trades_are_refused(db, change):
    for i in (1, 2):
        db.execute(insert(ExchangeOrder).values(**ORDER | {"sequence": i}))
    db.commit()
    refused(db, Trade, **TRADE | change)


@pytest.mark.parametrize("sql", [
    "UPDATE ex_portfolios SET cash = -1", "UPDATE ex_portfolios SET reserved = cash + 1",
    "UPDATE ex_positions SET quantity = -1", "UPDATE ex_positions SET reserved = quantity + 1"])
def test_money_and_shares_cannot_be_overspent(db, sql):
    with pytest.raises(IntegrityError):
        db.execute(text(sql))


def test_a_trader_is_a_user_or_a_bot(db):
    refused(db, Trader, kind="USER", name="X", user_id=None, created_at=1)
    refused(db, Trader, kind="BOT", name="X", user_id=1, created_at=1)
    refused(db, Trader, kind="USER", name="Again", user_id=1, created_at=1)


def test_book_index_serves_matching_order(db):
    plan = db.execute(text("EXPLAIN QUERY PLAN SELECT * FROM ex_orders WHERE status = 'OPEN' AND stock_id = 1 "
                           "AND side = 'SELL' ORDER BY limit_price, sequence")).all()
    assert "ex_orders_book" in str(plan) and "TEMP B-TREE" not in str(plan)


def test_waiting_orders_are_found_without_reading_old_ones(db):
    on_stock, by_trader = ExchangeOrder.stock_id == 1, ExchangeOrder.portfolio_id == 1
    for conditions, index in (((on_stock, by_trader), "ex_orders_waiting"), ((on_stock,), "ex_orders_book")):
        query = select(ExchangeOrder).where(*conditions, IS_OPEN).compile(db.bind, compile_kwargs={"literal_binds": True})
        assert index in str(db.execute(text(f"EXPLAIN QUERY PLAN {query}")).all())


def test_an_older_database_gets_new_indexes(tmp_path):
    url = f"sqlite:///{tmp_path / 'old.db'}"
    indexes = "SELECT name FROM sqlite_master WHERE type = 'index'"
    with make_sessions(url)() as s:
        s.execute(text("DROP INDEX ex_orders_waiting"))
        s.commit()
        assert "ex_orders_waiting" not in s.scalars(text(indexes)).all()
    with make_sessions(url)() as s:
        assert "ex_orders_waiting" in s.scalars(text(indexes)).all()


def test_definitions_are_valid_postgresql():
    dialect = postgresql.dialect()
    tables = [t for t in Base.metadata.sorted_tables if t.name.startswith("ex_")]
    sql = "\n".join(str(CreateTable(t).compile(dialect=dialect)) for t in tables)
    assert len(tables) == 11 and "order_id BIGINT" in sql and "id BIGSERIAL" in sql and "cash BIGINT" in sql
    book = next(i for t in tables for i in t.indexes if i.name == "ex_orders_book")
    assert "WHERE status = 'OPEN'" in str(CreateIndex(book).compile(dialect=dialect))
