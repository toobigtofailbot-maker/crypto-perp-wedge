"""Disposable financial controls. No historical data or scientific authority."""

import copy

import pandas as pd
import pytest

from lib import backtest


SOURCE = "sha256:" + "a" * 64
PROVENANCE = "sha256:" + "b" * 64


def inputs(tmp_path, *, direction=1, rate=0.01, mark=110, event_index=2):
    index = pd.date_range("2024-01-01", periods=5, freq="15min", tz="UTC")
    bars = pd.DataFrame({
        "open": [100.] * 5, "high": [120.] * 5, "low": [90.] * 5,
        "close": [100., 100., 120., 100., 100.], "volume": [1000.] * 5,
    }, index=index)
    funding = pd.DataFrame({
        "funding_rate": [rate], "mark_price": [mark], "symbol": ["ETHUSDT"],
        "source_sha256": [SOURCE],
    }, index=pd.DatetimeIndex([index[event_index]]))
    return dict(
        signal=pd.Series([float(direction)] * 5, index=index), ohlcv=bars, funding=funding,
        fee_bps_taker=0., fee_bps_maker=0., slippage_bps=0., initial_equity=1000.,
        interval="15m", gaps_path=tmp_path / "no-gaps.json", funding_cost_mode="on",
        order_size=1.,
    )


def identity(funding):
    return {
        "instrument": "ETHUSDT", "source_sha256": SOURCE, "provenance_sha256": PROVENANCE,
        "events_sha256": backtest.settlement_funding_digest(funding),
    }


def run(args):
    return backtest.run_backtest(
        **args, funding_notional_mode="exchange_settlement_mark",
        funding_settlement_identity=identity(args["funding"]),
    )


@pytest.mark.parametrize("direction,rate,expected", [
    (1, 0.01, 1.1), (-1, 0.01, -1.1), (1, -0.01, -1.1), (-1, -0.01, 1.1),
])
def test_exact_exchange_charge_and_sign(tmp_path, direction, rate, expected):
    args = inputs(tmp_path, direction=direction, rate=rate)
    result = run(args)
    assert result.funding_paid == pytest.approx(expected)
    assert result.params["funding_settlement_identity"] == identity(args["funding"])
    args["funding"]["mark_price"] = 220.
    assert run(args).funding_paid == pytest.approx(expected * 2)


@pytest.mark.parametrize("event_index,expected", [(0, 0.), (1, 0.), (2, 1.1), (4, 1.1)])
def test_event_boundary_preserves_position_eligibility(tmp_path, event_index, expected):
    assert run(inputs(tmp_path, event_index=event_index)).funding_paid == pytest.approx(expected)


def test_actual_event_timestamp_is_not_rounded_to_a_bar(tmp_path):
    args = inputs(tmp_path)
    args["funding"].index += pd.Timedelta(milliseconds=2)
    result = run(args)
    assert result.funding_paid == pytest.approx(1.1)
    assert result.equity_curve.iloc[2] == pytest.approx(1020.)
    assert result.equity_curve.iloc[3] == pytest.approx(998.9)


@pytest.mark.parametrize("mark", [None, 0, -1, float("nan"), float("inf"), True])
def test_missing_or_invalid_marks_fail_closed(tmp_path, mark):
    args = inputs(tmp_path, mark=mark)
    with pytest.raises(ValueError, match="settlement"):
        run(args)


@pytest.mark.parametrize("field,value", [
    ("symbol", "BTCUSDT"), ("source_sha256", "sha256:" + "c" * 64),
    ("mark_price", 220.), ("funding_rate", -0.01),
])
def test_source_or_event_substitution_refuses(tmp_path, field, value):
    args = inputs(tmp_path)
    binding = identity(args["funding"])
    args["funding"][field] = value
    with pytest.raises(ValueError, match="settlement"):
        backtest.run_backtest(**args, funding_notional_mode="exchange_settlement_mark",
                              funding_settlement_identity=binding)


def test_timestamp_substitution_duplicate_and_absent_authorization_refuse(tmp_path):
    args = inputs(tmp_path)
    binding = identity(args["funding"])
    args["funding"].index += pd.Timedelta(milliseconds=1)
    with pytest.raises(ValueError, match="settlement"):
        backtest.run_backtest(**args, funding_notional_mode="exchange_settlement_mark",
                              funding_settlement_identity=binding)
    with pytest.raises(ValueError, match="settlement"):
        backtest.run_backtest(**args, funding_notional_mode="exchange_settlement_mark")
    duplicate = pd.concat([args["funding"], args["funding"]])
    with pytest.raises(ValueError, match="settlement"):
        identity(duplicate)


def test_funding_drives_existing_liquidation_before_next_fill(tmp_path):
    args = inputs(tmp_path, mark=200_000, rate=0.01)
    args["ohlcv"]["close"] = 100.
    result = run(args)
    assert result.liquidated
    assert result.liquidation_timestamp == args["funding"].index[0]
    assert result.equity_curve.iloc[2] == 0.
    assert result.params["mark_price_source"] == "close"
    assert result.params["liquidation_mode"] == "zero_equity"


@pytest.mark.parametrize("mode,expected", [("entry_price", 1.), ("mark_price", 1.2)])
def test_legacy_modes_ignore_unrequested_settlement_columns(tmp_path, mode, expected):
    args = inputs(tmp_path)
    baseline = backtest.run_backtest(**args, funding_notional_mode=mode)
    changed = copy.deepcopy(args)
    changed["funding"]["mark_price"] = 9999.
    result = backtest.run_backtest(**changed, funding_notional_mode=mode)
    assert baseline.funding_paid == pytest.approx(expected)
    assert result.funding_paid == baseline.funding_paid
    pd.testing.assert_series_equal(result.equity_curve, baseline.equity_curve)
    assert result.params == baseline.params
    assert "funding_settlement_identity" not in result.params
