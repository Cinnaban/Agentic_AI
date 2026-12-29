"""Per-strategy capital review: a strategy that keeps beating the others gets a bigger share, a losing one less.

Each strategy is graded on non-overlapping batches of its own closed trades, so one good week is never counted
twice. A batch wins when it made money (after subtracting any open loss) and its profit factor is at least the
median of the latest graded batches. Only consecutive wins raise a strategy's size; a losing batch cuts it at once.
"""
from __future__ import annotations

from statistics import median

MIN_TRADES = 8
WINS_TO_REWARD = 2
RAISE, CUT = 1.2, 0.8
FLOOR, CEIL = 0.25, 1.5
PF_CAP = 99.0  # a batch with no losing trade


def key(trade):
    return trade.get("strat") or ("core" if trade.get("sleeve") == "core" else None)


def mult(state, name):
    return ((state.get("alloc") or {}).get("strategies") or {}).get(name, {}).get("mult", 1.0)


def open_losses(state, quotes):
    """Unrealized loss (a negative number or zero) on each strategy's open positions."""
    pnl = {}
    for o in state.get("options", []):
        if o.get("mark") is not None:
            name = o.get("strat")
            pnl[name] = pnl.get(name, 0.0) + (o["credit"] - o["mark"]) * 100 * o["qty"]
    for o in state.get("long_opts", []):
        if o.get("mark") is not None:
            name = o.get("strat")
            pnl[name] = pnl.get(name, 0.0) + (o["mark"] - o["debit"]) * 100 * o["qty"]
    for sym, p in state.get("positions", {}).items():
        name = p.get("strat") or ("core" if p.get("sleeve") == "core" else None)
        px = (quotes.get(sym) or {}).get("price") or p["avg"]
        pnl[name] = pnl.get(name, 0.0) + (px - p["avg"]) * p["qty"]
    return {name: min(0.0, v) for name, v in pnl.items() if name}


def review(state, names, quotes, t, records):
    """Grade every strategy that has a full batch. Returns the updated records and a list of changes."""
    records = {n: dict(records.get(n) or {"mult": 1.0, "streak": 0, "since": None, "pf": None}) for n in names}
    held = open_losses(state, quotes)
    batches = {}
    for name, rec in records.items():
        rows = [x["realized"] for x in state["trades"] if key(x) == name and "realized" in x
                and (rec["since"] is None or x["ts"] > rec["since"])]
        if len(rows) < MIN_TRADES:
            continue
        gain, loss = sum(r for r in rows if r > 0), -sum(r for r in rows if r < 0)
        rec.update(pf=round(min(PF_CAP, gain / loss if loss else PF_CAP), 3), since=t.isoformat())
        batches[name] = (sum(rows) + held.get(name, 0.0), len(rows))
    graded = [r["pf"] for r in records.values() if r["pf"] is not None]
    moves = []
    for name, (net, n) in batches.items():
        rec = records[name]
        if net <= 0:
            rec["streak"] = min(rec["streak"], 0) - 1
            rec["mult"] = max(FLOOR, rec["mult"] * CUT)
        elif rec["pf"] >= median(graded):
            rec["streak"] = max(rec["streak"], 0) + 1
            if rec["streak"] >= WINS_TO_REWARD:
                rec["mult"] = min(CEIL, rec["mult"] * RAISE)
        else:
            rec["streak"] = 0
        rec["mult"] = round(rec["mult"], 4)
        result = f"win #{rec['streak']}" if rec["streak"] > 0 else "loss" if rec["streak"] < 0 else "behind peers"
        moves.append(f"{name} {net:+.2f} over {n} trades ({result}) -> {rec['mult']:.0%}")
    return records, moves
