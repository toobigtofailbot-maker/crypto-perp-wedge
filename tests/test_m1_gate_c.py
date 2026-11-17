"""M1 Gate C software approvals in disposable repositories only."""

import json
from pathlib import Path

import pytest

from test_canon_intake_spec_writer import _fixture_repo, _sha, _write, _assert_no_write
from tools.canon_intake import spec_writer as writer


ROOT = Path(__file__).resolve().parents[1]


def m1_gate_fixture(repo, symbol="ETHUSDT", clock="15m"):
    proposed, gate_path, gate = _fixture_repo(repo, ROOT)
    spec = json.loads(proposed.read_text())
    spec = json.loads(json.dumps(spec).replace("BTCUSDT", symbol))
    old_clock = spec["timeframe_and_data"]["primary_timeframe"]
    spec = json.loads(json.dumps(spec).replace(old_clock, clock))
    spec["timeframe_and_data"]["confirmation_timeframes"] = []
    spec["instruments"]["venue_assumption"] = "Binance USDT-M perpetual"
    spec["pre_registration_support"]["variant_manifest_ref"] = "VM-9999"
    gate.update(schema_version=writer.M1_APPROVAL_VERSION, m1_scope={
        "package": "CPW-EDGEPATH-A2-M1-ETH-FIRST-REAL-SCIENCE-01",
        "instrument": symbol, "timeframe": clock, "venue": "Binance USDT-M", "market_type": "perpetual",
        "mode": "TEST_ONLY",
    })
    gate["approved_content_sha256"] = _sha(_write(proposed, spec))
    _write(gate_path, gate)
    return proposed, gate_path, gate


@pytest.mark.parametrize("symbol,clock", [
    ("ETHUSDT", "15m"), ("ETHUSDT", "1h"), ("BTCUSDT", "15m"), ("BTCUSDT", "1h"), ("SOLUSDT", "15m"),
])
def test_explicit_m1_scope_uses_native_writer_once(tmp_path, symbol, clock):
    proposed, gate_path, gate = m1_gate_fixture(tmp_path, symbol, clock)
    record = writer.write_approved_strategy_spec(repo_root=tmp_path, proposed_content_path=proposed,
                                                 gate_c_path=gate_path)
    assert record["m1_scope"] == gate["m1_scope"]
    assert record["approval_schema_version"] == writer.M1_APPROVAL_VERSION
    assert record["approved_content_sha256"] == gate["approved_content_sha256"]
    before = (tmp_path / writer.AUDIT_PATH).read_bytes()
    with pytest.raises(writer.GateCWriteError):
        writer.write_approved_strategy_spec(repo_root=tmp_path, proposed_content_path=proposed,
                                            gate_c_path=gate_path)
    assert (tmp_path / writer.AUDIT_PATH).read_bytes() == before


@pytest.mark.parametrize("change", ["symbol", "clock", "venue", "legacy", "execution", "content", "extra"])
def test_m1_scope_does_not_relax_native_refusals(tmp_path, change):
    proposed, gate_path, gate = m1_gate_fixture(tmp_path)
    if change == "symbol":
        gate["m1_scope"]["instrument"] = "BTCUSDT"
    elif change == "clock":
        gate["m1_scope"]["timeframe"] = "1h"
    elif change == "venue":
        gate["m1_scope"]["venue"] = "spot"
    elif change == "legacy":
        gate["schema_version"] = "gate_c_strategy_spec_approval_v1"
    elif change == "execution":
        gate["authorizes_execution"] = True
    elif change == "content":
        gate["approved_content_sha256"] = "sha256:" + "0" * 64
    else:
        gate["m1_scope"]["unbounded_symbols"] = True
    _write(gate_path, gate)
    with pytest.raises(writer.GateCWriteError):
        writer.write_approved_strategy_spec(repo_root=tmp_path, proposed_content_path=proposed,
                                            gate_c_path=gate_path)
    _assert_no_write(tmp_path)


def test_m1_native_audit_failure_rolls_back_target(tmp_path, monkeypatch):
    proposed, gate_path, _ = m1_gate_fixture(tmp_path)

    def fail(_):
        raise OSError("TEST_ONLY audit write failure")

    monkeypatch.setattr(writer, "_open_audit", fail)
    with pytest.raises(writer.GateCWriteError, match="rolled back"):
        writer.write_approved_strategy_spec(repo_root=tmp_path, proposed_content_path=proposed,
                                            gate_c_path=gate_path)
    _assert_no_write(tmp_path)
