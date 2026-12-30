# Exchange tables (Layer 1 design)

Status: **agreed**. The tables (`backend/app/exchange/tables.py`) and the order book
(`backend/app/exchange/book.py`) are written and tested, but not connected to each other or to the app yet.
The tables start with `ex_` so they sit beside the Practice mode tables.

## Decisions

- **First stock:** one made-up company, Demo Industries, starting at Rs 100.
- **Opening hours:** always open.
- **Shares:** bots start with all of them. Users start with cash only.
- **Charges:** users pay the same charges as in Practice mode. Bots pay none.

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
| `ex_orders` | An order | side, type, limit price, quantity, filled, status, sequence |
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

## The order book

`OrderBook` holds the waiting orders of one stock and applies rules 1 and 4. It takes limit orders only so
far. It doesn't check cash or shares: the code that saves orders must do that before placing one.

## Later

- Seasons (Layer 3) add a season to `ex_portfolios`, giving a trader one portfolio per season.
- Moving to PostgreSQL: the older Practice tables store money in 32-bit columns there, which overflow above
  about Rs 2.1 crore. They need the 64-bit type used here before the move.
