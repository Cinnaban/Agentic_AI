from datetime import datetime, timedelta, timezone
from unittest import mock
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from agentic_trader import event_research as research
from agentic_trader import quant_suite
from agentic_trader.sec_events import SecEvents


def test_sec_backfill_includes_archives_and_rejects_missing_timestamp():
    client = SecEvents("Research test contact@example.com")
    recent = {"form": ["8-K", "10-Q"], "accessionNumber": ["a", "b"],
              "acceptanceDateTime": ["2025-03-01T22:00:00Z", "2025-03-02T22:00:00Z"],
              "filingDate": ["2025-03-01", "2025-03-02"], "items": ["2.02,9.01", ""]}
    older = {"form": ["8-K/A"], "accessionNumber": ["c"],
             "acceptanceDateTime": ["2024-06-01T18:00:00Z"],
             "filingDate": ["2024-06-01"], "items": ["9.01"]}
    responses = [{"0": {"ticker": "AAA", "cik_str": 1}},
                 {"filings": {"recent": recent, "files": [
                     {"filingTo": "2024-12-31", "name": "CIK0000000001-submissions-001.json"}]}},
                 older]
    with mock.patch.object(client, "_get", side_effect=responses):
        data = client.filings("aaa", datetime(2024, 1, 1).date())
    assert [event["accession"] for event in data["events"]] == ["c", "a"]
    assert data["events"][1]["items"] == ["2.02", "9.01"]
    recent["acceptanceDateTime"][0] = "2025-03-01T22:00:00"
    with mock.patch.object(client, "_get", return_value={"filings": {"recent": recent}}):
        with pytest.raises(ValueError, match="lacks a timezone"):
            client.filings("AAA", datetime(2024, 1, 1).date())


def test_event_alignment_delays_and_excludes_future_filings():
    events = [{"accepted_at": "2025-01-03T22:00:00Z", "items": ["2.02"]},
              {"accepted_at": "2025-01-08T22:00:00Z", "items": []}]
    times = ["2025-01-03T22:05:00Z", "2025-01-04T22:00:00Z",
             "2025-01-06T15:00:00Z", "2025-01-10T23:00:00Z"]
    assert research.event_features(times, events).tolist() == [[0, 0], [1, 1], [1, 1], [1, 0]]
    assert research._decision_time("2025-01-06T00:00:00Z", "day").isoformat() == "2025-01-06T14:30:00+00:00"
    with pytest.raises(ValueError, match="timezone"):
        research.event_features(["2025-01-06T15:00:00"], events)


def _daily_sample():
    rng = np.random.default_rng(42)
    eastern = ZoneInfo("America/New_York")
    days = []
    current = datetime(2024, 1, 1, tzinfo=eastern)
    while len(days) < 420:
        if current.weekday() < 5:
            days.append(current)
        current += timedelta(days=1)
    events = [{"accession": str(i), "accepted_at": (days[i] + timedelta(hours=12)).isoformat(),
               "items": ["2.02"]} for i in range(10, len(days) - 5, 20)]
    stamps = [day.astimezone(timezone.utc).isoformat() for day in days]
    decisions = [research._decision_time(stamp, "day") for stamp in stamps]
    flags = research.event_features(decisions, events)[:, 0]
    ret = rng.normal(0, 0.001, len(days))
    ret[1:] += flags[:-1] * 0.012 * rng.choice([-1, 1], len(days) - 1)
    close = 100 * np.exp(np.cumsum(ret))
    bars = [{"ts": stamp, "close": float(px), "volume": float(1000 + rng.integers(100))}
            for stamp, px in zip(stamps, close)]
    event_data = {"symbol": "AAA", "since": "2023-12-01",
                  "collected_at": (days[-1] + timedelta(days=1)).isoformat(), "events": events}
    return event_data, {"symbol": "AAA", "interval": "day", "bars": bars}


def test_daily_volatility_model_is_paired_and_detects_synthetic_event_effect():
    events, bars = _daily_sample()
    result = research.evaluate(events, bars)
    assert result["all"]["baseline"]["n"] == result["all"]["event_model"]["n"]
    assert result["distinct_events"]["out_of_sample"] >= 2
    assert result["all"]["event_model"]["rmse"] < result["all"]["baseline"]["rmse"]
    assert result["event_windows"]["event_model"]["n"] > 0


def test_insufficient_events_and_uncovered_history_fail_explicitly():
    events, bars = _daily_sample()
    events["events"] = []
    with pytest.raises(ValueError, match="Insufficient distinct events"):
        research.evaluate(events, bars)
    events["since"] = "2025-01-01"
    with pytest.raises(ValueError, match="first feature window"):
        research.evaluate(events, bars)


def test_intraday_never_labels_overnight_or_missing_bar(monkeypatch):
    events, data = _daily_sample()
    days = [datetime.fromisoformat(row["ts"]) for row in data["bars"][:40]]
    times = [day.replace(hour=14, minute=30) + timedelta(minutes=5 * i)
             for day in days for i in range(20) if i != 10]
    rng = np.random.default_rng(11)
    prices = 100 * np.exp(np.cumsum(rng.normal(0, 0.001, len(times))))
    data.update(interval="5minute", bars=[{"ts": ts.isoformat(), "close": float(price), "volume": 1000}
                                         for ts, price in zip(times, prices)])
    monkeypatch.setattr(research, "MIN_TRAIN_EVENTS", 0)
    monkeypatch.setattr(research, "MIN_TEST_EVENTS", 0)
    # Include an event in the holdout so event-window metrics are defined.
    events["events"] += [{"accession": "holdout", "accepted_at": (days[25] + timedelta(hours=12)).isoformat(),
                          "items": []}]
    result = research.evaluate(events, data)
    valid = sum(times[i + 1] - times[i] == timedelta(minutes=5)
                and times[i].date() == times[i + 1].date()
                for i in range(30, len(times) - 1))
    expected = sum(len(test) for _, test in quant_suite.purged_walk_forward(valid, horizon=1))
    assert result["all"]["baseline"]["n"] == expected


def test_output_refuses_to_overwrite(tmp_path):
    path = tmp_path / "events.json"
    research._save_new(path, {"a": 1})
    with pytest.raises(FileExistsError):
        research._save_new(path, {"a": 2})
    assert path.read_text().strip() == '{\n  "a": 1\n}'


def test_intraday_collection_paginates_and_deduplicates_boundary():
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    boundary = start + timedelta(days=60)
    bar = {"begins_at": boundary.isoformat(), "open_price": "10", "high_price": "11", "low_price": "9",
           "close_price": "10.5", "volume": 100}
    data = mock.Mock()
    data._call.return_value = {"results": [{"symbol": "AAA", "bars": [bar]}]}
    rows, coverage = research._intraday_bars(data, "AAA", start, start + timedelta(days=120))
    assert len(rows) == 1
    assert coverage["interpolated_excluded"] == 0
    assert data._call.call_count == 2
    assert data._call.call_args_list[0].args[1]["end_time"] == boundary.isoformat()
    assert data._call.call_args_list[1].args[1]["start_time"] == boundary.isoformat()


def test_intraday_collection_reports_interpolated_only_period():
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    data = mock.Mock()
    data._call.return_value = {"results": [{"symbol": "AAA", "bars": [{"interpolated": True}]}]}
    rows, coverage = research._intraday_bars(data, "AAA", start, start + timedelta(days=60))
    assert not rows
    assert coverage["interpolated_excluded"] == 1
    assert len(coverage["windows_without_actual_bars"]) == 1
