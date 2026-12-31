import sqlite3
from datetime import datetime

import pytest
from sqlalchemy import func, select, text

from app.broker import charges
from app.config import IST
from app.db import make_sessions
from app.exchange.book import BUY, SELL
from app.exchange.bots import BOT_CASH, BOT_SHARES, HOUSE_BOTS, load_bots, open_exchange
from app.exchange.engine import CLOSING_WINDOW, Exchange, ExchangeError, season_end
from app.exchange.tables import ExchangeOrder, Portfolio, Position, Season
from app.exchange.views import ExchangeView
from test_exchange_app import App

SECOND = 10**6


class Game(App):
    def league(self, http=None, season=None):
        r = (http or self.http).get("/api/league" + (f"?season={season}" if season else ""))
        assert r.status_code == 200, r.text
        return r.json()

    def join(self, name, http=None):
        return (http or self.http).put("/api/league/name", json={"name": name})

    def finish_season(self):
        with self.ex.sessions() as db:
            self.now_us = self.ex.season(db).ends_at
        open_exchange(self.ex)
        self.bots[:] = load_bots(self.ex)
        self.bot = self.bots[0]
        self.bot.step()


@pytest.fixture
def game():
    g = Game()
    yield g
    g.audit()


def names(board):
    return [(r["rank"], r["name"]) for r in board["board"]]


@pytest.mark.parametrize("now, end", [
    ("2027-01-01 00:00:00", "2027-02-01"), ("2026-12-31 12:00:00", "2027-02-01"), ("2026-12-24 23:59:59", "2027-01-01"),
    ("2026-12-25 00:00:00", "2027-02-01"), ("2027-02-10 08:00:00", "2027-03-01"), ("2026-11-30 10:00:00", "2027-01-01")])
def test_seasons_end_with_a_month_and_last_at_least_a_week(now, end):
    time = lambda s: int(datetime.fromisoformat(s).replace(tzinfo=IST).timestamp()) * SECOND
    assert season_end(time(now)) == time(end)


def test_nobody_is_listed_until_they_join_and_trade(game):
    ravi = game.client("ravi@example.com")
    game.send("BUY", 10)
    game.send("BUY", 10, http=ravi)
    seen = game.league()
    assert seen["board"] == [] and seen["me"]["name"] is None and seen["me"]["rank"] is None
    assert seen["me"]["total"] == game.look()["account"]["total_value"]  # but you can see your own result

    assert names(game.join("Night Owl").json()) == [(1, "Night Owl")]
    other = game.league(ravi)
    assert names(other) == [(1, "Night Owl")] and not other["board"][0]["me"] and game.league()["board"][0]["me"]
    assert "Asha" not in str(other) and "example.com" not in str(other)  # the account's own name stays private
    assert set(other["board"][0]) == {"rank", "name", "total", "pct", "me"}

    third = game.client("dev@example.com")
    board = game.join("Dev", third).json()
    assert names(board) == [(1, "Night Owl")] and board["me"] == {"name": "Dev", "rank": None, "total": None, "pct": None}
    game.send("BUY", 1, 90, http=third)  # still waiting, so not a trade
    game.now_us += 5 * SECOND
    assert game.league(third)["me"]["rank"] is None


def test_ranking(game):
    players = [game.client(f"p{i}@example.com") for i in range(4)]
    for quantity, name, http in zip((500, 100, 100, 1), ("Most", "Zed", "Alpha", "Least"), players):
        game.join(name, http)
        assert game.send("BUY", quantity, http=http).json()["status"] == "FILLED"
        game.bot.step()
    game.now_us += 5 * SECOND
    board = game.league(players[0])
    price = game.look()["market"]["price"]
    totals = [r["total"] for r in board["board"]]
    assert totals == sorted(totals, reverse=True) and board["players"] == 4
    for http in players:
        account, me = game.look(http)["account"], game.league(http)["me"]
        assert me["total"] == account["total_value"] == round(account["cash"] + account["shares"] * price, 2)
        assert me["pct"] == round((me["total"] - 100000) / 1000, 2)


def test_equal_totals_share_a_place(game):
    with game.ex.sessions() as db:
        season = db.get(Season, 1)
    game.app.state.league._results = lambda *_: [
        {"trader": i, "name": n, "total": t, "pct": 0} for i, (n, t) in enumerate([("c", 5), ("B", 9), ("a", 9), ("d", 1)])]
    assert [(r["rank"], r["name"]) for r in game.app.state.league._ranked(None, season)] == [(1, "a"), (1, "B"), (3, "c"), (4, "d")]


def test_names(game):
    ravi = game.client("ravi@example.com")
    assert game.join("  Night   Owl ").json()["me"]["name"] == "Night Owl"
    assert game.join("NIGHT owl", ravi).status_code == 409
    assert game.join("Ｎight Owl", ravi).status_code == 409  # a wide N that only looks different
    assert game.join("Night OWL").status_code == 200  # your own name with other capitals
    assert game.join("राहुल 99", ravi).json()["me"]["name"] == "राहुल 99"
    for bad in ("", "ab", "x" * 21, "<b>hi</b>", "a@b.com", "a\u200bbc", "a\u202ebc", "...", "hi\U0001F600there", "   "):
        r = game.join(bad)
        assert r.status_code == 400 and "3 to 20" in r.json()["detail"], bad
    assert game.join("x" * 101).status_code == 422
    assert game.league()["me"]["name"] == "Night OWL"


def test_leaving(game):
    game.join("Night Owl")
    game.send("BUY", 10)
    game.now_us += 5 * SECOND
    assert game.league()["board"]
    assert game.http.delete("/api/league/name").json()["board"] == []  # at once, not in a few seconds
    game.join("Night Owl")
    game.finish_season()
    assert names(game.league(season=1)) == [(1, "Night Owl")]
    assert game.http.delete("/api/league/name").json()["me"]["name"] is None
    assert game.league(season=1)["board"] == [] and game.league(season=1)["me"]["total"]
    assert game.http.delete("/api/league/name").status_code == 200
    assert game.join("Night Owl", game.client("ravi@example.com")).status_code == 200  # the name is free again


def test_a_new_season(game):
    game.join("Night Owl")
    game.send("BUY", 400)
    game.bot.step()
    waiting = game.send("BUY", 100, 95).json()
    held = game.send("SELL", 50, 120).json()
    before, old = game.look(), game.ex.portfolio_of(1, "")
    old_bot = game.bot
    game.finish_season()

    after = game.look()
    assert after["market"]["season"]["number"] == before["market"]["season"]["number"] + 1 == 2
    assert after["market"]["season"]["ends_at"] > before["market"]["season"]["ends_at"]
    assert (after["market"]["price"], after["market"]["change"], after["market"]["trades"], after["market"]["high"]) == (100, 0, [], None)
    assert [x["price"] for x in after["market"]["sellers"]] == [100.1, 100.2, 100.3, 100.4, 100.5]
    assert (after["account"]["cash"], after["account"]["available_cash"], after["account"]["shares"], after["account"]["orders"]) == (100000, 100000, 0, [])
    assert game.http.get("/api/exchange/candles").json() == []

    with game.ex.sessions() as db:
        for order in (waiting, held):
            order = db.get(ExchangeOrder, order["id"])
            assert (order.status, order.reason) == ("CANCELLED", "The season ended")
        portfolio, position = db.get(Portfolio, old), db.get(Position, (old, game.bot.stock_id))
        average = round((300 * 10010 + 100 * 10020) / 400)  # not the last price, 100.20
        assert portfolio.final_value == portfolio.cash + 400 * average
        assert db.scalar(select(func.count()).select_from(Portfolio).where(Portfolio.final_value.is_(None))) == len(HOUSE_BOTS) + 1
        assert position.quantity == 400
    past = game.league(season=1)
    assert past["season"]["over"] and past["me"]["total"] == past["board"][0]["total"] == portfolio.final_value / 100
    now = game.league()
    assert (now["season"]["number"], now["season"]["over"], now["current"], now["board"], now["me"]["total"]) == (2, False, 2, [], None)

    # Anything still using the old season is turned away.
    for who in (old, old_bot.portfolio_id):
        for side in (BUY, SELL):
            with pytest.raises(ExchangeError, match="season has ended"):
                game.ex.place(who, game.bot.stock_id, side, 1)
    assert game.http.delete(f"/api/exchange/orders/{waiting['id']}").status_code == 404

    game.send("BUY", 10)
    game.now_us += 5 * SECOND
    assert names(game.league()) == [(1, "Night Owl")]
    assert game.look()["market"]["change"] == 0.1 and len(game.http.get("/api/exchange/candles").json()) == 1
    fresh = ExchangeView(game.ex, game.bot.stock_id)  # as after a restart
    assert fresh.market() == game.look()["market"]
    assert game.league(season=1) == past


def test_seasons_only_end_on_time(game):
    with game.ex.sessions() as db:
        end = game.ex.season(db).ends_at
    game.now_us = end - 1
    assert not game.ex.season_over()
    open_exchange(game.ex)
    assert game.look()["market"]["season"]["number"] == 1
    game.now_us = end
    assert game.ex.season_over()
    open_exchange(game.ex)
    open_exchange(game.ex)
    assert game.look()["market"]["season"]["number"] == 2 and not game.ex.season_over()


def test_the_closing_price_is_an_average_of_the_last_few_minutes(game):
    """A burst of buying in the last second barely moves anyone's final result."""
    game.send("BUY", 300)  # at 100.10, too early to count
    game.now_us += 2 * CLOSING_WINDOW
    whale = game.ex.add_trader("Whale", 10**10)
    game.bot.step()
    for _ in range(9):
        game.ex.place(whale, game.bot.stock_id, SELL if _ % 2 else BUY, 100)
    game.now_us += CLOSING_WINDOW - 1
    game.ex.place(whale, game.bot.stock_id, BUY, 100, 10500)
    with game.ex.sessions() as db:
        trades = db.execute(text("select price, quantity from ex_trades where sequence > 1")).all()
        price = round(sum(p * q for p, q in trades) / sum(q for _, q in trades))
        me = game.ex.portfolio_of(1, "")
        cash = db.get(Portfolio, me).cash
    game.finish_season()
    with game.ex.sessions() as db:
        assert db.get(Portfolio, me).final_value == cash + 300 * price


def test_a_failed_change_of_season_changes_nothing(game, monkeypatch):
    game.send("BUY", 10, 95)
    before = game.look()
    with game.ex.sessions() as db:
        game.now_us = game.ex.season(db).ends_at
    monkeypatch.setattr(game.ex, "_start_season", lambda db: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        open_exchange(game.ex)
    monkeypatch.undo()
    assert game.look()["account"] == before["account"] and game.look()["market"]["buyers"] == before["market"]["buyers"]
    game.finish_season()
    assert game.look()["market"]["season"]["number"] == 2


def test_a_quiet_season_and_unknown_seasons(game):
    game.look()  # opens a portfolio but never trades
    game.finish_season()
    game.finish_season()
    seen = game.league(season=2)
    assert seen["board"] == [] and seen["me"]["total"] is None and seen["current"] == 3
    assert game.http.get("/api/league?season=9").status_code == 404
    assert game.http.get("/api/league?season=0").status_code == 422
    with game.ex.sessions() as db:
        values = set(db.scalars(select(Portfolio.final_value).where(Portfolio.season_id == 2)))
    assert values == {BOT_CASH + BOT_SHARES * 10000}


def test_the_live_feed_moves_to_the_new_season(game):
    game.send("BUY", 10)
    with game.http.websocket_connect("ws://127.0.0.1/ws/exchange") as ws:
        assert ws.receive_json()["account"]["shares"] == 10
        game.finish_season()
        while (news := ws.receive_json())["market"]["season"]["number"] == 1:
            pass
        assert (news["account"]["shares"], news["account"]["cash"]) == (0, 100000)


def test_only_one_season_can_be_open(game):
    from sqlalchemy.exc import IntegrityError
    with game.ex.sessions() as db, pytest.raises(IntegrityError):
        db.add(Season(starts_at=1, ends_at=2))
        db.commit()


def test_a_database_from_before_seasons_is_upgraded(tmp_path):
    path = tmp_path / "old.db"
    sessions = make_sessions(f"sqlite:///{path}")
    ex = Exchange(sessions)
    stock = open_exchange(ex)
    maker = load_bots(ex)[0]
    maker.step()
    whale = ex.add_trader("Whale", 10**9)
    ex.place(whale, stock, BUY, 50)
    ex.place(whale, stock, BUY, 50, 9000)
    sessions.kw["bind"].dispose()
    # Put the table back the way it was.
    db = sqlite3.connect(path)
    db.executescript("""
        PRAGMA foreign_keys=OFF; BEGIN;
        CREATE TABLE old (id INTEGER NOT NULL PRIMARY KEY, trader_id INTEGER NOT NULL UNIQUE REFERENCES ex_traders (id),
            starting_cash BIGINT NOT NULL, cash BIGINT NOT NULL, reserved BIGINT NOT NULL, created_at BIGINT NOT NULL);
        INSERT INTO old SELECT id, trader_id, starting_cash, cash, reserved, created_at FROM ex_portfolios;
        DROP TABLE ex_portfolios; ALTER TABLE old RENAME TO ex_portfolios; DROP TABLE ex_seasons; DROP TABLE ex_players; COMMIT;""")
    columns = "id, trader_id, starting_cash, cash, reserved, created_at"
    everything = lambda: [db.execute(q).fetchall() for q in (
        f"SELECT {columns} FROM ex_portfolios ORDER BY id", "SELECT * FROM ex_positions", "SELECT * FROM ex_orders", "SELECT * FROM ex_trades")]
    before = everything()

    ex = Exchange(make_sessions(f"sqlite:///{path}"))
    assert open_exchange(ex) == stock
    assert everything() == before
    assert db.execute("SELECT DISTINCT season_id, final_value FROM ex_portfolios").fetchall() == [(1, None)]
    assert db.execute("SELECT count(*) FROM sqlite_master WHERE name = 'ex_portfolios_by_trader'").fetchone() == (1,)
    with ex.sessions() as s:
        assert s.scalar(text("PRAGMA foreign_keys")) == 1
    assert ex.place(whale, stock, SELL, 50).status == "FILLED"
    ex.clock = lambda: 4 * 10**15
    open_exchange(ex)
    assert db.execute("SELECT count(*) FROM ex_seasons").fetchone() == (2,)
    db.close()
