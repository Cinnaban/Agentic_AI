from datetime import datetime, timedelta

import pytest

from agentic_trader import shadow_models as sm
from test_quant_suite import bars


def test_every_model_finds_a_planted_signal_out_of_sample():
    pytest.importorskip("sklearn")
    try:
        import lightgbm  # noqa: F401
    except (ImportError, OSError):  # OSError: libomp missing
        pytest.skip("lightgbm unavailable")
    out = sm.evaluate(bars(n=1200, ar=0.35, seed=9), "5minute")
    assert set(out) == set(sm.MODELS)
    for name, m in out.items():
        assert m["edge"] and m["beats_base_log_loss"] and m["rmse_vs_naive"] < 1, (name, m)


def test_ranking_finds_a_planted_signal_and_not_noise():
    def universe(ar):
        start = datetime(2020, 1, 1)
        return {f"S{s}": [dict(b, ts=start + timedelta(days=i)) for i, b in enumerate(bars(n=900, ar=ar, seed=s))]
                for s in range(12)}

    current = {"current": sm.current}
    signal = sm.evaluate_ranking(universe(0.35), models=current)["current"]
    noise = sm.evaluate_ranking(universe(0.0), models=current)["current"]
    assert signal["ic"] > 0.1 and signal["long_short_t"] > 3
    assert abs(noise["ic"]) < 0.06 and abs(noise["long_short_t"]) < 2.5


def test_ranking_universe_is_picked_by_trading_value_as_of_each_date():
    start = datetime(2020, 1, 1)
    series = {f"S{s}": [dict(b, ts=start + timedelta(days=i), volume=1000 * (s + 1))
                        for i, b in enumerate(bars(n=200, seed=1))] for s in range(12)}
    for b in series["S0"][150:]:
        b["volume"] = 10**9  # becomes the most traded only from here on

    panel = sm.build_panel(series, 5, top=10)
    assert "S0" not in panel[(start + timedelta(days=100)).date()][0]
    assert "S0" in panel[(start + timedelta(days=180)).date()][0]
