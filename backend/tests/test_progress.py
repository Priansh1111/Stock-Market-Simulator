from datetime import date, timedelta

import pytest

from app.market import Series
from app.progress import CONTENT, DAILY, LESSONS, streaks
from test_simulator import BARS, DAILY as DAILY_BARS, Sim, at


@pytest.fixture
def sim():
    s = Sim()
    for sym in ("RELIANCE", "HDFCBANK", "ITC", "MARUTI"):
        s.market.series[sym] = Series(BARS, DAILY_BARS)
    return s


def progress(sim):
    return sim.http.get("/api/progress").json()


def done(sim):
    p = progress(sim)
    return ({m["id"] for m in p["missions"] if m["done"]}, {b["id"] for b in p["badges"] if b["earned"]})


def answers(lesson, wrong=0):
    return [(q["answer"] + (i < wrong)) % len(q["options"]) for i, q in enumerate(LESSONS[lesson]["questions"])]


def quiz(sim, lesson, wrong=0):
    return sim.http.post(f"/api/lessons/{lesson}/quiz", json={"answers": answers(lesson, wrong)}).json()


def daily_answer(sim):
    today = date.fromisoformat(progress(sim)["streak"]["week"][-1]["date"])
    return DAILY[today.toordinal() % len(DAILY)]["answer"]


def test_content_is_well_formed():
    for q in CONTENT["daily"] + [q for l in CONTENT["lessons"] for q in l["questions"]]:
        assert 0 <= q["answer"] < len(q["options"]) and q["why"]
        assert len(set(q["options"])) == len(q["options"])


def test_missions_pay_once_and_survive_a_reset(sim):
    assert progress(sim)["xp"] == 0
    sim.order("BUY", 1)
    p = progress(sim)
    assert p["new"] == [{"kind": "mission", "title": "Buy your first share", "xp": 50}]
    sim.order("BUY", 1)
    sim.http.post("/api/portfolio/reset", json={"starting_cash": 5000})
    sim.order("BUY", 1)
    p = progress(sim)
    assert (p["xp"], p["new"]) == (50, [])


def test_order_missions(sim):
    oid = sim.order("BUY", 1, 90).json()["id"]
    assert done(sim)[0] == {"first_limit"}
    sim.http.delete(f"/api/orders/{oid}")
    sim.order("BUY", 2)
    sim.order("SELL", 1, 500)
    assert done(sim)[0] == {"first_limit", "cancel", "first_buy", "plan_exit"}
    sim.order("SELL", 1)
    assert "first_sell" in done(sim)[0]


def test_a_reset_does_not_count_as_cancelling(sim):
    sim.order("BUY", 1, 90)
    sim.http.post("/api/portfolio/reset", json={"starting_cash": 5000})
    assert "cancel" not in done(sim)[0]


def test_spreading_out(sim):
    for sym in ("TCS", "RELIANCE"):
        sim.order("BUY", 10, symbol=sym)
    p = progress(sim)
    assert next(m for m in p["missions"] if m["id"] == "three_sectors")["have"] == 2
    sim.order("BUY", 10, symbol="HDFCBANK")
    missions, badges = done(sim)
    assert {"three_sectors", "cushion"} <= missions and "diversified" not in badges
    sim.order("BUY", 10, symbol="ITC")
    sim.order("BUY", 10, symbol="MARUTI")
    assert "diversified" in done(sim)[1]


def test_concentrated_portfolio_is_not_diversified(sim):
    sim.order("BUY", 500)
    for sym in ("RELIANCE", "HDFCBANK", "ITC", "MARUTI"):
        sim.order("BUY", 10, symbol=sym)
    assert "diversified" not in done(sim)[1]


def test_steady_hands_needs_the_dip_and_the_recovery(sim):
    sim.order("BUY", 1)
    sim.now = at(25, 9, 19)  # down at 92
    assert "steady" not in done(sim)[1]
    sim.now = at(25, 9, 21)  # back to 118
    assert "steady" in done(sim)[1]


def test_steady_hands_ignores_dips_before_buying(sim):
    sim.now = at(25, 9, 19)
    sim.order("BUY", 1)
    sim.now = at(26, 12, 0)
    assert "steady" not in done(sim)[1]


def test_long_view_restarts_after_selling_out(sim):
    sim.order("BUY", 1)
    sim.now = at(26, 9, 16)
    sim.order("SELL", 1)
    sim.order("BUY", 1)
    sim.now = at(25, 9, 15) + 7 * 86400 + 60
    assert "long_view" not in done(sim)[1]
    sim.now += 86400
    assert "long_view" in done(sim)[1]


def test_lesson_hides_answers_and_pays_once(sim):
    lesson = sim.http.get("/api/lessons/risk").json()
    assert all(set(q) == {"q", "options"} for q in lesson["questions"])
    failed = quiz(sim, "risk", wrong=2)
    assert not failed["passed"] and failed["xp"] == 0
    assert all(r["answer"] is None for r in failed["results"])
    assert quiz(sim, "risk")["xp"] == 50
    assert quiz(sim, "risk")["xp"] == 0
    assert sim.http.post("/api/lessons/risk/quiz", json={"answers": [0]}).status_code == 400
    assert sim.http.get("/api/lessons/nope").status_code == 404


def test_lesson_badges(sim):
    for i, lesson in enumerate(LESSONS):
        quiz(sim, lesson, wrong=int(i < len(LESSONS) - 3))
    p = progress(sim)
    assert {b["id"] for b in p["badges"] if b["earned"]} == {"sharp", "scholar"}
    assert p["level"]["name"] == "Explorer" and p["xp"] == 400


def test_daily_question_once_a_day(sim):
    d = progress(sim)["daily"]
    assert not d["answered"] and "answer" not in d
    right = daily_answer(sim)
    assert sim.http.post("/api/daily", json={"choice": 99}).status_code == 400
    assert sim.http.post("/api/daily", json={"choice": right}).json() == {"correct": True, "xp": 10}
    assert sim.http.post("/api/daily", json={"choice": right}).status_code == 409
    assert progress(sim)["daily"]["correct"] is True


def test_week_streak_badge_and_break(sim):
    for _ in range(7):
        sim.http.post("/api/daily", json={"choice": 0})
        sim.now += 86400
    p = progress(sim)  # day 8, not answered yet: the streak is still alive
    assert (p["streak"]["current"], p["streak"]["today"]) == (7, False)
    assert "week" in {b["id"] for b in p["badges"] if b["earned"]}
    sim.now += 86400
    s = progress(sim)["streak"]
    assert (s["current"], s["best"]) == (0, 7)


def test_streak_maths():
    d = date(2026, 12, 30)
    days = lambda *back: {d - timedelta(days=b) for b in back}
    assert streaks(set(), d) == (0, 0)
    assert streaks(days(0), d) == (1, 1)
    assert streaks(days(1, 2, 5, 6, 7), d) == (2, 3)
    assert streaks(days(2, 3), d) == (0, 2)


def test_trading_alone_never_builds_a_streak(sim):
    sim.order("BUY", 1)
    assert progress(sim)["streak"]["current"] == 0
