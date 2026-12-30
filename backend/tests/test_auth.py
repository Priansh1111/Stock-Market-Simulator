import jwt
import pytest
from sqlalchemy import select
from starlette.websockets import WebSocketDisconnect

from app.auth import Auth, AuthError, load_secret
from app.db import LoginSession, User
from test_simulator import PASSWORD, Sim

WS = "ws://127.0.0.1/ws/quotes"


@pytest.fixture
def sim():
    return Sim()


def login(http, password=PASSWORD, email="asha@example.com"):
    return http.post("/api/auth/login", json={"email": email, "password": password})


def register(http, **changes):
    body = {"name": "Ravi", "email": "ravi@example.com", "password": PASSWORD} | changes
    return http.post("/api/auth/register", json=body)


def test_every_endpoint_except_login_and_register_needs_a_login(sim):
    sim.app.openapi_url = "/openapi.json"
    guest, seen = sim.client(), set()
    for path, methods in sim.app.openapi()["paths"].items():
        for method in methods:
            if path in ("/api/auth/login", "/api/auth/register"):
                continue
            url = path.replace("{symbol}", "TCS").replace("{order_id}", "1").replace("{lesson_id}", "risk")
            assert guest.request(method, url, json={}).status_code == 401, (method, path)
            seen.add(path)
    assert {"/api/portfolio", "/api/orders", "/api/stocks", "/api/progress", "/api/daily"} <= seen
    with pytest.raises(WebSocketDisconnect) as e, guest.websocket_connect(WS) as ws:
        ws.receive_json()
    assert e.value.code == 4401


def test_password_is_stored_only_as_an_argon2id_hash(sim):
    with sim.auth.sessions() as db:
        user = db.scalar(select(User))
    assert user.password_hash.startswith("$argon2id$")
    assert PASSWORD not in repr(vars(user))
    assert set(sim.http.get("/api/auth/me").json()) == {"id", "name", "email"}


def test_cookie_is_locked_down(sim):
    header = login(sim.client()).headers["set-cookie"].lower()
    assert "httponly" in header and "samesite=strict" in header


def test_login_logout(sim):
    http = sim.client()
    assert login(http, email=" ASHA@Example.com ").json()["name"] == "Asha"
    token = http.cookies["session"]
    assert http.post("/api/auth/logout", json={}).status_code == 200
    assert "session" not in http.cookies
    # A copied token is useless once its session has ended.
    assert sim.auth.identify(token) is None
    assert sim.http.get("/api/auth/me").status_code == 200  # the other device stays in


def test_logout_everywhere(sim):
    other = sim.client()
    login(other)
    other.post("/api/auth/logout", json={"everywhere": True})
    assert sim.http.get("/api/auth/me").status_code == 401


def test_wrong_email_and_wrong_password_look_the_same(sim):
    a = login(sim.client(), password="not the password")
    b = login(sim.client(), email="nobody@example.com")
    assert (a.status_code, a.json()) == (b.status_code, b.json()) == (401, {"detail": "Wrong email or password"})


def test_guessing_is_limited_then_allowed_again(sim):
    http = sim.client()
    assert [login(http, password=f"wrong guess {i}").status_code for i in range(6)] == [401] * 5 + [429]
    blocked = login(http)
    assert blocked.status_code == 429 and int(blocked.headers["retry-after"]) > 0
    sim.real_now += 901
    assert login(http).status_code == 200


def test_successful_logins_do_not_use_up_attempts(sim):
    assert {login(sim.client()).status_code for _ in range(8)} == {200}


def test_forged_and_expired_tokens(sim):
    good = sim.http.cookies["session"]
    claims = jwt.decode(good, options={"verify_signature": False})
    forged = [jwt.encode(claims, "x" * 40, algorithm="HS256"), jwt.encode(claims, None, algorithm="none"),
              jwt.encode(claims | {"sub": "2"}, "s" * 40, algorithm="HS256"),
              jwt.encode({"sub": "1"}, "s" * 40, algorithm="HS256"), good[:-3] + "abc", "junk", ""]
    assert [sim.auth.identify(t) for t in forged] == [None] * len(forged)
    assert sim.auth.identify(good)
    sim.real_now += 7 * 86400
    assert sim.auth.identify(good) is None


def test_registration_rules(sim):
    http = sim.client()
    for changes in ({"email": "nope"}, {"password": "short"}, {"password": "password123"},
                    {"password": "aaaaaaaaaaaa"}, {"name": "   "}, {"password": "x" * 129}):
        r = register(http, **changes)
        assert r.status_code == 400 and isinstance(r.json()["detail"], str), changes
    assert register(http, email="ASHA@example.com").status_code == 409
    assert register(http).status_code == 201


def test_invalid_requests_never_echo_the_password(sim):
    r = sim.client().post("/api/auth/login", json={"password": "my secret words"})
    assert r.status_code == 422 and "my secret words" not in r.text


def test_change_password_logs_out_other_devices(sim):
    other = sim.client()
    login(other)
    change = lambda current, new: sim.http.post("/api/auth/password", json={"current": current, "new": new})
    assert change("wrong password", "purple kite 77 door").status_code == 400
    assert change(PASSWORD, "short").status_code == 400
    assert change(PASSWORD, "purple kite 77 door").status_code == 200
    assert sim.http.get("/api/auth/me").status_code == 200
    assert other.get("/api/auth/me").status_code == 401
    assert login(sim.client()).status_code == 401
    assert login(sim.client(), password="purple kite 77 door").status_code == 200


def test_server_side_reset(sim):
    with pytest.raises(AuthError):
        sim.auth.reset_password("nobody@example.com", "purple kite 77 door")
    sim.auth.reset_password("asha@example.com", "purple kite 77 door")
    assert sim.http.get("/api/auth/me").status_code == 401
    assert login(sim.client(), password="purple kite 77 door").status_code == 200


def test_users_cannot_see_or_touch_each_other(sim):
    ravi = sim.client("ravi@example.com")
    sim.order("BUY", 5)
    waiting = sim.order("BUY", 1, 90).json()["id"]
    sim.http.post("/api/lessons/risk/quiz", json={"answers": [2, 0, 1]})
    assert ravi.get("/api/portfolio").json()["holdings"] == []
    assert ravi.get("/api/orders").json() == []
    assert ravi.get("/api/progress").json()["xp"] == 0
    assert ravi.delete(f"/api/orders/{waiting}").status_code == 404
    ravi.post("/api/portfolio/reset", json={"starting_cash": 500})
    assert sim.portfolio()["holdings"][0]["quantity"] == 5


def test_other_websites_cannot_send_requests(sim):
    evil = {"origin": "http://evil.example"}
    order = {"symbol": "TCS", "side": "BUY", "quantity": 1}
    assert sim.http.post("/api/orders", json=order, headers=evil).status_code == 403
    assert sim.http.post("/api/orders", json=order, headers={"origin": "http://127.0.0.1:9999"}).status_code == 403
    assert sim.http.post("/api/orders", json=order, headers={"origin": "http://127.0.0.1"}).status_code == 201
    with pytest.raises(WebSocketDisconnect), sim.http.websocket_connect(WS, headers=evil) as ws:
        ws.receive_json()
    assert sim.http.get("/api/auth/me", headers={"host": "evil.example"}).status_code == 400


def test_headers_and_size_limit(sim):
    page = sim.http.get("/")
    assert "script-src" not in page.headers["content-security-policy"]  # falls back to 'self'
    assert "unsafe-inline" not in page.headers["content-security-policy"]
    assert page.headers["x-frame-options"] == "DENY"
    assert sim.http.get("/api/portfolio").headers["cache-control"] == "no-store"
    assert login(sim.client(), password="x" * 70_000).status_code == 413
    assert sim.http.get("/docs").status_code == 404


def test_secret_is_created_once(tmp_path, monkeypatch):
    monkeypatch.setattr("app.auth.SECRET_PATH", tmp_path / "jwt.key")
    monkeypatch.delenv("SIMULATOR_JWT_SECRET", raising=False)
    first = load_secret()
    assert len(first) == 64 and load_secret() == first
    monkeypatch.setenv("SIMULATOR_JWT_SECRET", "short")
    with pytest.raises(RuntimeError):
        load_secret()


def test_expired_sessions_are_cleaned_up(sim):
    sim.real_now += 8 * 86400
    login(sim.client())
    with sim.auth.sessions() as db:
        assert len(db.scalars(select(LoginSession)).all()) == 1
