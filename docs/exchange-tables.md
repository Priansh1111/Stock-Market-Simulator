# Exchange tables (Layer 1 design)

Status: **in the app**, on the Exchange tab. The tables are in `backend/app/exchange/tables.py`, the order book
in `book.py`, `engine.py` connects the two, `bots.py` has the trading bots and `views.py` what the page shows.
The tables start with `ex_` so they sit beside the Practice mode tables.

## Decisions

- **First stock:** one made-up company, Demo Industries, starting at Rs 100.
- **Opening hours:** always open.
- **Shares:** bots start with all of them. Users start with cash only.
- **Charges:** users pay the same charges as in Practice mode. Bots pay none.
- **Starting cash:** Rs 1,00,000 for every user, separate from the Practice portfolio, and it can't be reset.

## Tables

```mermaid
erDiagram
    users ||--o| ex_traders : "is"
    ex_traders ||--o| ex_bots : "if a bot"
    ex_traders ||--o| ex_portfolios : "has"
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
| `ex_portfolios` | A trader's cash | starting cash, cash, reserved |
| `ex_positions` | One stock held by one trader | quantity, reserved, cost, realised profit/loss |
| `ex_orders` | An order | side, type, limit price, quantity, filled, value, fees, status, reason, sequence |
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

## The live feed

`/ws/exchange` sends the order book, latest trades and the user's own account whenever something changes, at
most about twice a second. Who placed an order is never sent to other users.

The chart and the 24-hour figures come from one candle per minute kept in memory (`History` in `views.py`),
which reads only the trades made since it last looked.

## Later

- Old bot orders and trades are never deleted. A server left running for months will need a way to archive them.
- Seasons (Layer 3) add a season to `ex_portfolios`, giving a trader one portfolio per season.
- Moving to PostgreSQL: the older Practice tables store money in 32-bit columns there, which overflow above
  about Rs 2.1 crore. They need the 64-bit type used here before the move.
