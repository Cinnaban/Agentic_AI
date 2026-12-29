"""Shadow comparison of candidate models against the quant gate's ridge + logistic pair. Research only: nothing in the
trading path imports this module, so it cannot change a paper trade.

Every model gets the same features, standardisation and purged walk-forward folds as quant_suite. Hyperparameters are
fixed up front (heavily regularised) and never tuned on the test folds. Needs requirements-research.txt.

Run: python -m agentic_trader.shadow_models          (desk symbols, all models)
     python -m agentic_trader.shadow_models --wide   (ranking only, large universe; needs SEC_USER_AGENT)
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone

import numpy as np

from . import quant_suite as q
from .compute import ridge_fit, ridge_predict
from .config import STATE_DIR

OUT = STATE_DIR / "shadow_models.json"
# (interval, days back, bars ahead); Robinhood keeps about 3 months of 5-minute bars
SETS = [("5minute", 90, 1), ("day", 3650, 1), ("day", 3650, 5)]
RANK_DAYS, RANK_HORIZON = 3650, 5
MIN_OOS = 200
MIN_NAMES = 10  # a date needs this many stocks before they can be ranked against each other
WIDE_OUT = STATE_DIR / "shadow_ranking_wide.json"
WIDE_CANDIDATES, WIDE_TOP = 600, 150


def current(Xtr, y, Xte):
    """What the quant gate runs today."""
    up = (y > 0).astype(float)
    return ridge_predict(ridge_fit(Xtr, y, 10.0), Xte), q.logit_prob(q.logit_fit(Xtr, up), Xte)


def elastic_net(Xtr, y, Xte):
    from sklearn.linear_model import ElasticNet, LogisticRegression

    sd = y.std() or 1.0  # returns are tiny; an unscaled penalty would zero every coefficient
    reg = ElasticNet(alpha=0.01, l1_ratio=0.5, max_iter=5000).fit(Xtr, y / sd)
    clf = LogisticRegression(penalty="elasticnet", solver="saga", l1_ratio=0.5, C=0.1, max_iter=2000,
                             random_state=0).fit(Xtr, y > 0)
    return reg.predict(Xte) * sd, clf.predict_proba(Xte)[:, 1]


def lightgbm(Xtr, y, Xte):
    from lightgbm import LGBMClassifier, LGBMRegressor

    kw = dict(n_estimators=100, learning_rate=0.02, num_leaves=7, min_child_samples=100, reg_lambda=5.0,
              random_state=0, n_jobs=1, verbose=-1)
    reg = LGBMRegressor(**kw).fit(Xtr, y)
    clf = LGBMClassifier(**kw).fit(Xtr, y > 0)
    return reg.predict(Xte), clf.predict_proba(Xte)[:, 1]


MODELS = {"ridge+logistic (current)": current, "elastic-net": elastic_net, "lightgbm": lightgbm}


def evaluate(bars, interval="day", models=MODELS, folds=5, horizon=1):
    """Out-of-sample metrics per model for one symbol, or None when there is too little history."""
    c = np.array([b["close"] for b in bars if b.get("close")], dtype=float)
    v = np.array([b.get("volume") or 0 for b in bars if b.get("close")], dtype=float)
    if len(c) < 2 * MIN_OOS + 30:
        return None
    X, y, _, _ = q.build_features(c, v, horizon)
    splits = list(q.purged_walk_forward(len(y), folds, horizon=horizon))
    A = np.concatenate([y[te] for _, te in splits])
    up = (A > 0).astype(float)
    # no-skill forecast: the up-rate seen in training, never the test block's own
    base = np.concatenate([np.full(len(te), (y[tr] > 0).mean()) for tr, te in splits])
    ppy = q.PPY[interval] / horizon
    held = A[::horizon]  # returns that do not overlap, so none is earned twice
    out = {}
    for name, fit in models.items():
        P, U = [], []
        for tr, te in splits:
            Xtr, Xte = q._standardise(X[tr], X[te])
            pred, p_up = fit(Xtr, y[tr], Xte)
            P.append(pred)
            U.append(p_up)
        p, pu = np.concatenate(P), np.concatenate(U)
        pos = (p[::horizon] > 0).astype(float)
        net = pos * held - q.COST_BPS / 1e4 * np.abs(np.diff(np.r_[0.0, pos]))
        ic, auc, hit = q.spearman_ic(p, A), q.auc_roc(pu, up), float((np.sign(p) == np.sign(A)).mean())
        out[name] = {"n_oos": len(A), "ic": ic, "auc": auc, "hit_rate": hit,
                     "edge": bool(ic > 0 and (auc or 0.5) > 0.5 and hit > 0.5),
                     "beats_base_log_loss": bool(q.log_loss(pu, up) < q.log_loss(base, up)),
                     "rmse_vs_naive": float(np.sqrt(((p - A) ** 2).mean()) / np.sqrt((A ** 2).mean())),
                     "sharpe": q.perf(net, ppy)["sharpe"], "buy_hold_sharpe": q.perf(held, ppy)["sharpe"]}
    return out


def build_panel(series, horizon, top=None):
    """{date: (symbols, X, y)}. Features are scored against that day's other stocks and y is the forward return
    minus that day's average. `top` keeps only the most traded stocks as of each date (trailing 60 bars)."""
    days = {}
    for sym, bars in series.items():
        rows = [b for b in bars if b.get("close")]
        if len(rows) < 100:
            continue
        c = np.array([b["close"] for b in rows], dtype=float)
        v = np.array([b.get("volume") or 0 for b in rows], dtype=float)
        X, y, _, start = q.build_features(c, v, horizon)
        for i, (x, target) in enumerate(zip(X, y), start):
            traded = float(np.mean(c[max(i - 59, 0):i + 1] * v[max(i - 59, 0):i + 1]))
            days.setdefault(rows[i]["ts"].date(), []).append((sym, x, target, traded))
    panel = {}
    for day in sorted(days):
        members = sorted(days[day], key=lambda m: -m[3])[:top] if top else days[day]
        if len(members) >= MIN_NAMES:
            syms, X, y, _ = zip(*members)
            X, y = np.array(X), np.array(y)
            panel[day] = (syms, q._standardise(X)[0], y - y.mean())
    return panel


def _t(x):
    sd = np.std(x, ddof=1)
    return float(np.mean(x) / sd * np.sqrt(len(x))) if sd > 0 else 0.0


def _rank_stats(days, preds, horizon):
    """Score predictions on non-overlapping rebalances, averaged over the `horizon` possible starting days."""
    runs = []
    for offset in range(horizon):
        ics, spread, excess, prev = [], [], [], {}
        for (syms, _, y), p in zip(days[offset::horizon], preds[offset::horizon]):
            k = max(len(syms) // 5, 1)
            order = np.argsort(p)
            w = {syms[i]: 1 / k for i in order[-k:]}
            w.update({syms[i]: -1 / k for i in order[:k]})
            turnover = {s: abs(w.get(s, 0) - prev.get(s, 0)) for s in {*w, *prev}}
            long_turnover = sum(abs(max(w.get(s, 0), 0) - max(prev.get(s, 0), 0)) for s in turnover)
            ics.append(q.spearman_ic(p, y))
            spread.append(y[order[-k:]].mean() - y[order[:k]].mean() - q.COST_BPS / 1e4 * sum(turnover.values()))
            excess.append(y[order[-k:]].mean() - q.COST_BPS / 1e4 * long_turnover)
            prev = w
        half = len(ics) // 2
        runs.append({"periods": len(ics), "ic": np.mean(ics), "ic_t": _t(ics),
                     "ic_first_half": np.mean(ics[:half]), "ic_second_half": np.mean(ics[half:]),
                     "long_short_bps": np.mean(spread) * 1e4, "long_short_t": _t(spread),
                     "long_only_excess_bps": np.mean(excess) * 1e4, "long_only_t": _t(excess)})
    return {k: float(np.mean([r[k] for r in runs])) for k in runs[0]}


def evaluate_ranking(series, horizon=RANK_HORIZON, models=MODELS, folds=5, top=None):
    """Pooled walk-forward test of which stocks beat the others over the next `horizon` bars; splits are by date."""
    panel = build_panel(series, horizon, top)
    if len(panel) < 2 * MIN_OOS:
        return None
    days = list(panel.values())
    out = {}
    for name, fit in models.items():
        tested, preds = [], []
        for tr, te in q.purged_walk_forward(len(days), folds, horizon=horizon):
            X = np.vstack([days[i][1] for i in tr])
            y = np.concatenate([days[i][2] for i in tr])
            Xtr, Xte = q._standardise(X, np.vstack([days[i][1] for i in te]))
            p = fit(Xtr, y, Xte)[0]
            tested += [days[i] for i in te]
            preds += np.split(p, np.cumsum([len(days[i][0]) for i in te])[:-1])
        out[name] = _rank_stats(tested, preds, horizon)
    return out


def summarise(results):
    """Average each model's metrics over the symbols of one bar interval."""
    out = {}
    for name in next(iter(results.values()), {}):
        rows = [r[name] for r in results.values()]
        out[name] = {"symbols": len(rows)}
        for k in ("auc", "ic", "hit_rate", "rmse_vs_naive", "sharpe", "buy_hold_sharpe"):
            out[name][k] = float(np.mean([r[k] for r in rows if r[k] is not None]))
        for k in ("edge", "beats_base_log_loss"):
            out[name][k] = sum(r[k] for r in rows)
    return out


def large_caps(n=WIDE_CANDIDATES):
    """The n largest NYSE/Nasdaq companies in the SEC's list (ordered by size), one ticker per company, no funds.
    It is today's list, so companies that shrank or delisted are missing."""
    import requests

    r = requests.get("https://www.sec.gov/files/company_tickers_exchange.json",
                     headers={"User-Agent": os.environ["SEC_USER_AGENT"]}, timeout=30)
    r.raise_for_status()
    seen, out = set(), []
    for cik, name, ticker, exchange in r.json()["data"]:
        if exchange in ("NYSE", "Nasdaq") and cik not in seen and not re.search(r"\bETF\b|\bFUND\b", name, re.I):
            seen.add(cik)
            out.append(ticker.replace("-", "."))
    return out[:n]


def wide():
    """The ranking test on a rule-picked universe, current model only."""
    from .robinhood.data import RobinhoodData

    series = RobinhoodData().bars(large_caps(), "day", RANK_DAYS, ttl=3600)
    name = "ridge+logistic (current)"
    res = evaluate_ranking(series, models={name: MODELS[name]}, top=WIDE_TOP)[name]
    res["passed"] = bool(res["long_short_t"] >= 2 and res["ic_first_half"] > 0 and res["ic_second_half"] > 0)
    report = {"ts": datetime.now(timezone.utc).isoformat(), "horizon": RANK_HORIZON, "candidates": sorted(series),
              "top_traded": WIDE_TOP, "result": res}
    WIDE_OUT.parent.mkdir(exist_ok=True)
    WIDE_OUT.write_text(json.dumps(report, indent=1))
    print(f"{len(series)} candidates, top {WIDE_TOP} by trading value on each date")
    print({k: round(v, 4) for k, v in res.items()})
    print(f"saved {WIDE_OUT}")


def main():
    if "--wide" in sys.argv[1:]:
        return wide()
    from .paper_live import Cfg
    from .robinhood.data import RobinhoodData

    c, data = Cfg(), RobinhoodData()
    symbols = sorted(set(c.etfs) | set(c.day_symbols) | set(c.opt_symbols))
    report = {"ts": datetime.now(timezone.utc).isoformat(), "sets": {}}
    for interval, days, horizon in SETS:
        results = {}
        for sym, bars in sorted(data.bars(symbols, interval, days, ttl=3600).items()):
            res = evaluate(bars, interval, horizon=horizon)
            if res:
                results[sym] = res
        skipped = sorted(set(symbols) - set(results))
        key = f"{interval}, {horizon} ahead"
        report["sets"][key] = {"summary": summarise(results), "symbols": results, "skipped": skipped}
        print(f"\n{key}: {len(results)} symbols" + (f", skipped {', '.join(skipped)}" if skipped else ""))
        for name, s in report["sets"][key]["summary"].items():
            print(f"  {name:26s} AUC {s['auc']:.3f}  IC {s['ic']:+.3f}  hit {s['hit_rate']:.1%}  "
                  f"RMSE/naive {s['rmse_vs_naive']:.3f}  edge {s['edge']}/{s['symbols']}  "
                  f"beats base log loss {s['beats_base_log_loss']}/{s['symbols']}  "
                  f"Sharpe {s['sharpe']:+.2f} (buy&hold {s['buy_hold_sharpe']:+.2f})")
    stocks = sorted((set(c.day_symbols) | set(c.opt_symbols)) - set(c.etfs) - {c.hedge})  # ETFs would double-count
    series = data.bars(stocks, "day", RANK_DAYS, ttl=3600)
    report["ranking"] = {"horizon": RANK_HORIZON, "stocks": sorted(series), "models": evaluate_ranking(series)}
    print(f"\nranking {len(series)} stocks, {RANK_HORIZON} days ahead (top fifth vs bottom fifth, after costs)")
    for name, s in (report["ranking"]["models"] or {}).items():
        print(f"  {name:26s} IC {s['ic']:+.3f} (t {s['ic_t']:+.2f}; halves {s['ic_first_half']:+.3f}/"
              f"{s['ic_second_half']:+.3f})  long-short {s['long_short_bps']:+.1f}bp (t {s['long_short_t']:+.2f})  "
              f"long-only vs average {s['long_only_excess_bps']:+.1f}bp (t {s['long_only_t']:+.2f})  "
              f"periods {s['periods']:.0f}")
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(report, indent=1))
    print(f"\nsaved {OUT}")


if __name__ == "__main__":
    main()
