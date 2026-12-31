"""Brings a database from before seasons up to date. New databases never need this."""
from sqlalchemy import inspect
from sqlalchemy.schema import CreateIndex, CreateTable

from .tables import Portfolio

OLD = "id, trader_id, starting_cash, cash, reserved, created_at"


def add_seasons(engine, now: int, ends_at: int) -> None:
    """Put every existing portfolio in season 1. All of it happens, or none of it."""
    if "season_id" in {column["name"] for column in inspect(engine).get_columns("ex_portfolios")}:
        return
    create = str(CreateTable(Portfolio.__table__).compile(engine)).replace("ex_portfolios", "ex_portfolios_new", 1)
    with engine.connect() as connection:
        db = connection.connection.driver_connection
        # SQLite can't change a table's rules, so the table is rebuilt, as its manual describes.
        db.execute("PRAGMA foreign_keys=OFF")
        try:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO ex_seasons (id, starts_at, ends_at, status, after_trade) "
                       "SELECT 1, coalesce(min(created_at), ?), ?, 'OPEN', 0 FROM ex_portfolios", (now, ends_at))
            db.execute(create)
            db.execute(f"INSERT INTO ex_portfolios_new ({OLD}, season_id) SELECT {OLD}, 1 FROM ex_portfolios")
            db.execute("DROP TABLE ex_portfolios")
            db.execute("ALTER TABLE ex_portfolios_new RENAME TO ex_portfolios")
            for index in Portfolio.__table__.indexes:  # these went with the old table
                db.execute(str(CreateIndex(index).compile(engine)))
            if broken := db.execute("PRAGMA foreign_key_check").fetchall():
                raise RuntimeError(f"Adding seasons would break links between tables: {broken[:5]}")
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.execute("PRAGMA foreign_keys=ON")
