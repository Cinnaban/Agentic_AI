"""Collect SEC events and market bars and evaluate event features offline.

Run ``python -m agentic_trader.event_research --help``. This module never places trades
or changes the paper trader's models, configuration, or state.
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

from . import quant_suite as quant
from .compute import ridge_fit, ridge_predict
from .config import load_env_files
from .sec_events import SecEvents

EASTERN = ZoneInfo("America/New_York")
EVENT_FEATURES = ("filings_24h_to_6d", "earnings_filings_24h_to_6d")
MIN_TRAIN_EVENTS = 5
MIN_TEST_EVENTS = 2


def _timestamp(value):
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"Timestamp must include a timezone: {value!r}")
    return parsed.astimezone(timezone.utc)


def _decision_time(value, interval):
    timestamp = _timestamp(value)
    if interval == "5minute":
        return timestamp + timedelta(minutes=5)
    # Robinhood daily bars are stamped at 00:00 UTC on their trading date.
    if timestamp.time() == datetime.min.time():
        day = timestamp.date()
    else:
        day = timestamp.astimezone(EASTERN).date()
    return datetime(day.year, day.month, day.day, 9, 30, tzinfo=EASTERN).astimezone(timezone.utc)


def _save_new(path, data):
    text = json.dumps(data, indent=2, allow_nan=False) + "\n"
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as output:
        output.write(text)


def collect_events(symbol, days):
    if days <= 0:
        raise ValueError("days must be positive")
    load_env_files()
    now = datetime.now(timezone.utc)
    result = SecEvents(os.getenv("SEC_USER_AGENT")).filings(symbol, (now - timedelta(days=days)).date())
    result["collected_at"] = now.isoformat()
    result["source"] = "SEC EDGAR submissions"
    return result


def _intraday_bars(data, symbol, start, end):
    rows = {}
    cursor = start
    interpolated = 0
    empty_windows = []
    while cursor < end:
        until = min(cursor + timedelta(days=60), end)
        body = data._call("get_equity_historicals", {
            "symbols": [symbol], "start_time": cursor.isoformat(), "end_time": until.isoformat(),
            "interval": "5minute", "bounds": "regular",
        }, 3600)
        results = body.get("results", [])
        if len(results) != 1 or results[0].get("symbol") != symbol:
            raise ValueError(f"{symbol}: missing or ambiguous historical-bars response for {cursor} to {until}")
        if not results[0].get("bars") and until - cursor >= timedelta(days=14):
            raise ValueError(f"{symbol}: no bars returned for {cursor} to {until}")
        usable = 0
        for bar in results[0].get("bars", []):
            if bar.get("interpolated"):
                interpolated += 1
                continue
            usable += 1
            timestamp = _timestamp(bar["begins_at"])
            row = {"ts": timestamp, "open": float(bar["open_price"]), "high": float(bar["high_price"]),
                   "low": float(bar["low_price"]), "close": float(bar["close_price"]),
                   "volume": float(bar["volume"])}
            if timestamp in rows and rows[timestamp] != row:
                raise ValueError(f"{symbol}: conflicting bars at {timestamp}")
            rows[timestamp] = row
        if not usable:
            empty_windows.append({"start": cursor.isoformat(), "end": until.isoformat()})
        cursor = until
    return [rows[at] for at in sorted(rows)], {
        "interpolated_excluded": interpolated, "windows_without_actual_bars": empty_windows}


def collect_bars(symbol, interval, days):
    if days <= 0:
        raise ValueError("days must be positive")
    from .robinhood.data import RobinhoodData

    load_env_files()
    now = datetime.now(timezone.utc)
    symbol = symbol.upper()
    data = RobinhoodData()
    if interval == "5minute":
        rows, coverage = _intraday_bars(data, symbol, now - timedelta(days=days), now)
    else:
        rows = data.bars([symbol], interval, days, bounds="regular").get(symbol, [])
        coverage = {}
    if not rows:
        raise ValueError(f"{symbol}: no {interval} bars returned")
    # Do not train on a partially completed bar.
    if interval == "day":
        rows = [row for row in rows if _decision_time(row["ts"], interval).astimezone(EASTERN).date()
                < now.astimezone(EASTERN).date()]
    else:
        rows = [row for row in rows if _timestamp(row["ts"]) + timedelta(minutes=5) <= now]
    if not rows:
        raise ValueError(f"{symbol}: no completed {interval} bars returned")
    return {"symbol": symbol, "interval": interval, "source": "Robinhood regular-session bars",
            "requested_days": days, "collected_at": now.isoformat(),
            "collection_coverage": coverage,
            "bars": [dict(row, ts=_timestamp(row["ts"]).isoformat()) for row in rows]}


def _active(at, accepted):
    age = at - accepted
    return (timedelta(days=1) <= age <= timedelta(days=6)
            and accepted.astimezone(EASTERN).date() < at.astimezone(EASTERN).date())


def event_features(bar_times, events):
    """Features use only filings accepted >=24h earlier and on an earlier Eastern date.

    SEC acceptance time is not guaranteed to be the original publication time. The
    extra delay is a conservative assumption, not proof of historical availability.
    """
    parsed = [(_timestamp(event["accepted_at"]), "2.02" in event["items"]) for event in events]
    output = np.zeros((len(bar_times), len(EVENT_FEATURES)), dtype=float)
    for i, value in enumerate(bar_times):
        at = _timestamp(value)
        for accepted, earnings in parsed:
            if _active(at, accepted):
                output[i, 0] += 1
                output[i, 1] += int(earnings)
    return output


def _standardise(train, test):
    mean, std = train.mean(axis=0), train.std(axis=0)
    std = np.where(std < 1e-12, 1.0, std)
    return (train - mean) / std, (test - mean) / std


def _metrics(pred, actual):
    if not np.all(np.isfinite(pred)) or not np.all(np.isfinite(actual)):
        raise ValueError("Non-finite model predictions or targets")
    return {"n": len(actual),
            "rmse": float(np.sqrt(np.mean((pred - actual) ** 2))),
            "mae": float(np.mean(np.abs(pred - actual))),
            "ic": quant.spearman_ic(pred, actual)}


def evaluate(events_data, bars_data):
    symbol = bars_data["symbol"]
    if events_data["symbol"] != symbol:
        raise ValueError("Event and bar symbols must match")
    interval = bars_data["interval"]
    if interval not in ("5minute", "day"):
        raise ValueError("Only 5minute and day bars are supported")
    rows = bars_data["bars"]
    times = [_timestamp(row["ts"]) for row in rows]
    if any(a >= b for a, b in zip(times, times[1:])):
        raise ValueError("Bar timestamps must be unique and strictly increasing")
    if not rows:
        raise ValueError("No bars supplied")
    if _timestamp(events_data["collected_at"]) < _decision_time(times[-1], interval):
        raise ValueError("Event snapshot predates the last bar")
    close = np.asarray([float(row["close"]) for row in rows])
    volume = np.asarray([float(row["volume"]) for row in rows])
    if not np.all(np.isfinite(close)) or np.any(close <= 0) or not np.all(np.isfinite(volume)) or np.any(volume < 0):
        raise ValueError("Bars must have finite positive closes and non-negative volume")
    if len(rows) < quant.MIN_BARS + 31:
        raise ValueError("Not enough completed bars for the baseline and walk-forward splits")

    base, returns, _, start = quant.build_features(close, volume, h=1)
    decision_times = [_decision_time(value, interval) for value in times[start:start + len(returns)]]
    if (decision_times[0] - timedelta(days=6)).date() < datetime.fromisoformat(events_data["since"]).date():
        raise ValueError("Events were not collected far enough back to cover the first feature window")
    features = event_features(decision_times, events_data["events"])
    target = np.abs(returns) if interval == "day" else returns
    if interval == "5minute":
        valid = np.array([times[i + 1] - times[i] == timedelta(minutes=5)
                          and times[i].astimezone(EASTERN).date() == times[i + 1].astimezone(EASTERN).date()
                          for i in range(start, start + len(target))])
        base, features, target = base[valid], features[valid], target[valid]
        decision_times = [at for at, keep in zip(decision_times, valid) if keep]
    combined = np.column_stack((base, features))
    folds = list(quant.purged_walk_forward(len(target), horizon=1))
    if not folds or sum(len(test) for _, test in folds) < quant.MIN_OOS:
        raise ValueError("Not enough out-of-sample bars for walk-forward evaluation")
    accepted_events = [(event["accession"], _timestamp(event["accepted_at"])) for event in events_data["events"]]
    def active_ids(indices):
        return {accession for i in indices for accession, accepted in accepted_events
                if _active(decision_times[i], accepted)}

    train_events = set().union(*(active_ids(train) for train, _ in folds))
    test_events = set().union(*(active_ids(test) for _, test in folds))
    if len(train_events) < MIN_TRAIN_EVENTS or len(test_events) < MIN_TEST_EVENTS:
        raise ValueError(f"Insufficient distinct events: {len(train_events)} in training folds and {len(test_events)} "
                         f"out of sample; need at least {MIN_TRAIN_EVENTS} and {MIN_TEST_EVENTS}")
    predictions, augmented, observed, masks = [], [], [], []
    for train, test in folds:
        btrain, btest = _standardise(base[train], base[test])
        etrain, etest = _standardise(combined[train], combined[test])
        predictions.extend(ridge_predict(ridge_fit(btrain, target[train], 10.0), btest))
        augmented.extend(ridge_predict(ridge_fit(etrain, target[train], 10.0), etest))
        observed.extend(target[test])
        masks.extend(features[test, 0] > 0)
    baseline, candidate, actual = map(np.asarray, (predictions, augmented, observed))
    mask = np.asarray(masks, dtype=bool)
    return {
        "symbol": symbol, "interval": interval,
        "target": "next consecutive same-session 5-minute log return" if interval == "5minute"
                  else "absolute next available daily log return",
        "method": "expanding purged walk-forward ridge; identical folds and alpha=10",
        "event_features": list(EVENT_FEATURES), "folds": len(folds),
        "distinct_events": {"training_folds": len(train_events), "out_of_sample": len(test_events)},
        "coverage": {"first_bar": times[0].isoformat(), "last_bar": times[-1].isoformat(),
                     "events_since": events_data["since"], "events_collected_at": events_data["collected_at"],
                     "bar_collection": bars_data.get("collection_coverage", {})},
        "all": {"baseline": _metrics(baseline, actual), "event_model": _metrics(candidate, actual)},
        "event_windows": {"baseline": _metrics(baseline[mask], actual[mask]),
                          "event_model": _metrics(candidate[mask], actual[mask])},
        "warning": "Research only. SEC acceptance is not a verified publication timestamp; "
                   "event windows and returns overlap. This does not model option prices or transaction costs.",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    events = commands.add_parser("collect-events", help="backfill SEC 8-K metadata")
    events.add_argument("symbol")
    events.add_argument("--days", type=int, default=730)
    events.add_argument("--output", required=True)
    bars = commands.add_parser("collect-bars", help="capture completed Robinhood bars")
    bars.add_argument("symbol")
    bars.add_argument("--interval", choices=("5minute", "day"), required=True)
    bars.add_argument("--days", type=int, required=True)
    bars.add_argument("--output", required=True)
    run = commands.add_parser("evaluate", help="compare event-conditioned and baseline models")
    run.add_argument("--events", required=True)
    run.add_argument("--bars", required=True)
    run.add_argument("--output", required=True)
    args = parser.parse_args()
    if args.command == "collect-events":
        result = collect_events(args.symbol, args.days)
    elif args.command == "collect-bars":
        result = collect_bars(args.symbol, args.interval, args.days)
    else:
        with open(args.events, encoding="utf-8") as source:
            event_data = json.load(source)
        with open(args.bars, encoding="utf-8") as source:
            bars_data = json.load(source)
        result = evaluate(event_data, bars_data)
    _save_new(args.output, result)
    print(f"Saved {args.command} output to {args.output}")
    coverage = result.get("collection_coverage", {})
    if coverage.get("interpolated_excluded") or coverage.get("windows_without_actual_bars"):
        print(f"Coverage warning: excluded {coverage['interpolated_excluded']} interpolated bars; "
              f"{len(coverage['windows_without_actual_bars'])} windows have no actual bars.")


if __name__ == "__main__":
    main()
