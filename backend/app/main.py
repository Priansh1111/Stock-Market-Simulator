import asyncio
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import (APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket,
                     WebSocketDisconnect)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, model_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import feed
from .auth import Auth, AuthError
from .broker import Broker, BrokerError
from .coach import facts
from .coach.coach import Coach
from .coach.ollama import CoachUnavailable, Ollama
from .config import (DB_PATH, FRONTEND_DIR, HOSTS, HTTPS, INSTRUMENTS, IST, LAG_DAYS, REFRESH_SECONDS,
                     SESSION_DAYS, SHOW_DOCS)
from .db import make_sessions
from .exchange.bots import load_bots, open_exchange
from .exchange.engine import Exchange, ExchangeError
from .exchange.league import League
from .exchange.strategies import Rules, Strategies
from .exchange.views import ExchangeView
from .market import Market
from .progress import Progress

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("simulator")

COOKIE = "session"
MAX_BODY = 64 * 1024
HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; object-src 'none'; "
                               "base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
}
if HTTPS:
    HEADERS["Strict-Transport-Security"] = "max-age=31536000"

Money = Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=2)]


class Frontend(StaticFiles):
    """Makes browsers check for a newer version instead of showing an old page."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


class ResetIn(BaseModel):
    starting_cash: Money


class OrderIn(BaseModel):
    symbol: str
    side: Literal["BUY", "SELL"]
    type: Literal["MARKET", "LIMIT"] = "MARKET"
    quantity: int = Field(gt=0, le=10_000_000)
    limit_price: Money | None = None

    @model_validator(mode="after")
    def check_limit(self):
        if (self.type == "LIMIT") != (self.limit_price is not None):
            raise ValueError("limit_price is required for LIMIT orders and not allowed for MARKET")
        return self


class ExchangeOrderIn(BaseModel):
    side: Literal["BUY", "SELL"]
    quantity: int = Field(gt=0, le=10_000_000)
    limit_price: Money | None = None  # a market order if left out
    client_key: str | None = Field(None, min_length=8, max_length=64)


class QuizIn(BaseModel):
    answers: list[int] = Field(max_length=20)


class DailyIn(BaseModel):
    choice: int


class RegisterIn(BaseModel):
    name: str = Field(max_length=200)
    email: str = Field(max_length=254)
    password: str = Field(max_length=1000)


class LoginIn(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=1000)


class PasswordIn(BaseModel):
    current: str = Field(max_length=1000)
    new: str = Field(max_length=1000)


class LogoutIn(BaseModel):
    everywhere: bool = False


class LeagueNameIn(BaseModel):
    name: str = Field(max_length=100)


class About(BaseModel):
    """What the user wants explained. The server looks it up itself, so nobody can pass off made-up facts."""
    kind: Literal["practice_order", "exchange_order", "strategy", "test"]
    id: int | None = Field(None, ge=1, le=2**62)
    rules: Rules | None = None

    @model_validator(mode="after")
    def check(self):
        if (self.id is not None, self.rules is not None) != (self.kind.endswith("order"), self.kind == "test"):
            raise ValueError("orders need an id, tests need rules, and a strategy needs neither")
        return self


class Exchanged(BaseModel):
    question: str = Field(max_length=500)
    answer: str = Field(max_length=3000)


class CoachIn(BaseModel):
    question: str | None = Field(None, min_length=2, max_length=500, pattern=r"\w")
    about: About | None = None
    previous: Exchanged | None = None

    @model_validator(mode="after")
    def check(self):
        if self.question is None and self.about is None:
            raise ValueError("Ask a question or choose something to explain")
        return self


def same_origin(headers) -> bool:
    """Browsers always say which site sent a write or opened a socket."""
    origin = headers.get("origin")
    return origin is None or urlsplit(origin).netloc == headers.get("host")


def create_app(sessions=None, market: Market | None = None, background: bool = True,
               auth: Auth | None = None, ai=None) -> FastAPI:
    sessions = sessions or make_sessions(f"sqlite:///{DB_PATH.as_posix()}")
    market = market or Market()
    broker = Broker(sessions, market)
    progress = Progress(broker)
    auth = auth or Auth(sessions)
    exchange = Exchange(sessions)
    stock_id = open_exchange(exchange)
    bots = load_bots(exchange)
    view = ExchangeView(exchange, stock_id)
    league = League(exchange, view)
    strategies = Strategies(exchange, view)
    coach = Coach(ai or Ollama())

    def logged_in(request: Request) -> tuple[dict, str]:
        found = auth.identify(request.cookies.get(COOKIE))
        if not found:
            raise HTTPException(401, "Please log in")
        return found

    Login = Annotated[tuple[dict, str], Depends(logged_in)]

    def user_id(login: Login) -> int:
        return login[0]["id"]

    User = Annotated[int, Depends(user_id)]
    # Everything on this router needs a login, whether or not it asks for the user.
    private = APIRouter(prefix="/api", dependencies=[Depends(logged_in)])

    async def refresh_loop():
        while True:
            wait = REFRESH_SECONDS
            try:
                await asyncio.to_thread(feed.refresh, sessions)
                market.load(await asyncio.to_thread(feed.load_series, sessions))
            except Exception:
                log.exception("price refresh failed, retrying in 5 minutes")
                wait = 300
            await asyncio.sleep(wait)

    async def match_loop():
        while True:
            try:
                await asyncio.to_thread(broker.match_open_orders)
            except Exception:
                log.exception("order matching failed")
            await asyncio.sleep(1)

    def new_season():
        open_exchange(exchange)
        bots[:] = load_bots(exchange)
        strategies.load()

    async def bot_loop():
        ready = True  # stays False until a new season is fully set up, however many tries it takes
        while True:
            try:
                if not ready or await asyncio.to_thread(exchange.season_over):
                    ready = False
                    await asyncio.to_thread(new_season)
                    ready = True
            except Exception:
                log.exception("starting a new season failed")
            for bot in bots:
                try:
                    await asyncio.to_thread(bot.step)
                except Exception:
                    log.exception("a trading bot failed")
            try:
                await asyncio.to_thread(strategies.step)
            except Exception:
                log.exception("running users' strategies failed")
            await asyncio.sleep(1)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        tasks = []
        if background:
            market.load(await asyncio.to_thread(feed.load_series, sessions))
            tasks = [asyncio.create_task(refresh_loop()), asyncio.create_task(match_loop()),
                     asyncio.create_task(bot_loop())]
        yield
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    app = FastAPI(title="Stock Market Simulator", version="0.1.0", lifespan=lifespan,
                  openapi_url="/openapi.json" if SHOW_DOCS else None)
    app.state.exchange, app.state.bots, app.state.league = exchange, bots, league
    app.state.strategies, app.state.new_season = strategies, new_season

    @app.exception_handler(ExchangeError)
    @app.exception_handler(BrokerError)
    async def refused(_: Request, e: BrokerError | ExchangeError):
        return JSONResponse({"detail": str(e)}, status_code=e.status)

    @app.exception_handler(CoachUnavailable)
    async def coach_unavailable(_: Request, e: CoachUnavailable):
        return JSONResponse({"detail": str(e)}, status_code=503)

    @app.exception_handler(AuthError)
    async def auth_error(_: Request, e: AuthError):
        headers = {"Retry-After": str(e.retry_after)} if e.retry_after else None
        return JSONResponse({"detail": str(e)}, status_code=e.status, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, e: RequestValidationError):
        # The default reply repeats what was sent, which could be a password.
        return JSONResponse({"detail": [{"loc": x["loc"], "msg": x["msg"]} for x in e.errors()]},
                            status_code=422)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        response = None
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            size = request.headers.get("content-length", "0")
            if not same_origin(request.headers):
                response = JSONResponse({"detail": "Request came from another site"}, 403)
            elif "transfer-encoding" in request.headers or not size.isdigit() or int(size) > MAX_BODY:
                response = JSONResponse({"detail": "Request is too large"}, 413)
        response = response or await call_next(request)
        docs = SHOW_DOCS and request.url.path == "/docs"  # that page loads scripts from a CDN
        response.headers.update({k: v for k, v in HEADERS.items()
                                 if not (docs and k == "Content-Security-Policy")})
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    app.add_middleware(TrustedHostMiddleware, allowed_hosts=HOSTS)

    def ip(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    def give_cookie(response: Response, token: str) -> None:
        response.set_cookie(COOKIE, token, max_age=SESSION_DAYS * 86400, httponly=True,
                            samesite="strict", secure=HTTPS)

    @app.post("/api/auth/register", status_code=201)
    def register(body: RegisterIn, request: Request, response: Response):
        user, token = auth.register(body.name, body.email, body.password, ip(request))
        give_cookie(response, token)
        return user

    @app.post("/api/auth/login")
    def login(body: LoginIn, request: Request, response: Response):
        user, token = auth.login(body.email, body.password, ip(request))
        give_cookie(response, token)
        return user

    @private.get("/auth/me")
    def me(login: Login):
        return login[0]

    @private.post("/auth/logout")
    def logout(body: LogoutIn, login: Login, response: Response):
        auth.logout(login[0]["id"], login[1], body.everywhere)
        response.delete_cookie(COOKIE, httponly=True, samesite="strict", secure=HTTPS)
        return {"ok": True}

    @private.post("/auth/password")
    def change_password(body: PasswordIn, login: Login):
        auth.change_password(login[0]["id"], login[1], body.current, body.new)
        return {"ok": True}

    def known(symbol: str) -> str:
        if symbol.upper() not in INSTRUMENTS:
            raise HTTPException(404, f"Unknown symbol {symbol}")
        return symbol.upper()

    def status() -> dict:
        return {"open": market.is_open(), "ready": any(s.its for s in market.series.values()),
                "replay_ts": market.clock(),
                "replay_time": datetime.fromtimestamp(market.clock(), IST).isoformat(),
                "lag_days": LAG_DAYS}

    @private.get("/market/status")
    def market_status():
        return status()

    @private.get("/stocks")
    def stocks():
        return market.quotes()

    @private.get("/stocks/{symbol}")
    def stock(symbol: str):
        quote = market.quote(known(symbol))
        if not quote:
            raise HTTPException(503, "Prices are still loading")
        return quote

    @private.get("/stocks/{symbol}/candles")
    def candles(symbol: str, interval: Literal["2m", "1d"] = "2m",
                limit: int = Query(200, ge=1, le=5000)):
        return market.candles(known(symbol), interval, limit)

    @private.get("/portfolio")
    def portfolio(user: User):
        return broker.portfolio(user)

    @private.post("/portfolio/reset")
    def reset(body: ResetIn, user: User):
        return broker.reset(user, int(body.starting_cash * 100))

    @private.get("/orders")
    def orders(user: User):
        return broker.orders(user)

    @private.get("/orders/preview")
    def preview(symbol: str, side: Literal["BUY", "SELL"],
                quantity: Annotated[int, Query(gt=0, le=10_000_000)],
                limit_price: Annotated[Money | None, Query()] = None):
        limit = int(limit_price * 100) if limit_price is not None else None
        return broker.preview(known(symbol), side, quantity, limit)

    @private.post("/orders", status_code=201)
    def place(body: OrderIn, user: User):
        limit = int(body.limit_price * 100) if body.limit_price is not None else None
        return broker.place(user, body.symbol.upper(), body.side, body.type, body.quantity, limit)

    @private.delete("/orders/{order_id}")
    def cancel(order_id: int, user: User):
        return broker.cancel(user, order_id)

    # --- the exchange -----------------------------------------------------
    def portfolio_id(login: Login) -> int:
        return exchange.portfolio_of(login[0]["id"], login[0]["name"])

    Trader = Annotated[int, Depends(portfolio_id)]

    @private.get("/exchange")
    def exchange_now(trader: Trader):
        return view.everything(trader)

    @private.get("/exchange/candles")
    def exchange_candles(minutes: int = Query(1440, ge=1, le=1440)):
        return view.candles(minutes)

    @private.get("/exchange/preview")
    def exchange_preview(trader: Trader, side: Literal["BUY", "SELL"],
                         quantity: Annotated[int, Query(gt=0, le=10_000_000)],
                         limit_price: Annotated[Money | None, Query()] = None):
        return view.preview(trader, side, quantity, int(limit_price * 100) if limit_price is not None else None)

    @private.post("/exchange/orders", status_code=201)
    def exchange_place(body: ExchangeOrderIn, trader: Trader):
        limit = int(body.limit_price * 100) if body.limit_price is not None else None
        return view.order(exchange.place(trader, stock_id, body.side, body.quantity, limit, body.client_key))

    @private.delete("/exchange/orders/{order_id}")
    def exchange_cancel(order_id: int, trader: Trader):
        return view.order(exchange.cancel(trader, order_id))

    @private.get("/league")
    def league_now(trader: Trader, season: Annotated[int | None, Query(ge=1, le=1_000_000)] = None):
        return league.standings(trader, season)

    @private.put("/league/name")
    def league_join(body: LeagueNameIn, trader: Trader):
        league.join(trader, body.name)
        return league.standings(trader)

    @private.delete("/league/name")
    def league_leave(trader: Trader):
        league.leave(trader)
        return league.standings(trader)

    @private.get("/strategy")
    def strategy_now(trader: Trader):
        return strategies.status(trader)

    @private.post("/strategy/test")
    def strategy_test(body: Rules):
        return strategies.test(body)

    @private.put("/strategy")
    def strategy_start(body: Rules, trader: Trader):
        strategies.start(trader, body)
        return strategies.status(trader)

    @private.delete("/strategy")
    def strategy_stop(trader: Trader):
        strategies.stop(trader)
        return strategies.status(trader)

    def look_up(about: About, login: Login) -> facts.Facts:
        user = login[0]["id"]
        if about.kind == "practice_order":
            return facts.practice_order(broker, user, about.id)
        if about.kind == "exchange_order":
            return facts.exchange_order(exchange, view, portfolio_id(login), about.id)
        return facts.strategy(strategies, portfolio_id(login)) if about.kind == "strategy" else facts.trial(strategies, about.rules)

    @private.post("/coach/facts")
    def coach_facts(body: About, login: Login):
        """The figures alone, which are ready at once."""
        found = look_up(body, login)
        return {"title": found.title, "facts": found.facts}

    @private.post("/coach")
    def ask_coach(body: CoachIn, login: Login):
        found = look_up(body.about, login) if body.about else None
        auth.limiter.hit(f"coach:{login[0]['id']}", 20, 600)
        previous = (body.previous.question, body.previous.answer) if body.previous else None
        answer = coach.reply(login[0]["id"], body.question, found, previous)
        return answer | {"title": found.title if found else None, "facts": found.facts if found else []}

    @private.get("/progress")
    def get_progress(user: User):
        return progress.summary(user)

    @private.get("/lessons/{lesson_id}")
    def lesson(lesson_id: str):
        return progress.lesson(lesson_id)

    @private.post("/lessons/{lesson_id}/quiz")
    def quiz(lesson_id: str, body: QuizIn, user: User):
        return progress.grade(user, lesson_id, body.answers)

    @private.post("/daily")
    def daily(body: DailyIn, user: User):
        return progress.answer_daily(user, body.choice)

    async def stream(ws: WebSocket, message, pause):
        """Send `message(user)` to a logged-in browser, whenever it has something, until they leave."""
        if not same_origin(ws.headers):
            return await ws.close(1008)
        await ws.accept()
        checked = 0.0
        try:
            while True:
                if time.monotonic() - checked > 15 or not checked:
                    login = await asyncio.to_thread(auth.identify, ws.cookies.get(COOKIE))
                    if not login:
                        return await ws.close(4401)
                    checked = time.monotonic()
                if (data := await message(login)) is not None:
                    await ws.send_json(data)
                await asyncio.sleep(pause())
        except (WebSocketDisconnect, RuntimeError):
            pass

    @app.websocket("/ws/quotes")
    async def quotes_stream(ws: WebSocket):
        async def message(_):
            return {"status": status(), "quotes": market.quotes()}
        await stream(ws, message, lambda: 1 if market.is_open() else 10)

    @app.websocket("/ws/exchange")
    async def exchange_stream(ws: WebSocket):
        seen = None

        async def message(login):
            nonlocal seen
            if seen == exchange.version:
                return None
            seen = exchange.version  # read first, so a change while we look is sent next time
            return await asyncio.to_thread(lambda: view.everything(portfolio_id(login)))
        await stream(ws, message, lambda: 0.4)

    app.include_router(private)
    # Last, so it only gets paths the API didn't claim.
    app.mount("/", Frontend(directory=FRONTEND_DIR, html=True), name="frontend")
    return app
