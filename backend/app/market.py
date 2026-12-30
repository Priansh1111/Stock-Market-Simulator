"""Replays stored candles as if they were happening now.

Candles are two minutes long. Between a candle's start and end the price is
interpolated along open -> low/high -> close, so second-by-second ticks are an
approximation; every candle's open, high, low and close are real. Nothing past the
replay clock is ever returned.
"""
import time
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import datetime, time as dtime
from typing import Callable, Iterator, NamedTuple

from .config import BAR_SECONDS, INSTRUMENTS, IST, LAG_DAYS

OPEN_AT, CLOSE_AT = dtime(9, 15), dtime(15, 30)


class Candle(NamedTuple):
    ts: int
    open: int
    high: int
    low: int
    close: int
    volume: int


@dataclass
class Series:
    intraday: list[Candle]
    daily: list[Candle]

    def __post_init__(self):
        self.its = [c.ts for c in self.intraday]
        self.dts = [c.ts for c in self.daily]


def replay_clock() -> int:
    return int(time.time()) - LAG_DAYS * 86400


def day_start(ts: int) -> int:
    d = datetime.fromtimestamp(ts, IST)
    return int(d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


def _path(c: Candle) -> list[tuple[float, int]]:
    a, b = (c.low, c.high) if c.close >= c.open else (c.high, c.low)
    return [(0.0, c.open), (1 / 3, a), (2 / 3, b), (1.0, c.close)]


def price_in_candle(c: Candle, frac: float) -> int:
    if frac >= 1:
        return c.close
    points = _path(c)
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if frac <= x1:
            return round(y0 + (y1 - y0) * (frac - x0) / (x1 - x0))
    return c.close


def candle_range(c: Candle, a: float, b: float) -> tuple[int, int, int]:
    """(first, lowest, highest) price while the candle runs from fraction a to b."""
    first = price_in_candle(c, a)
    seen = [first, price_in_candle(c, b)] + [y for x, y in _path(c) if a <= x <= b]
    return first, min(seen), max(seen)


class Market:
    def __init__(self, clock: Callable[[], int] = replay_clock):
        self.clock = clock
        self.series: dict[str, Series] = {}

    def load(self, series: dict[str, Series]) -> None:
        self.series = series  # one assignment, so readers never see half an update

    def _series(self, symbol: str) -> Series:
        return self.series.get(symbol) or Series([], [])

    def data_end(self, symbol: str) -> int:
        s = self._series(symbol)
        return s.its[-1] + BAR_SECONDS if s.its else 0

    def is_open(self, symbol: str | None = None) -> bool:
        """In trading hours, on a day the exchange traded."""
        now = self.clock()
        if not OPEN_AT <= datetime.fromtimestamp(now, IST).time() < CLOSE_AT:
            return False
        start = day_start(now)
        for sym in [symbol] if symbol else list(self.series):
            its = self._series(sym).its
            i = bisect_right(its, now)
            if i and its[i - 1] >= start:
                return True
        return False

    def price(self, symbol: str) -> int | None:
        now, s = self.clock(), self._series(symbol)
        i = bisect_right(s.its, now)
        if not i:
            return None
        c = s.intraday[i - 1]
        return price_in_candle(c, (now - c.ts) / BAR_SECONDS)

    def segments(self, symbol: str, t0: int, t1: int) -> Iterator[tuple[int, int, int, int]]:
        """(time, first, low, high) for each candle touched between t0 and t1."""
        s = self._series(symbol)
        for c in s.intraday[bisect_right(s.its, t0 - BAR_SECONDS):bisect_right(s.its, t1)]:
            a = max(0.0, (t0 - c.ts) / BAR_SECONDS)
            b = min(1.0, (t1 - c.ts) / BAR_SECONDS)
            yield (max(t0, c.ts), *candle_range(c, a, b))

    def _visible(self, symbol: str, since: int) -> list[Candle]:
        """Intraday candles from `since`, the running one cut off at the clock."""
        now, s = self.clock(), self._series(symbol)
        out = s.intraday[bisect_left(s.its, since):bisect_right(s.its, now)]
        if out and now < out[-1].ts + BAR_SECONDS:
            c, frac = out[-1], (now - out[-1].ts) / BAR_SECONDS
            _, low, high = candle_range(c, 0.0, frac)
            out[-1] = Candle(c.ts, c.open, high, low, price_in_candle(c, frac),
                             int(c.volume * frac))
        return out

    def _session(self, symbol: str) -> Candle | None:
        """The latest trading day so far, as one daily candle."""
        s = self._series(symbol)
        i = bisect_right(s.its, self.clock())
        if not i:
            return None
        start = day_start(s.its[i - 1])
        bars = self._visible(symbol, start)
        return Candle(start, bars[0].open, max(b.high for b in bars),
                      min(b.low for b in bars), bars[-1].close, sum(b.volume for b in bars))

    def quote(self, symbol: str) -> dict | None:
        day = self._session(symbol)
        if day is None:
            return None
        s = self._series(symbol)
        d, i = bisect_left(s.dts, day.ts), bisect_left(s.its, day.ts)
        prev = s.daily[d - 1].close if d else s.intraday[i - 1].close if i else day.open
        _, name, sector, tradable = INSTRUMENTS[symbol]
        return {
            "symbol": symbol, "name": name, "sector": sector, "tradable": tradable,
            "price": day.close / 100, "open": day.open / 100, "high": day.high / 100,
            "low": day.low / 100, "prev_close": prev / 100,
            "change": (day.close - prev) / 100,
            "change_pct": round((day.close - prev) * 100 / prev, 2),
            "volume": day.volume,
        }

    def quotes(self) -> list[dict]:
        return [q for sym in INSTRUMENTS if (q := self.quote(sym))]

    def candles(self, symbol: str, interval: str, limit: int) -> list[dict]:
        if interval == "2m":
            bars = self._visible(symbol, 0)
        else:
            day, s = self._session(symbol), self._series(symbol)
            # Finished days come from daily data; the current one only from what has played.
            bars = s.daily[:bisect_left(s.dts, day.ts)] + [day] if day else []
        return [{"time": c.ts, "open": c.open / 100, "high": c.high / 100,
                 "low": c.low / 100, "close": c.close / 100, "volume": c.volume}
                for c in bars[-limit:]]
