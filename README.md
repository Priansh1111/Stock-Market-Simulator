# Stock Market Simulator

Learn trading with virtual money on real NSE price movements, replayed 35 days late, or trade a made-up
company with other users and bots on the app's own exchange.

## Run it

In PowerShell, from the `backend` folder:

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m uvicorn app.main:create_app --factory --port 8000
```

Then open http://127.0.0.1:8000. The first start takes a little while to download prices.

Create an account on the first screen. The first account made takes over any portfolio from before
login existed.

To browse the API at `/docs`, run `$env:SIMULATOR_DOCS = "1"` in the same window first.

The AI Coach is optional and free. Install [Ollama](https://ollama.com), then download its two models (about 2.8 GB):

```powershell
ollama pull qwen3:4b
```

```powershell
ollama pull nomic-embed-text
```

Tests: `.venv\Scripts\python.exe -m pytest`

## How it works

- **Replay:** the app's clock runs exactly 35 days (five weeks) behind, so weekdays line up.
  Trading hours are 9:15 to 15:30 IST. If the replayed day was a holiday, the market is closed.
- **Prices:** candles are two minutes long. Ticks between them are interpolated, so
  second-by-second prices are approximate; each candle's open, high, low and close are real.
- **Orders:** market and limit, delivery only. Orders placed while the market is closed wait for the
  next open. Limit orders stay open until filled or cancelled.
- **Charges:** STT, exchange, SEBI, stamp duty and GST are approximated in `app/broker.py`.
- **Learning:** lessons, quiz answers and daily questions live in `backend/content/learn.json`. Each
  mission, lesson and badge counts once, and nothing rewards profit or the number of trades.
- **Exchange:** a separate market for one made-up company, Demo Industries. Its price comes only from orders
  matched between users and six trading bots.
  Monthly seasons give everyone a fresh start and a leaderboard. Users can also write trading rules, test them on
  past prices and let them trade. See [docs/exchange-tables.md](docs/exchange-tables.md).
- **AI Coach:** answers questions from the app's own notes and explains orders and strategies, using a model that runs on
  this computer. It gives no trading tips, and the app checks each answer. See [docs/ai-coach.md](docs/ai-coach.md).
- **Money** is stored as whole paise.

| File | Purpose |
|---|---|
| `backend/app/config.py` | Stock list, lag, default cash |
| `backend/app/feed.py` | Downloads and caches prices |
| `backend/app/market.py` | Replay clock, quotes, candles |
| `backend/app/broker.py` | Orders, cash, holdings, profit/loss |
| `backend/app/exchange/` | The exchange: tables, order book, matching, bots, league, strategies |
| `backend/app/coach/` | The AI Coach: notes, search, figures, checks |
| `backend/app/progress.py` | Missions, lessons, badges, XP, streak |
| `backend/app/auth.py` | Accounts, passwords, JWT sessions, guess limits |
| `backend/app/main.py` | HTTP API, the `/ws/quotes` and `/ws/exchange` live streams, and serving the pages |
| `frontend/app.js` | Practice screens, order form, live updates |
| `frontend/exchange.js` | Exchange screen |
| `frontend/league.js` | League screen |
| `frontend/strategy.js` | Strategy screen |
| `frontend/coach.js` | Coach screen |
| `frontend/ui.js` | Helpers shared by the screens |
| `frontend/chart.js` | Price chart |
| `frontend/styles.css` | Layout, light and dark themes |

## Accounts and security

- **Database:** users, sessions, orders and progress are tables in `backend/simulator.db` (SQLite).
- **Passwords** are stored only as Argon2id hashes. They can't be read back, even by you.
- **Login** gives a signed JWT in an HttpOnly, SameSite=Strict cookie, valid for 7 days. It names a row
  in `sessions`, so logging out or changing the password ends it immediately.
- **Guessing** is limited to 5 wrong passwords per email and address in 15 minutes.
- **Requests** from other websites are refused, and pages may only run the app's own scripts.
- **Forgotten password:** from `backend`, run
  `.venv\Scripts\python.exe -m app.reset_password name@example.com`.
- **Never share** `backend/jwt_secret.key` or `simulator.db`. Anyone with the key and the database could
  log in as any user. Both are in `.gitignore`.

Settings for putting it online, as environment variables:

| Name | Meaning |
|---|---|
| `SIMULATOR_HTTPS=1` | Send the login cookie only over HTTPS. Required on the internet |
| `SIMULATOR_HOSTS` | Comma-separated domain names the app answers to |
| `SIMULATOR_OLLAMA` | Address of Ollama, if it isn't on this computer |
| `SIMULATOR_JWT_SECRET` | Signing key, at least 32 characters, instead of the key file |

## Known limits

- Email addresses aren't verified and there is no reset email, because that needs a mail service.
- SQLite suits one server. Move to PostgreSQL before many people use it.
- Dividends, bonus issues and stock splits aren't applied to holdings.
- Prices come from Yahoo Finance through the unofficial `yfinance` library, which is meant for
  personal use. A public launch needs licensed data and a check of SEBI's current rules.
- Because prices are 35 days old, a user can look up what happened next.
- Run a single server process; order matching and the exchange rely on it.
- The AI Coach can be wrong, and it writes one answer at a time.

## Roadmap

1. Backend (done: market data, orders, portfolio)
2. Trading-app interface (done)
3. Gamification (done: missions, XP and levels, badges, learning streak)
4. Login and security (done)
5. Exchange (done: order book, market and limit orders, live feed)
6. Trading bots (done: a market maker, random traders, trend followers)
7. League (done: monthly seasons, leaderboard)
8. Strategy sandbox (done: rules from a form, tests on past prices, live trading)
9. AI Coach (done: answers from the app's notes, explains orders and strategies)
