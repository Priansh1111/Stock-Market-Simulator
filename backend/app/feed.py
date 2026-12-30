"""Downloads delayed candles from Yahoo Finance and caches them in the database."""
import logging
from datetime import datetime, timedelta

import yfinance as yf
from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert

from .config import INSTRUMENTS, IST, MAX_INTRADAY_AGE_DAYS, MIN_DATA_AGE_DAYS
from .db import Bar
from .market import Candle, Series

log = logging.getLogger("simulator.feed")


def load_series(sessions) -> dict[str, Series]:
    out = {s: ([], []) for s in INSTRUMENTS}
    with sessions() as db:
        rows = db.execute(select(Bar.symbol, Bar.interval, Bar.ts, Bar.open, Bar.high,
                                 Bar.low, Bar.close, Bar.volume).order_by(Bar.ts))
        for sym, interval, *values in rows:
            if sym in out:
                out[sym][interval == "1d"].append(Candle(*values))
    return {s: Series(*pair) for s, pair in out.items()}


def _rows(frame, symbol: str, interval: str) -> list[dict]:
    rows = []
    for ts, r in frame.dropna(subset=["Open", "High", "Low", "Close"]).iterrows():
        o, h, l, c = (round(float(r[k]) * 100) for k in ("Open", "High", "Low", "Close"))
        if min(o, h, l, c) <= 0:
            continue
        if interval == "1d":
            epoch = int(datetime(ts.year, ts.month, ts.day, tzinfo=IST).timestamp())
        else:
            epoch = int(ts.timestamp())
        volume = r["Volume"]
        rows.append({"symbol": symbol, "interval": interval, "ts": epoch, "open": o,
                     "high": max(o, h, l, c), "low": min(o, h, l, c), "close": c,
                     "volume": int(volume) if volume == volume else 0})
    return rows


def refresh(sessions) -> int:
    """Fetch what is missing, never anything newer than MIN_DATA_AGE_DAYS."""
    today = datetime.now(IST).date()
    end = today - timedelta(days=MIN_DATA_AGE_DAYS)  # Yahoo treats `end` as exclusive
    tickers = {v[0]: sym for sym, v in INSTRUMENTS.items()}
    saved = 0
    for interval, oldest in (("2m", today - timedelta(days=MAX_INTRADAY_AGE_DAYS)),
                             ("1d", today - timedelta(days=730))):
        with sessions() as db:
            newest = dict(db.execute(select(Bar.symbol, func.max(Bar.ts))
                                     .where(Bar.interval == interval)
                                     .group_by(Bar.symbol)).tuples().all())
        start = oldest
        if len(newest) == len(INSTRUMENTS):
            last = datetime.fromtimestamp(min(newest.values()), IST).date()
            start = max(oldest, last - timedelta(days=1))
        if start >= end:
            continue
        data = yf.download(list(tickers), start=start, end=end, interval=interval,
                           auto_adjust=False, group_by="ticker", progress=False, threads=4)
        for ticker, sym in tickers.items():
            if ticker not in data.columns.get_level_values(0):
                continue
            rows = _rows(data[ticker], sym, interval)
            if not rows:
                log.warning("no %s candles for %s", interval, sym)
                continue
            with sessions.begin() as db:
                stmt = insert(Bar)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["symbol", "interval", "ts"],
                    set_={k: stmt.excluded[k] for k in ("open", "high", "low", "close", "volume")})
                db.execute(stmt, rows)
            saved += len(rows)
    log.info("saved %d candles", saved)
    return saved
