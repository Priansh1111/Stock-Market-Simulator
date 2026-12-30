"""Missions, lessons, badges, XP and the learning streak.

Every reward is one row in `awards` with a unique key, so it can be earned only once.
Nothing here pays for profit or for the number of trades. Awards belong to the user,
not the portfolio, so starting over keeps them.
"""
import json
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from .broker import Broker, BrokerError
from .config import CONTENT_PATH, INSTRUMENTS, IST, LAG_DAYS
from .db import Account, Award, Order

CONTENT = json.loads(CONTENT_PATH.read_text(encoding="utf-8"))
LESSONS = {l["id"]: l for l in CONTENT["lessons"]}
DAILY = CONTENT["daily"]

LESSON_XP, DAILY_RIGHT_XP, DAILY_TRY_XP = 50, 10, 5
LEVELS = [(0, "Newcomer"), (100, "Learner"), (250, "Explorer"), (450, "Planner"),
          (700, "Strategist"), (1000, "Mentor")]

# id: (title, what to do, why it matters, XP)
MISSIONS = {
    "first_buy": ("Buy your first share", "Buy any stock, even one share.",
                  "You'll see how price and charges make up what you pay.", 50),
    "first_limit": ("Name your price", "Place a limit order.",
                    "Limits stop you paying more than you meant to.", 50),
    "cancel": ("Change your mind", "Cancel an order that is still waiting.",
               "An order isn't final until it fills.", 25),
    "plan_exit": ("Plan your exit", "Place a limit sell for a stock you own.",
                  "Deciding your selling price early keeps feelings out of it.", 75),
    "first_sell": ("Complete a round trip", "Sell shares you own.",
                   "Unrealised profit or loss becomes realised when you sell.", 50),
    "three_sectors": ("Spread out", "Own stocks from 3 different sectors at once.",
                      "One sector's bad news then can't hit everything you own.", 100),
    "cushion": ("Keep a cushion", "Own 3 or more stocks with at least 20% of your total in cash.",
                "Cash means you're never forced to sell at a bad time.", 75),
}
BADGES = {
    "diversified": ("Diversified", "Own 5 stocks across 4 sectors, none above 30% of your total."),
    "steady": ("Steady hands", "Hold a stock through a 3% dip below your cost until it recovers."),
    "long_view": ("Long view", "Hold the same stock for 7 days."),
    "sharp": ("Sharp mind", "Pass 3 lessons with full marks on the passing try."),
    "scholar": ("Scholar", "Pass every lesson."),
    "week": ("Week of learning", "Reach a 7-day learning streak."),
}


def streaks(days: set[date], today: date) -> tuple[int, int]:
    """(current, best). Today not being done yet doesn't break a streak."""
    best = run = 0
    previous = None
    for d in sorted(days):
        run = run + 1 if previous and d - previous == timedelta(days=1) else 1
        best, previous = max(best, run), d
    current = run if previous and today - previous <= timedelta(days=1) else 0
    return current, best


class Progress:
    def __init__(self, broker: Broker):
        self.broker = broker
        self.market = broker.market
        self.sessions = broker.sessions

    def _now(self) -> int:
        return self.market.clock() + LAG_DAYS * 86400  # streaks use the real calendar

    def _today(self) -> date:
        return datetime.fromtimestamp(self._now(), IST).date()

    def _give(self, db, user_id: int, key: str, xp: int, detail: int | None = None) -> bool:
        """True only the first time."""
        done = db.execute(insert(Award).values(
            user_id=user_id, key=key, xp=xp, detail=detail, earned_at=self._now()
        ).on_conflict_do_nothing())
        return done.rowcount == 1

    @staticmethod
    def _awards(db, user_id: int) -> dict[str, Award]:
        return {a.key: a for a in db.scalars(select(Award).where(Award.user_id == user_id))}

    @staticmethod
    def _learning_days(awards: dict[str, Award]) -> set[date]:
        return {datetime.fromtimestamp(a.earned_at, IST).date() for k, a in awards.items()
                if k.startswith(("lesson:", "daily:"))}

    # --- what has been achieved -------------------------------------------
    def _mission_state(self, orders: list[Order], portfolio: dict) -> dict[str, tuple[int, int]]:
        """mission id -> (done so far, needed)"""
        filled = [o for o in orders if o.status == "FILLED"]
        holdings = portfolio["holdings"]
        sectors = {INSTRUMENTS[h["symbol"]][2] for h in holdings}
        has = lambda items: (int(any(items)), 1)
        return {
            "first_buy": has(o.side == "BUY" for o in filled),
            "first_limit": has(o.type == "LIMIT" for o in orders),
            "cancel": has(o.reason == "Cancelled by you" for o in orders),
            "plan_exit": has(o.type == "LIMIT" and o.side == "SELL" for o in orders),
            "first_sell": has(o.side == "SELL" for o in filled),
            "three_sectors": (min(len(sectors), 3), 3),
            "cushion": has([len(holdings) >= 3
                            and portfolio["cash"] >= 0.2 * portfolio["total_value"]]),
        }

    def _badge_checks(self, orders: list[Order], portfolio: dict, awards: dict[str, Award]) -> dict:
        holdings = portfolio["holdings"]
        lessons = [a for k, a in awards.items() if k.startswith("lesson:")]
        passed = {k.removeprefix("lesson:") for k in awards if k.startswith("lesson:")}
        return {
            "diversified": lambda: len(holdings) >= 5
            and len({INSTRUMENTS[h["symbol"]][2] for h in holdings}) >= 4
            and max(h["value"] for h in holdings) <= 0.3 * portfolio["total_value"],
            "steady": lambda: any(self._recovered(h, orders) for h in holdings),
            "long_view": lambda: any(self.market.clock() - self._held_since(h["symbol"], orders)
                                     >= 7 * 86400 for h in holdings),
            "sharp": lambda: sum(a.detail == 100 for a in lessons) >= 3,
            "scholar": lambda: passed >= set(LESSONS),
            "week": lambda: streaks(self._learning_days(awards), self._today())[1] >= 7,
        }

    @staticmethod
    def _fills(symbol: str, orders: list[Order]) -> list[Order]:
        return sorted((o for o in orders if o.symbol == symbol and o.status == "FILLED"),
                      key=lambda o: (o.filled_at, o.id))

    def _held_since(self, symbol: str, orders: list[Order]) -> int:
        quantity, since = 0, self.market.clock()
        for o in self._fills(symbol, orders):
            if quantity == 0:
                since = o.filled_at
            quantity += o.quantity if o.side == "BUY" else -o.quantity
        return since

    def _recovered(self, holding: dict, orders: list[Order]) -> bool:
        """Dipped 3% below cost, then came back, since the position last changed."""
        fills = self._fills(holding["symbol"], orders)
        if not fills:
            return False
        cost, dipped = holding["avg_cost"] * 100, False
        for _, _, low, high in self.market.segments(holding["symbol"], fills[-1].filled_at,
                                                    self.market.clock()):
            if dipped and high >= cost:
                return True
            dipped = dipped or low <= cost * 0.97
        return False

    # --- API --------------------------------------------------------------
    def summary(self, user_id: int) -> dict:
        """Award anything newly earned (listed in `new`) and describe all progress."""
        with self.broker.lock:
            portfolio = self.broker.portfolio(user_id)
            with self.sessions.begin() as db:
                rows = db.execute(select(Order, Account.active).join(
                    Account, Account.id == Order.account_id).where(Account.user_id == user_id)).all()
                ever = [o for o, _ in rows]
                current = [o for o, active in rows if active]
                awards, new = self._awards(db, user_id), []
                state = self._mission_state(ever, portfolio)
                for mid, (title, _, _, xp) in MISSIONS.items():
                    have, need = state[mid]
                    if f"mission:{mid}" not in awards and have >= need \
                            and self._give(db, user_id, f"mission:{mid}", xp):
                        new.append({"kind": "mission", "title": title, "xp": xp})
                for bid, check in self._badge_checks(current, portfolio, awards).items():
                    if f"badge:{bid}" not in awards and check() \
                            and self._give(db, user_id, f"badge:{bid}", 0):
                        new.append({"kind": "badge", "title": BADGES[bid][0], "xp": 0})
                awards = self._awards(db, user_id)

        xp, today = sum(a.xp for a in awards.values()), self._today()
        n = max(i for i, (floor, _) in enumerate(LEVELS) if xp >= floor)
        days = self._learning_days(awards)
        current_streak, best = streaks(days, today)
        return {
            "xp": xp,
            "level": {"number": n + 1, "name": LEVELS[n][1], "floor": LEVELS[n][0],
                      "next": LEVELS[n + 1][0] if n + 1 < len(LEVELS) else None},
            "streak": {"current": current_streak, "best": best, "today": today in days,
                       "week": [{"date": d.isoformat(), "done": d in days} for d in
                                (today - timedelta(days=i) for i in range(6, -1, -1))]},
            "missions": [{"id": m, "title": t, "task": task, "why": why, "xp": x,
                          "done": f"mission:{m}" in awards, "have": state[m][0], "need": state[m][1]}
                         for m, (t, task, why, x) in MISSIONS.items()],
            "badges": [{"id": b, "title": t, "how": how, "earned": f"badge:{b}" in awards}
                       for b, (t, how) in BADGES.items()],
            "lessons": [{"id": l["id"], "title": l["title"], "minutes": l["minutes"],
                         "xp": LESSON_XP, "done": f"lesson:{l['id']}" in awards}
                        for l in LESSONS.values()],
            "daily": self._daily(awards.get(f"daily:{today}"), today),
            "new": new,
        }

    @staticmethod
    def _daily(answered: Award | None, today: date) -> dict:
        q = DAILY[today.toordinal() % len(DAILY)]
        out = {"question": q["q"], "options": q["options"], "answered": answered is not None}
        if answered:
            out |= {"choice": answered.detail, "answer": q["answer"], "why": q["why"],
                    "correct": answered.detail == q["answer"]}
        return out

    def answer_daily(self, user_id: int, choice: int) -> dict:
        today = self._today()
        q = DAILY[today.toordinal() % len(DAILY)]
        if not 0 <= choice < len(q["options"]):
            raise BrokerError("Pick one of the answers")
        xp = DAILY_RIGHT_XP if choice == q["answer"] else DAILY_TRY_XP
        with self.broker.lock, self.sessions.begin() as db:
            if not self._give(db, user_id, f"daily:{today}", xp, choice):
                raise BrokerError("You've already answered today's question", 409)
        return {"correct": choice == q["answer"], "xp": xp}

    @staticmethod
    def lesson(lesson_id: str) -> dict:
        l = LESSONS.get(lesson_id)
        if not l:
            raise BrokerError("Lesson not found", 404)
        # The answers stay on the server.
        return {k: l[k] for k in ("id", "title", "minutes", "body")} | {
            "questions": [{"q": q["q"], "options": q["options"]} for q in l["questions"]]}

    def grade(self, user_id: int, lesson_id: str, answers: list[int]) -> dict:
        self.lesson(lesson_id)
        questions = LESSONS[lesson_id]["questions"]
        if len(answers) != len(questions):
            raise BrokerError("Answer every question first")
        right = [a == q["answer"] for a, q in zip(answers, questions)]
        score = sum(right)
        passed = score * 3 >= len(questions) * 2
        xp = 0
        if passed:
            with self.broker.lock, self.sessions.begin() as db:
                if self._give(db, user_id, f"lesson:{lesson_id}", LESSON_XP,
                              round(score * 100 / len(questions))):
                    xp = LESSON_XP
        # After a failed try, say which were wrong but leave the answers to be found.
        return {"score": score, "total": len(questions), "passed": passed, "xp": xp,
                "results": [{"correct": ok, "answer": q["answer"] if passed else None,
                             "why": q["why"] if passed or ok else None}
                            for ok, q in zip(right, questions)]}
