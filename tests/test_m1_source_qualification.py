"""Source-qualification grammar using disposable metadata, never source authority."""

import hashlib
import json

import pytest

from test_m1_historical_preflight import source_for
from tools.research_autonomy.m1_source import M1HistoricalSource, M1StudyQualification


def qualified_source(symbol="ETHUSDT", clock="15m"):
    source = source_for(symbol, clock)
    documents = {
        "provenance": "TEST_ONLY provenance",
        "terms": "TEST_ONLY permitted research terms",
        "epoch": json.dumps({"instrument": symbol, "epoch_id": source.epoch_id,
                             "epoch_window": source.epoch_window.model_dump(),
                             "basis": "historical_exchange_evidence", "evidence_refs": ["TEST_ONLY"]}),
        "fees": json.dumps({"instrument": symbol, "fee_epoch": source.costs.fee_epoch.model_dump(),
                            "fee_bps_taker": 5., "fee_bps_maker": 2., "tier": "TEST_ONLY",
                            "evidence_refs": ["TEST_ONLY"]}),
        "slippage": json.dumps({"method": "fixed_bps", "bps": 1., "evidence_refs": ["TEST_ONLY"]}),
        "funding": json.dumps({"funding_notional": "exchange_settlement_mark",
                               "event_timestamp": "actual_exchange_funding_time", "signal_use": "cost_only"}),
    }
    sha = lambda role: "sha256:" + hashlib.sha256(documents[role].encode()).hexdigest()
    raw = source.model_dump(mode="json")
    raw.update(provenance_sha256=sha("provenance"), epoch_evidence_sha256=sha("epoch"),
               terms_evidence_sha256=sha("terms"))
    raw["costs"].update(funding_notional="exchange_settlement_mark", fee_schedule_sha256=sha("fees"),
                        slippage_model_sha256=sha("slippage"), funding_notional_approval_sha256=sha("funding"))
    source = M1HistoricalSource.model_validate_json(json.dumps(raw))
    qualification = M1StudyQualification(
        schema_version="cpw_m1_source_qualification_v2", mode="TEST_ONLY", source_identity=source.identity,
        provider="BINANCE_PUBLIC_REST", analysis_use="noncommercial_research",
        commercial_license_sha256=None, as_of_ms=source.effective_window.end_ms, documents=documents,
    )
    return source, qualification


@pytest.mark.parametrize("symbol,clock", [
    ("ETHUSDT", "15m"), ("ETHUSDT", "1h"), ("BTCUSDT", "15m"), ("BTCUSDT", "1h"), ("SOLUSDT", "1h"),
])
def test_exact_qualification_covers_requested_cells_and_third_symbol(symbol, clock):
    source, qualification = qualified_source(symbol, clock)
    qualification.require_source(source)


@pytest.mark.parametrize("role", ["provenance", "terms", "epoch", "fees", "slippage", "funding"])
def test_replaced_evidence_refuses(role):
    source, qualification = qualified_source()
    changed = qualification.model_copy(update={"documents": qualification.documents | {role: "substituted"}})
    with pytest.raises(ValueError, match="exact qualified"):
        changed.require_source(source)


def test_commercial_rights_and_source_substitution_fail_closed():
    source, qualification = qualified_source()
    changed = qualification.model_copy(update={"provider": "BINANCE_VISION",
                                              "analysis_use": "commercially_licensed_research"})
    with pytest.raises(ValueError, match="commercial source license"):
        changed.require_source(source)
    wrong, _ = qualified_source("BTCUSDT")
    with pytest.raises(ValueError, match="exact qualified"):
        qualification.require_source(wrong)
    with pytest.raises(ValueError, match="exact qualified"):
        qualification.model_copy(update={"as_of_ms": source.effective_window.end_ms - 1}).require_source(source)


@pytest.mark.parametrize("role,field,value", [
    ("epoch", "basis", "current_exchange_metadata"),
    ("epoch", "instrument", "BTCUSDT"),
    ("fees", "fee_bps_taker", 0),
    ("funding", "signal_use", "same_bar_signal"),
    ("funding", "event_timestamp", "rounded_nominal_grid"),
])
def test_even_rehashed_evidence_must_match_scientific_semantics(role, field, value):
    source, qualification = qualified_source()
    documents = dict(qualification.documents)
    doc = json.loads(documents[role]); doc[field] = value
    documents[role] = json.dumps(doc)
    digest = "sha256:" + hashlib.sha256(documents[role].encode()).hexdigest()
    raw = source.model_dump(mode="json")
    if role == "epoch":
        raw["epoch_evidence_sha256"] = digest
    else:
        raw["costs"]["fee_schedule_sha256" if role == "fees" else "funding_notional_approval_sha256"] = digest
    source = M1HistoricalSource.model_validate_json(json.dumps(raw))
    changed = qualification.model_copy(update={"documents": documents, "source_identity": source.identity})
    with pytest.raises(ValueError, match="qualification mismatch"):
        changed.require_source(source)
