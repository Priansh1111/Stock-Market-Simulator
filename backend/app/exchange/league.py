"""The league: who has done best with the same starting cash this season.

Nobody is listed until they choose a league name, and only that name is shown to others.
"""
import unicodedata

from sqlalchemy import exists, select
from sqlalchemy.exc import IntegrityError

from .engine import Exchange, ExchangeError
from .tables import ExchangeOrder, Player, Portfolio, Position, Season
from .views import SECOND, ExchangeView

SHOWN = 50  # places on the leaderboard
FRESH = 3 * SECOND  # how long everyone shares one calculation of the standings


def clean_name(raw: str) -> str:
    name = " ".join(unicodedata.normalize("NFKC", raw).split())
    # Letters (with their accents or vowel signs) and digits in any script, but nothing invisible.
    if not 3 <= len(name) <= 20 or not name[0].isalnum() or any(
            unicodedata.category(c)[0] not in "LMN" and c not in " _-." for c in name):
        raise ExchangeError("Use 3 to 20 letters or numbers. Spaces, dots, hyphens and underscores are fine too.")
    return name


class League:
    def __init__(self, exchange: Exchange, view: ExchangeView):
        self.exchange, self.view = exchange, view
        self.cached = (None, None)

    def join(self, portfolio_id: int, raw: str) -> None:
        """Appear on the leaderboard under this name, or change it."""
        name = clean_name(raw)
        try:
            with self.exchange.lock, self.exchange.sessions.begin() as db:
                me = db.get(Portfolio, portfolio_id).trader_id
                player = db.get(Player, me) or Player(trader_id=me, joined_at=self.exchange.clock())
                player.name, player.key = name, name.casefold()
                db.add(player)
        except IntegrityError:
            raise ExchangeError("Someone already uses that name. Try another one.", 409) from None
        self.cached = (None, None)

    def leave(self, portfolio_id: int) -> None:
        """Disappear from every season's leaderboard. Trading carries on as before."""
        with self.exchange.lock, self.exchange.sessions.begin() as db:
            if player := db.get(Player, db.get(Portfolio, portfolio_id).trader_id):
                db.delete(player)
        self.cached = (None, None)

    def standings(self, portfolio_id: int, number: int | None = None) -> dict:
        """The leaderboard of one season, the current one by default, and the user's own place."""
        with self.exchange.lock, self.exchange.sessions() as db:
            current = self.exchange.season(db)
            season = db.get(Season, number) if number else current
            if not season:
                raise ExchangeError("There is no such season", 404)
            key = (season.id, self.exchange.clock() // FRESH)
            if self.cached[0] != key:
                self.cached = key, self._ranked(db, season)
            ranked = self.cached[1]
            trader = db.get(Portfolio, portfolio_id).trader_id
            player = db.get(Player, trader)
            mine = next((r for r in ranked if r["trader"] == trader), None)
            if not mine:
                found = self._results(db, season, Portfolio.trader_id == trader)
                mine = found[0] if found else None
        show = lambda r: {"rank": r["rank"], "name": r["name"], "total": r["total"] / 100, "pct": r["pct"],
                          "me": r["trader"] == trader}
        return {
            "season": {"number": season.id, "starts_at": season.starts_at // SECOND,
                       "ends_at": (season.ended_at or season.ends_at) // SECOND, "over": season.status == "ENDED"},
            "current": current.id, "players": len(ranked), "board": [show(r) for r in ranked[:SHOWN]],
            "me": {"name": player.name if player else None, "rank": mine and mine.get("rank"),
                   "total": mine and mine["total"] / 100, "pct": mine and mine["pct"]},
        }

    def _ranked(self, db, season: Season) -> list[dict]:
        rows = sorted(self._results(db, season, Player.name.is_not(None)), key=lambda r: (-r["total"], r["name"].casefold()))
        for place, row in enumerate(rows, 1):  # equal totals share a place
            above = rows[place - 2] if place > 1 else None
            row["rank"] = above["rank"] if above and above["total"] == row["total"] else place
        return rows

    def _results(self, db, season: Season, who) -> list[dict]:
        """What users who traded this season have, or had when it ended."""
        price = round(self.view.market()["price"] * 100) if season.status == "OPEN" else 0
        traded = exists().where(ExchangeOrder.portfolio_id == Portfolio.id, ExchangeOrder.filled > 0)
        rows = db.execute(
            select(Portfolio.trader_id, Player.name, Portfolio.starting_cash, Portfolio.cash, Portfolio.final_value, Position.quantity)
            .outerjoin(Player, Player.trader_id == Portfolio.trader_id)
            .outerjoin(Position, (Position.portfolio_id == Portfolio.id) & (Position.stock_id == self.view.stock_id))
            .where(Portfolio.season_id == season.id, traded, who))
        results = []
        for trader, name, start, cash, final, shares in rows:
            total = final if final is not None else cash + (shares or 0) * price
            results.append({"trader": trader, "name": name, "total": total, "pct": round((total - start) * 100 / start, 2)})
        return results
