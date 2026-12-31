"""Works out what happened to a user's order or strategy, in short sentences with all the sums done.

The AI only puts these into plainer words. It never does the arithmetic."""
from dataclasses import dataclass, field

from sqlalchemy import or_, select

from ..broker import Broker, BrokerError, charges, rupees
from ..exchange.book import BUY
from ..exchange.engine import Exchange, ExchangeError
from ..exchange.strategies import Rules, Strategies, count, in_words, moved
from ..exchange.tables import ExchangeOrder, StrategyOrder, Trade
from ..exchange.views import ExchangeView


@dataclass
class Facts:
    title: str
    facts: list[str]
    notes: list[str] = field(default_factory=list)  # passages that help to explain them


def money(amount: float) -> str:
    return rupees(round(abs(amount) * 100))


def outcome(amount: float) -> str:
    return f"a {'profit' if amount > 0 else 'loss'} of {money(amount)}" if round(amount, 2) else "neither a profit nor a loss"


def reason(price: float, fees: float, many: bool = False) -> str:
    """The main reason for a result, given what the price alone made and the charges on both sides.
    `many` is for a strategy, whose shares were bought at different times.
    The AI got this wrong when it was left to work it out from the figures."""
    if abs(price) <= 0.02 + fees * 0.02:
        return "The main reason is the charges, because the price hardly changed."
    if price > fees:
        return f"The main reason is the price: {'its shares gained' if many else 'it rose by'} more than the charges."
    if price > 0:
        return f"The main reason is the charges: {'its shares gained a little' if many else 'the price rose'}, but by less than they cost."
    if -price > fees:
        if many:
            return "The main reason is the price: overall, its shares were sold for less than they cost, or are worth less now. The charges added to the loss."
        return "The main reason is the price: it fell after the shares were bought. The charges added to the loss."
    return f"The main reason is the charges. {'Its shares also lost a little.' if many else 'The price also fell a little.'}"


def _opening(o: dict, stock: str) -> tuple[str, str]:
    side = o["side"].lower()
    how = f"at {money(o['limit_price'])} or {'less' if side == 'buy' else 'more'}" if o["type"] == "LIMIT" else "at the best price available"
    return f"{side.capitalize()} {count(o['quantity'], stock + ' share')}", \
        f"This was a {o['type'].lower()} order to {side} {count(o['quantity'], stock + ' share')} {how}."


def _waiting(o: dict, price: float | None) -> list[str]:
    if o["type"] != "LIMIT" or price is None:
        return []
    gap = price - o["limit_price"] if o["side"] == BUY else o["limit_price"] - price
    if gap <= 0:
        return [f"The latest price is {money(price)}."]
    return [f"The latest price is {money(price)}. It would have to {'fall' if o['side'] == BUY else 'rise'} by {money(gap)} to reach the limit."]


def _sold(received: float, fees: float, cost: float) -> list[str]:
    """What a sale made, split into the price and the charges."""
    before, result = received - cost, received - fees - cost
    paid = round(cost * 100)
    buying = charges(BUY, paid - charges(BUY, paid)) / 100  # what the charges inside the cost must have been, give or take a paisa
    price = before + buying
    return [f"Those shares had cost {money(cost)}, including the charges for buying them.",
             f"Before the charges for selling, that is {outcome(before)}.", f"After them, the result is {outcome(result)}.",
            f"With no charges at all, it would have {'come out about even' if abs(price) <= 0.02 else f'been about {outcome(price)}'}.",
            reason(price, buying + fees)]


def practice_order(broker: Broker, user_id: int, order_id: int) -> Facts:
    o = next((o for o in broker.orders(user_id) if o["id"] == order_id), None)
    if not o:
        raise BrokerError("Order not found", 404)
    title, first = _opening(o, o["symbol"])
    price = broker.market.price(o["symbol"])
    price = price / 100 if price is not None else None
    facts = Facts(title, [first])
    if o["status"] == "FILLED":
        value = o["fill_price"] * o["quantity"]
        facts.facts += [f"It traded at {money(o['fill_price'])} a share, which is {money(value)} in all.", f"The charges were {money(o['charges'])}."]
        if o["type"] == "LIMIT" and o["fill_price"] != o["limit_price"]:
            facts.facts.append("That was a better price than the limit, because the price had already passed it.")
        if o["side"] == BUY:
            facts.facts.append(f"So you paid {money(value + o['charges'])} in total.")
            if price is not None:
                facts.facts.append(f"The latest price is {money(price)} a share.")
        else:
            facts.facts += _sold(value, o["charges"], value - o["charges"] - o["realized_pnl"])
        facts.notes = ["charges", "break-even-price"] + (["orders"] if o["type"] == "LIMIT" else [])
    elif o["status"] == "OPEN":
        is_open = broker.market.is_open(o["symbol"])
        facts.facts += ["It is still waiting, so nothing has been bought or sold yet."] + _waiting(o, price)
        if not is_open:
            facts.facts.append("The market is closed now, so nothing can trade until it opens.")
        facts.notes = ["orders", "market-hours"]
    else:
        facts.facts.append(f"It was {o['status'].lower()} without trading. The reason: {o['reason'] or 'not recorded'}.")
        facts.notes = ["why-an-order-was-rejected-or-cancelled", "orders"]
    return facts


def _cost_of(db, order: ExchangeOrder) -> int:
    """What the shares sold by this order had cost, going through the user's trades in the order they happened."""
    mine = select(ExchangeOrder.id).where(ExchangeOrder.portfolio_id == order.portfolio_id, ExchangeOrder.stock_id == order.stock_id)
    shares = cost = sold = 0
    for t in db.scalars(select(Trade).where(or_(Trade.buy_order_id.in_(mine), Trade.sell_order_id.in_(mine))).order_by(Trade.id)):
        if db.get(ExchangeOrder, t.buy_order_id).portfolio_id == order.portfolio_id:
            shares += t.quantity
            cost += t.price * t.quantity + t.buy_fee
        else:
            part = cost * t.quantity // shares
            shares -= t.quantity
            cost -= part
            sold += part if t.sell_order_id == order.id else 0
    return sold


def exchange_order(exchange: Exchange, view: ExchangeView, portfolio_id: int, order_id: int) -> Facts:
    with exchange.lock, exchange.sessions() as db:
        order = db.get(ExchangeOrder, order_id)
        if not order or order.portfolio_id != portfolio_id:
            raise ExchangeError("Order not found", 404)
        strategy = db.get(StrategyOrder, order_id)
        cost = _cost_of(db, order) / 100 if order.side != BUY and order.filled else 0
        o, price = view.order(order), view.market()["price"]
    title, first = _opening(o, "Demo Industries")
    facts = Facts(title, [first])
    if strategy:
        facts.facts.append(f"Your strategy placed it. The reason it gave: {strategy.why}.")
    if o["filled"]:
        value = order.value / 100
        part = "All of it traded" if o["filled"] == o["quantity"] else f"{o['filled']} of the {count(o['quantity'], 'share')} traded"
        facts.facts += [f"{part}, at an average price of {money(o['avg_price'])}, which is {money(value)} in all.", f"The charges were {money(o['charges'])}."]
        facts.facts += [f"So you paid {money(value + o['charges'])} in total.", f"The latest price is {money(price)} a share."] \
            if o["side"] == BUY else _sold(value, o["charges"], cost)
        facts.notes = ["charges", "the-spread"]
    if o["status"] == "OPEN":
        facts.facts += [f"{'The rest' if o['filled'] else 'It'} is still waiting for someone to agree to the price."] + _waiting(o, price)
        facts.notes += ["orders", "the-order-book"]
    elif o["filled"] < o["quantity"]:
        facts.facts.append(f"{'The rest' if o['filled'] else 'It'} was cancelled. The reason: {o['reason'] or 'not recorded'}.")
        facts.notes += ["orders-that-fill-partly"]
    return facts


def _trading(r: dict, whole: bool = True) -> list[str]:
    """`whole` is False when some of the shares were sold by hand, so the parts no longer add up."""
    lines = [f"It bought {count(r['buys'], 'time')} and sold {count(r['sells'], 'time')}.", f"The charges were {money(r['charges'])}."]
    if whole and r["charges"]:
        lines.insert(1, f"Before charges, its trades made {outcome(r['total'] + r['charges'])}.")
    if r["shares"]:
        lines.append(f"It still holds {count(r['shares'], 'share')}, counted at the latest price.")
    lines.append(f"The result is {outcome(r['total'])}.")
    return lines + ([reason(r["total"] + r["charges"], r["charges"], many=True)] if whole and r["charges"] else [])


def strategy(strategies: Strategies, portfolio_id: int) -> Facts:
    now = strategies.status(portfolio_id)
    if not now["rules"]:
        raise ExchangeError("You don't have a strategy yet", 404)
    lines = [f"The rules: {now['words']}", "It is running." if now["running"] else "It is stopped."]
    if now["result"]:
        lines += _trading(now["result"], now["whole"])
    else:
        lines.append("It hasn't placed any orders this season.")
    return Facts("Your strategy this season", lines + now["doing"], ["why-a-strategy-loses-money", "what-a-strategy-is"])


def trial(strategies: Strategies, rules: Rules) -> Facts:
    t = strategies.test(rules)
    lines = [f"The rules: {in_words(rules)}",
             f"The test covered {count(t['minutes'], 'minute')} of prices, in which the price itself went {moved(t['price_pct'])}."]
    if t["result"]["buys"]:
        lines += _trading(t["result"])
        if t["result"]["sells"]:
            lines.append(f"{t['won']} of its {count(t['result']['sells'], 'sale')} made a profit.")
    else:
        lines.append("The rules never placed an order.")
    return Facts("Your test on past prices", lines, ["why-a-strategy-loses-money", "testing-on-past-prices", "overfitting"])
