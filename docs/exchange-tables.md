# The exchange

Status: **in the app**, on the Exchange tab. The tables are in `backend/app/exchange/tables.py`, the order book
in `book.py`, `engine.py` connects the two, `bots.py` has the trading bots,
`views.py` what the page shows, `league.py` the leaderboard and `strategies.py` the trading rules users write.
The tables start with `ex_` so they sit beside the Practice mode tables.

## Decisions

- **First stock:** one made-up company, Demo Industries, starting at Rs 100.
- **Opening hours:** always open.
- **Shares:** bots start with all of them. Users start with cash only.
- **Charges:** users pay the same charges as in Practice mode. Bots pay none.
- **Starting cash:** Rs 1,00,000 for every user, separate from the Practice portfolio. It can't be
  reset, but every season starts afresh.

## Tables

```mermaid
erDiagram
    users ||--o| ex_traders : "is"
    ex_traders ||--o| ex_bots : "if a bot"
    ex_traders ||--o| ex_players : "if in the league"
    ex_traders ||--o{ ex_portfolios : "one per season"
    ex_traders ||--o| ex_strategies : "own trading rules"
    ex_orders ||--o| ex_strategy_orders : "if a strategy placed it"
    ex_seasons ||--o{ ex_portfolios : ""
    ex_portfolios ||--o{ ex_positions : "holds"
    ex_portfolios ||--o{ ex_orders : "places"
    ex_stocks ||--o{ ex_positions : ""
    ex_stocks ||--o{ ex_orders : ""
    ex_orders ||--o{ ex_trades : "buy side / sell side"
```

| Table | One row is | Main columns |
|---|---|---|
| `ex_stocks` | A stock on the exchange | symbol, name, tick size, open or halted |
| `ex_traders` | A user or a bot | kind, name, link to the user |
| `ex_bots` | A bot's strategy | strategy, settings, on or off |
| `ex_portfolios` | A trader's cash in one season | season, starting cash, cash, reserved, final value |
| `ex_positions` | One stock held by one trader | quantity, reserved, cost, realised profit/loss |
| `ex_orders` | An order | side, type, limit price, quantity, filled, value, fees, status, reason, sequence |
| `ex_seasons` | One season | start, end, whether it is over |
| `ex_players` | A user who joined the leaderboard | the name others see |
| `ex_strategies` | A user's trading rules | the rules, the portfolio they trade (none while stopped) |
| `ex_strategy_orders` | An order a strategy placed | why it was placed |
| `ex_trades` | A match between two orders | price, quantity, both orders, fees |

## Why it is built this way

- **Users and bots are both traders.** The matching code treats them the same, so bots get no special path.
- **`sequence` decides who was first**, because two orders can share a clock time.
- **Partial fills need no extra status.** An open order with `filled` above 0 is partly filled.
- **Reserved cash and shares** stop anyone promising the same money or shares to two orders.
- **Trades are never changed.** Cash and shares can be recalculated from the starting amounts and the
  trades, which gives a strong test: no bug may create or destroy money or shares.
- **The live order book is kept in memory** for speed. These tables are the record, and the open orders
  are enough to rebuild the book after a restart.

## Trading rules the tables assume

1. Best price first, then lowest sequence. A trade happens at the price of the order already waiting.
2. Market orders trade immediately with whatever is available, within the buyer's cash. The rest is cancelled.
3. No short selling and no borrowing.
4. If your new order would trade with your own waiting order, the rest of the new order is cancelled.
5. An order, its trades, and the cash and share changes are saved together or not at all.

## How an order is processed

`OrderBook` (`book.py`) holds the waiting orders of one stock and decides who trades with whom. `Exchange`
(`engine.py`) does the rest, one order at a time:

1. Check the order, and that the trader has the free cash or shares.
2. Match it in the book.
3. Save the order, its trades and all balance changes in one database transaction.

If saving fails, the database undoes everything and the books are rebuilt from it.

- **Charges are worked out on an order's total so far**, not per trade. Otherwise the rounding of many small
  trades could cost more than was held for the order. `value` and `fees` on `ex_orders` keep those totals.
- **Only one copy of the app may run the exchange**, because each copy would have its own books in memory.

## The trading bots

Six bots trade all the time. Each starts with 10 lakh shares and Rs 10 crore, and is given a turn about once a
second. They have no special access: their orders go through the exchange like anyone else's.

- **Market maker (1):** keeps five offers to buy and five to sell around a middle price, 10 paise apart, with
  300 shares at each. The middle price starts at Rs 100 and moves 10 paise for every 400 shares people buy
  from it or sell to it.
- **Random traders (3):** place an order of 10 to 150 shares about every six seconds. Most are market orders;
  the rest are limit orders, cancelled after about a minute. A mood that lasts about five minutes makes buying
  or selling likelier. The further they get from their starting shares, the likelier they are to go back.
- **Trend followers (2):** compare a quick average of the price with a slow one. They buy when the quick one is
  at least 20 paise higher and sell when it is as much lower, up to 3,000 shares from where they started. One
  watches the last couple of minutes, the other about five.

The settings are at the top of `bots.py`, which also explains them. They are copied to the `ex_bots` rows at
every start, and missing bots are added then. To stop a bot, set `enabled` to false on its row.

In simulated runs of 1.5 hours, the price stayed between Rs 97 and Rs 103 and there were about 1,800 trades an
hour. Buying as much as Rs 1 lakh allows and selling it a minute later lost money 14 times out of 15.

The bots add about 11 to 14 MB to the database for each full day the app runs.

## Seasons and the league

- **A season is a fresh market.** Users and bots each get a new portfolio, and the price starts at Rs 100 again.
  Orders, trades and portfolios of past seasons are kept.
- **Seasons end at midnight (Indian time) when a month ends**, but last at least a week. If the app isn't running
  then, the season ends the next time it starts.
- **Ending a season** cancels waiting orders, records everyone's `final_value` and starts the next season, all in
  one database transaction. A portfolio with a `final_value` can't trade any more.
- **Places** depend on cash plus shares at the latest price. Final standings use the average price of the last 5
  minutes of trading, so one late order can't decide them.
- **Joining is a choice.** Nobody is listed until they pick a league name, and leaving removes them from every
  season's leaderboard. Only that name, the total and the gain are sent to other users.
- **Bots don't get a place**, and neither does anyone who hasn't traded in the season.

`upgrade.py` puts the portfolios of an older database into season 1 when the app starts.

## Users' strategies

A user can write trading rules on the Strategy page, try them on past prices and let them trade.

- **Rules are data, never code.** They come from a form with fixed choices, so users can't run anything on the
  server.
- **One function decides, `decide()`**, both when testing on past prices and when trading, so the two can't
  follow different rules.
- **A strategy trades its owner's own portfolio**, with the usual charges, so its results count in the league. It
  keeps count of the shares it bought and only sells those. If the owner sells some by hand, the count drops.
- **It gets a turn about once a second**, after the bots. The order of the strategies is shuffled each time, so
  nobody is always first.
- **It doesn't place orders that can't trade**, such as when cash is short. After an order that traded nothing, or
  an error, it rests for a minute.
- **The reason for each order** is saved together with the order.
- **It stops when the season ends**, because it is tied to one season's portfolio. The rules are remembered.

A test uses up to a day of this season's prices, one per minute. It starts with Rs 1,00,000, adds the usual
charges and assumes the market maker's normal offers, so it is an estimate.

## The live feed

`/ws/exchange` sends the order book, latest trades and the user's own account whenever something changes, at
most about twice a second. Who placed an order is never sent to other users.

The chart and the 24-hour figures come from one candle per minute kept in memory (`History` in `views.py`),
which reads only the trades made since it last looked.

## Later

- Old bot orders and trades are never deleted. A server left running for months will need a way to archive them.
- Nothing stops one person from joining with several accounts, and league names aren't checked for rude words.
- Moving to PostgreSQL: the older Practice tables store money in 32-bit columns there, which overflow above
  about Rs 2.1 crore. They need the 64-bit type used here before the move.
