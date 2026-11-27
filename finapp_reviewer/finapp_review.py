#!/usr/bin/env python3
"""FinApp weekly review generator for the Agentic_Trader paper desk.

Reads the same data the local Grafana dashboard renders (state/trader_history.db,
the "Trader History" SQLite datasource) plus the live paper state
(state/paper_live.json) and the quant-suite cache (state/quant_suite.json),
and writes a deterministic weekly review to:

    finapp_reviewer/finapp_rev_YYYY-MM-DD.txt

Sections 1-10 are pure data (no judgement). The RECOMMENDED UPDATES section is
written by the weekly review agent: pass the finished recommendations text in a
file via --recommendations and it is embedded verbatim. Without it, a PENDING
stub is emitted so the data sections are always complete on their own.

Standard library only. Strictly read-only: nothing under Agentic_Trader/ is
ever written by this script.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

REVIEWER_DIR = Path(__file__).resolve().parent
PROJECT = REVIEWER_DIR.parent
TRADER = PROJECT / "Agentic_Trader"
STATE = TRADER / "state"
DB = STATE / "trader_history.db"
LIVE = STATE / "paper_live.json"
QUANT = STATE / "quant_suite.json"
IMPROVE_LOG = STATE / "improvement_log.jsonl"

HARD_CONSTRAINTS = """HARD CONSTRAINTS (apply to every recommendation)
- Paper trading only. No live Robinhood orders. ROBINHOOD_LIVE_ORDERS=false
  must remain enforced by tests.
- No naked options. Every option structure must remain defined-risk.
- This review only recommends changes. Nothing is modified by the review."""

PENDING_STUB = """## PENDING - the weekly review agent has not analyzed this snapshot yet.
The finapp weekly review job (Hermes cron) fills this section with
priority-ordered R1..Rn recommendations, cross-referencing the previous
review's open items (NEW / CONTINUED / RESOLVED / REJECTED)."""


def _q(cur, sql, args=()):
    cur.execute(sql, args)
    return cur.fetchall()


def _f(x, nd=2):
    return "n/a" if x is None else f"{x:,.{nd}f}"


def _pct(x, nd=2):
    return "n/a" if x is None else f"{x:+.{nd}f}%"


def build(review_date: datetime) -> str:
    if not DB.exists():
        raise SystemExit(f"missing {DB} - run the paper trader / grafana_export first")
    if not LIVE.exists():
        raise SystemExit(f"missing {LIVE}")
    state = json.loads(LIVE.read_text())
    suite = json.loads(QUANT.read_text()) if QUANT.exists() else {}
    con = sqlite3.connect(DB)
    cur = con.cursor()
    L = []
    add = L.append

    # ---------- header ----------
    acc = _q(cur, "SELECT ts, start_cash, cash, equity, realized_total, fees_total, total_return_pct, regime FROM account")[0]
    acc_ts, start_cash, cash, equity, realized, fees, total_ret, regime = acc
    created = str(state.get("created", ""))[:10]
    created_dt = datetime.fromisoformat(created) if created else review_date
    weeks = (review_date - created_dt).days / 7
    days_traded = _q(cur, "SELECT COUNT(DISTINCT day) FROM trades")[0][0]
    n_trades = _q(cur, "SELECT COUNT(*) FROM trades")[0][0]
    per_day = n_trades / days_traded if days_traded else 0
    data_age = review_date - datetime.fromtimestamp(acc_ts)
    stale = "  <-- DATA STALE (>26h old; desk may not have run)" if data_age > timedelta(hours=26) else ""

    add("=" * 64)
    add(f"FinApp Weekly Review - Agentic_Trader ({state.get('user', 'bunnyhouse_mastercontrol')})")
    add(f"Review date : {review_date.date().isoformat()} ({review_date.strftime('%A')})")
    add(f"Data as of  : {datetime.fromtimestamp(acc_ts).isoformat(timespec='seconds')}{stale}")
    add("Scope       : ~/Agentic_AI/Agentic_Trader, Grafana dataset")
    add("             (state/trader_history.db = 'Trader History' datasource),")
    add("             paper trading state (state/paper_live.json), quant suite cache")
    add("=" * 64)
    add("")
    add(HARD_CONSTRAINTS)
    add("")

    # ---------- 1. account snapshot ----------
    reg = state.get("regime") or {}
    add("-" * 64)
    add("1. ACCOUNT SNAPSHOT (trader_history.db / paper_live.json)")
    add("-" * 64)
    add(f"- Equity      : ${equity:,.2f}  ({total_ret:+.2f}% vs ${start_cash:,.0f} start, account created {created}, ~{weeks:.1f} weeks)")
    add(f"- Cash        : ${cash:,.2f}  ({cash / equity * 100:.1f}% of equity)")
    add(f"- Regime      : {regime}"
        + (f" (VIX {reg.get('vix'):.1f}, SPY vol20 {reg.get('spy_vol20', 0) * 100:.1f}%, "
           f"SPY below MA50: {reg.get('spy_below_ma50')}, hedge target {reg.get('hedge_target')}, "
           f"day scale {reg.get('day_scale')})" if reg else ""))
    add(f"- Realized P/L: {realized:+,.2f}   Fees: ${fees:,.2f}")
    add(f"- Total trades: {n_trades} (~{per_day:.0f}/day over {days_traded} sessions)")
    add("")
    q = dict(_q(cur, "SELECT metric, value FROM quality"))
    sharpe, sortino = q.get("Sharpe"), q.get("Sortino")
    mdd, pf, wr = q.get("Max drawdown %"), q.get("Profit factor"), q.get("Trade win rate %")
    add(f"Quality metrics: Sharpe {_f(sharpe)} | Sortino {_f(sortino)} | Max drawdown {_pct(mdd)} |")
    add(f"Profit factor {_f(pf)}" + (" (overall < 1.0)" if pf is not None and pf < 1 else "") +
        f" | Win rate {_f(wr, 1)}%")
    add("")

    # ---------- 2. last 12 sessions ----------
    bench_daily = state.get("bench_daily") or {}
    bench_days = sorted(bench_daily)
    spy_chg = {}
    for i, d in enumerate(bench_days[1:], 1):
        spy_chg[d] = (bench_daily[d] / bench_daily[bench_days[i - 1]] - 1) * 100
    daily = _q(cur, "SELECT day, return_pct, trades FROM daily ORDER BY day DESC LIMIT 12")
    add("-" * 64)
    add("2. LAST 12 SESSIONS (daily + benchmark tables)")
    add("-" * 64)
    if daily:
        worst = min(daily, key=lambda r: r[1])
        best = max(daily, key=lambda r: r[1])
        for d, ret, n in daily:
            note = "   <-- worst day" if d == worst[0] else ("   <-- best day" if d == best[0] else "")
            spy = spy_chg.get(d)
            add(f"{d}  {_pct(ret):>8}  SPY {_pct(spy, 2) if spy is not None else '   n/a':>8}  {n:3d} trades{note}")
        win_days = sum(1 for r in daily if r[1] > 0)
        spy_win = sum(spy_chg[d] for d, _, _ in daily if d in spy_chg)
        add("")
        add(f"{win_days}/{len(daily)} green days; SPY {spy_win:+.2f}% over the same window.")
    else:
        add("no daily rows yet")
    add("")

    # ---------- 3. sleeve performance ----------
    add("-" * 64)
    add("3. SLEEVE PERFORMANCE (trades table, lifetime + desk briefing)")
    add("-" * 64)
    for sl, n, net, gains, losses, wins, closed in _q(cur, """
        SELECT sleeve, COUNT(*), SUM(realized),
               SUM(CASE WHEN realized > 0 THEN realized ELSE 0 END),
               SUM(CASE WHEN realized < 0 THEN -realized ELSE 0 END),
               SUM(CASE WHEN realized > 0 THEN 1 ELSE 0 END),
               SUM(CASE WHEN realized != 0 THEN 1 ELSE 0 END)
        FROM trades GROUP BY sleeve ORDER BY ABS(SUM(realized)) DESC"""):
        pf_s = gains / losses if losses else None
        wr_s = wins / closed * 100 if closed else None
        tag = ""
        if net is not None and net > 100:
            tag = "   (carries the account)"
        elif net is not None and net < -10:
            tag = "   (churn, negative)"
        add(f"{sl:8s} {n:4d}   {net:+10.2f}   {_f(wr_s, 1) if closed else 'n/a':>7}   {_f(pf_s):>6}{tag}")
    add("")
    for team, period, closed, net, wr_b, pf_b, best, worst, avoid, fav in _q(cur,
            "SELECT team, period, closed, net, win_rate, profit_factor, best, worst, avoid, favored FROM briefing WHERE period IN ('week','yesterday') ORDER BY team, period DESC"):
        add(f"{team} team: {period} {net:+.2f} ({closed} closed, PF {_f(pf_b)})"
            + (f"; favored: {fav}" if fav else "") + (f"; avoid: {avoid}" if avoid else ""))
    add("")

    # ---------- 4. positioning ----------
    add("-" * 64)
    add("4. POSITIONING (holdings table)")
    add("-" * 64)
    hold = _q(cur, "SELECT symbol, sleeve, weight_pct, value, pnl FROM holdings WHERE symbol != 'Cash' ORDER BY value DESC")
    cash_w = _q(cur, "SELECT weight_pct FROM holdings WHERE symbol = 'Cash'")[0][0]
    parts = [f"Cash {cash_w:.1f}%"] + [f"{s} ({sl}) {w:.1f}%" for s, sl, w, v, p in hold]
    add(" | ".join(parts))
    for s, sl, w, v, p in hold:
        add(f"  {s:6s} {v:>10,.2f}  {p:+9.2f}  ({w:.1f}% of equity)")
    if (regime == "stressed") and cash_w > 40:
        add("Heavily defensive tilt while regime = stressed: upside is capped.")
    add("")

    # ---------- 5. open options ----------
    add("-" * 64)
    add("5. OPEN OPTIONS (options table - all defined-risk)")
    add("-" * 64)
    opts = _q(cur, "SELECT symbol, kind, short_strike, long_strike, expiry, qty, credit, mark, open_pnl, collateral, max_loss FROM options")
    if opts:
        for sym, kind, ks, kl, exp, qty, credit, mark, pnl, coll, mloss in opts:
            strikes = f"{ks:g}" + (f"/{kl:g}" if kl else "")
            add(f"{sym:6s} {kind:18s} {qty} contract(s)  strike {strikes}  exp {exp}  credit ${credit:.2f}  open P/L {pnl:+.2f}")
        add(f"Total collateral: ${sum(o[9] or 0 for o in opts):,.0f} | Total max loss: ${sum(o[10] or 0 for o in opts):,.0f}")
    else:
        add("none open")
    add("")

    # ---------- 6. comparison accounts ----------
    add("-" * 64)
    add("6. COMPARISON ACCOUNTS (isolated day-strategy paper accounts)")
    add("-" * 64)
    comps = _q(cur, "SELECT team, equity, realized, closes, wins, profit_factor, max_drawdown_pct, note FROM comparison_accounts")
    if comps:
        for team, eq, real, closes, wins, pf_c, mdd_c, note in comps:
            verdict = "do NOT promote" if (pf_c is not None and pf_c < 1) else "under observation"
            add(f"{team:7s}: ${eq:,.2f}  {real:+.2f}  {closes} closes, {wins} wins, PF {_f(pf_c)}  maxDD {_pct(mdd_c)}  -> {verdict}")
    else:
        add("none running")
    add("")

    # ---------- 7. quant gate ----------
    add("-" * 64)
    add("7. QUANT GATE (latest pre-trade scores, quant_suite.json)")
    add("-" * 64)
    for mode_name, label in (("day", "day-team candidates"), ("options", "options candidates"), ("long", "growth/core ETFs")):
        rows = [(k.split(":", 1)[1], r) for k, r in (suite.get("symbols") or {}).items()
                if k.startswith(mode_name + ":") and "error" not in r]
        if not rows:
            continue
        ts = max(str(r.get("ts") or "") for _, r in rows)
        items = []
        for sym, r in sorted(rows):
            s = r.get("score")
            item = f"{sym} {s:+.2f}" if s is not None else f"{sym} n/a"
            if r.get("veto"):
                item += " (vetoed)"
            elif r.get("edge"):
                item += " (edge)"
            items.append(item)
        add(f"{label} (as of {ts[:16]}): " + " | ".join(items))
    add("")

    # ---------- 8. desk & allocation ----------
    add("-" * 64)
    add("8. DESK & ALLOCATION (paper_live.json desk state)")
    add("-" * 64)
    desk = state.get("desk") or {}
    if desk:
        add(f"stance: {desk.get('stance')} | day ret {desk.get('day_ret', 0) * 100:+.2f}% | week ret {desk.get('week_ret', 0) * 100:+.2f}%")
        for a, m in (desk.get("mandates") or {}).items():
            add(f"  mandate {a:8s}: budget {m.get('budget_pct', 0) * 100:.1f}%  scale {m.get('scale', 1)}  allow_new {m.get('allow_new')}"
                + (f"  ({m['note']})" if m.get("note") else ""))
        alloc = state.get("alloc") or {}
        mults = alloc.get("mult") or {}
        if mults:
            add("alloc multipliers: " + " | ".join(f"{k} {v:.2f}" for k, v in mults.items()) +
                f"   (as of {str(alloc.get('ts', ''))[:16]})")
        if desk.get("options_note"):
            add(f"options note: {desk['options_note']}")
        if desk.get("day_note"):
            add(f"day note: {desk['day_note']}")
        for note in desk.get("notes") or []:
            add(f"  note: {note}")
    else:
        add("no desk state recorded yet")
    add("")

    # ---------- 9. improvement loop ----------
    add("-" * 64)
    add("9. AUTOMATED IMPROVEMENT LOOP STATUS (improve.py)")
    add("-" * 64)
    if IMPROVE_LOG.exists():
        lines = [l for l in IMPROVE_LOG.read_text().splitlines() if l.strip()]
        add(f"improvement_log.jsonl: {len(lines)} run(s) recorded")
        for line in lines[-3:]:
            try:
                e = json.loads(line)
                m = e.get("metrics") or {}
                add(f"  {str(e.get('ts'))[:16]}  IC {m.get('ic', 0):+.3f}  hit {m.get('hit_rate', 0):.3f}  "
                    f"promoted={e.get('model_promoted')}  params {e.get('params_before')} -> {e.get('params_after')}")
            except Exception:
                add("  " + line[:100])
    else:
        add("state/improvement_log.jsonl does NOT exist: improve.py (walk-forward ridge")
        add("regression + bounded parameter sweep with out-of-sample promotion guards)")
        add("has never run on this deployment. This is the sanctioned safe path for")
        add("future automated updates.")
    add("")

    # ---------- 10. benchmark reconciliation ----------
    add("-" * 64)
    add("10. BENCHMARK RECONCILIATION (benchmark vs account tables)")
    add("-" * 64)
    bench_last = _q(cur, "SELECT day, account_pct, spy_pct, excess_pct FROM benchmark ORDER BY day DESC LIMIT 1")
    bench_first = _q(cur, "SELECT day FROM benchmark ORDER BY day LIMIT 1")
    if bench_last:
        d, ap, sp, ex = bench_last[0]
        add(f"benchmark panel (since first tracked day {bench_first[0][0]}): account {_pct(ap)} | SPY {_pct(sp)} | excess {_pct(ex)}  (as of {d})")
        add(f"account panel (since ${start_cash:,.0f} start {created}): total return {_pct(total_ret)}")
        gap = ap - total_ret
        add(f"gap: {gap:+.2f} pts - expected baseline difference, not a bug: the benchmark panel")
        add("baselines at the first day with equity logs (equity was already off $5,000 by then),")
        add("the account panel baselines at the account start. Label panels accordingly so")
        add("dashboard and review agree on what each number means.")
    else:
        add("no benchmark rows yet")
    add("")

    con.close()
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--date", default=None, help="review date YYYY-MM-DD (default: today)")
    ap.add_argument("--recommendations", default=None, help="path to finished RECOMMENDED UPDATES text to embed")
    ap.add_argument("--out", default=str(REVIEWER_DIR), help="output directory (default: finapp_reviewer/)")
    args = ap.parse_args()

    review_date = datetime.fromisoformat(args.date) if args.date else datetime.now()
    data = build(review_date)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"finapp_rev_{review_date.date().isoformat()}.txt"

    if args.recommendations:
        rec = Path(args.recommendations).read_text().rstrip() + "\n"
    else:
        rec = PENDING_STUB + "\n"

    body = f"""
================================================================
RECOMMENDED UPDATES (priority order)
================================================================
{rec}
"""
    target.write_text(data + body)
    print(f"wrote {target}")


if __name__ == "__main__":
    sys.exit(main())
