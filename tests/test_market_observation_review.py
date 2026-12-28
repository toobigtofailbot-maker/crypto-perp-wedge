"""Sealed bytes to verified rows, end to end, with the real U01 reader and the real M1 probe. Generated fixtures only."""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from decimal import Decimal, getcontext

import pytest

from tests.test_a1_batch_review import Batch
from tests.test_edgepath_observation_capture import (
    DAY, EPOCH, FORMS, H8, HOUR, LEVELS, M15, REPO, START, Tape, bars, forbid_file_access, listed, no_network,
)
from tests.test_edgepath_observation_capture import T as H0
from tools.data_ingestion import edgepath_observation_contract as contract
from tools.data_ingestion import m1_public_source_probe as m1
from tools.hermes.a1_shadow.contracts import Rejected, digest, encoded
from tools.research_advisory import a1_batch_review as u01
from tools.research_advisory import market_observation_review as obs

pytestmark = pytest.mark.skipif(os.name != "nt", reason="only Windows fixed volumes are supported")
__all__ = ["forbid_file_access", "no_network", "LEVELS"]  # Shared fixtures.
T = H0 + 1002  # Just late enough to prove that the bar ending at H0 closed; still within the settlement tolerance.
LATER = H0 + 4 * HOUR


def iso(ms):
    return datetime.fromtimestamp(ms // 1000, UTC).isoformat().replace("+00:00", "Z")


def cell(symbol="BTCUSDT", timeframe="1h", at=T, epoch=EPOCH):
    return {"symbol": symbol, "contract_epoch": epoch, "timeframe": timeframe, "as_of_ms": at}


class Case:
    """One external folder: a sealed capture, a request and optionally a real U01 batch."""

    def __init__(self, root, tape, cells, *, label=LATER, coverage=(), a1=None):
        self.root, self.tape = root, tape
        self.sealed = tape.seal(root / "capture")
        self.a1 = None
        if a1:
            manifest = a1.path
            a1.save()
            batch = u01.intake(manifest)
            (root / "a1.json").write_bytes(encoded(batch))
            self.a1, self.a1_sha = (manifest, root / "a1.json"), batch["content_sha256"]
        self.request = {"schema": obs.REQUEST, "request_id": "r1", "capture_sha256": self.sealed["content_sha256"],
                        "a1_observations_sha256": self.a1_sha if a1 else None, "label_as_of_ms": label,
                        "cells": list(cells), "coverage": list(coverage)}
        self.save()

    def save(self):
        (self.root / "request.json").write_bytes(encoded(self.request))

    def run(self):
        self.save()
        self.result = obs.observe(self.root / "request.json", self.root / "capture", self.a1)
        return self.result


def one(root, tape, *cells, **kw):
    result = Case(root, tape, cells or [cell()], **kw).run()
    return result["cells"][0], result["labels"][0], result


def base_tape(*symbols, at=T):
    tape = Tape().listing([listed(s) for s in symbols or ("BTCUSDT",)], START + 10)
    for s in symbols or ("BTCUSDT",):
        tape.complete(s, at)
    return tape


def around_the_hour(tape, *symbols):
    """Live feeds just before H0, the only moment that can join an hourly advisory."""
    for s in symbols:
        tape.premium(s, H0 - 5000).quote(s, H0 - 5000).snapshot(s, H0 - 5000, 500).delta(s, H0 - 5000, 495, 505, 490)
    return tape


def state(row, name):
    return row["features"][name]["state"], row["features"][name]["reason"]


# The whole chain

@pytest.fixture
def chain(tmp_path):
    """Two markets, two clocks, a changing universe, bad rows, a real advisory batch and native coverage."""
    rows = [listed("BTCUSDT"), listed("ETHUSDT"), listed("SOLUSDT", status="TRADING_HALT"), listed("1000PEPEUSDT"),
            listed("BTCUSD_PERP", quoteAsset="USD", marginAsset="BTC"), listed("ETHUSDT_261225", contractType="CURRENT_QUARTER"),
            listed("BTCUSDC", quoteAsset="USDC", marginAsset="USDC")]
    tape = Tape().listing(rows, START + 10)
    around_the_hour(tape, "BTCUSDT", "ETHUSDT").complete("BTCUSDT", T).complete("ETHUSDT", T)
    for interval in ("1h", "15m"):
        tape.klines("BTCUSDT", interval, H0, H0 + HOUR, H0 + HOUR + 2000)
    a1 = Batch(tmp_path / "a1", [("BTCUSDT", iso(H0)), ("ETHUSDT", iso(H0))], archived=True, actions={1: ("RESEARCH", "HOLD", "RESEARCH")})
    cells = [cell(s, t) for s in ("BTCUSDT", "ETHUSDT") for t in ("15m", "1h")]
    cells += [cell("BTCUSDT", at=H0), cell("ETHUSDT", at=H0)]
    cells += [cell("SOLUSDT"), cell("DOGEUSDT"), cell("BTCUSDC"), cell("1000PEPEUSDT"), cell("BTCUSDT", epoch=EPOCH + 1, at=T - 1)]
    windows = [{"symbol": s, "start_ms": START, "end_ms": H0} for s in ("BTCUSDT", "ETHUSDT")]
    return Case(tmp_path, tape, cells, coverage=windows, a1=a1)


def test_complete_chain(chain):
    result = chain.run()
    rows = result["cells"]
    assert [(r["symbol"], r["timeframe"], r["disposition"], r["reason"]) for r in rows] == [
        ("BTCUSDT", "15m", "OBSERVED", None), ("BTCUSDT", "1h", "OBSERVED", None),
        ("ETHUSDT", "15m", "OBSERVED", None), ("ETHUSDT", "1h", "OBSERVED", None),
        # On the hour itself nobody can yet hold the bar that ends there.
        ("BTCUSDT", "1h", "PARTIAL", "SOME_FEATURES_NOT_KNOWN"), ("ETHUSDT", "1h", "PARTIAL", "SOME_FEATURES_NOT_KNOWN"),
        ("SOLUSDT", "1h", "REFUSED", "TRADING_HALT"), ("DOGEUSDT", "1h", "MISSING", "NOT_LISTED"),
        ("BTCUSDC", "1h", "REFUSED", "QUOTE_OR_MARGIN_ASSET"), ("1000PEPEUSDT", "1h", "UNAVAILABLE", "NO_FEATURE_KNOWN"),
        ("BTCUSDT", "1h", "REFUSED", "CONTRACT_EPOCH_MISMATCH")]
    assert result["counts"] == {"expected": 11, "OBSERVED": 4, "PARTIAL": 2, "UNAVAILABLE": 1, "REFUSED": 3, "MISSING": 1}
    assert sum(result["label_counts"].values()) == 11 and sum(result["frames"].values()) == len(chain.tape.frames)

    values = {k: v["value"] for k, v in rows[1]["features"].items()}
    hour = [Decimal(r[4]) for r in bars(HOUR, START, H0)]
    assert Decimal(values["bar_return"]) == (hour[-1] / hour[-2] - 1).quantize(Decimal("1e-12"))
    assert values["bar_volume"] == "10" and values["mark_index_basis"] == "100" and values["mark_index_bar_basis"] == "0"
    assert Decimal(values["quote_spread"]) == (Decimal("0.1") / Decimal("100.05") * 10_000).quantize(Decimal("1e-12"))
    assert values["book_bid_depth_5"] == "8" and values["book_ask_depth_5"] == "10"  # 4+1+1+1+1 and 5 x 2
    assert (values["funding_realized_rate"], values["funding_settlement_mark"]) == ("0.0001", "101.5")
    assert values["funding_next_settlement_ms"] == H0 + H8 and values["quote_receipt_delay"] == 20
    assert rows[1]["features"]["funding_realized_rate"]["event_ms"] == H0 - H8 + 3
    assert {v["value"] for r in rows for v in r["unknown_costs"].values()} == {None}

    book = rows[1]["book_sequence"]
    assert (book["state"], book["session"], book["last_update_id"], book["updates_since_snapshot"]) == ("SYNCED", "s1", 1005, 1)
    first, last = book["first_and_last_frame"]
    assert [chain.tape.frames[n][0]["channel"] for n in (first, last)] == ["depth_snapshot", "depth_delta"]

    assert [r["a1"]["state"] for r in rows[:4]] == ["NOT_APPLICABLE", "UNAVAILABLE", "NOT_APPLICABLE", "UNAVAILABLE"]
    review, hold = rows[4], rows[5]
    assert (review["a1"]["state"], review["a1"]["decision"]) == ("JOINED", "REVIEW_QUEUE_ONLY")
    assert (hold["a1"]["state"], hold["a1"]["decision"]) == ("JOINED", "HOLD")  # Good quotes and books change nothing.
    assert state(hold, "quote_spread")[0] == state(hold, "book_spread")[0] == state(hold, "mark_index_basis")[0] == "KNOWN"
    assert state(hold, "bar_return") == ("UNKNOWN", "NO_USABLE_MESSAGE")
    own = u01.load_verified(*chain.a1)
    assert review["a1"]["row"] == own["cells"][0] and hold["a1"]["row"] == own["cells"][1]
    assert review["a1"]["row"]["observation"]["raw_sha256"]

    assert [c["state"] for c in result["native_m1_coverage"]] == ["COVERED", "COVERED"]
    assert result["native_m1_coverage"][0]["clocks"]["15m"]["bars"] == 64
    assert [x["state"] for x in result["labels"][:6]] == ["KNOWN", "UNOBSERVED", "UNOBSERVED", "UNOBSERVED", "KNOWN", "UNOBSERVED"]
    full = obs.eligibility(chain.root / "capture", chain.sealed["content_sha256"], T)
    assert full["content_sha256"] == result["listings"][0]["snapshot_sha256"]
    entries = {x["symbol"]: x["state"] for x in full["entries"]}
    assert entries == {"BTCUSDT": "ELIGIBLE_FOR_REVIEW", "ETHUSDT": "ELIGIBLE_FOR_REVIEW", "SOLUSDT": "SUSPENDED",
                       "1000PEPEUSDT": "ELIGIBLE_FOR_REVIEW", "BTCUSD_PERP": "UNSUPPORTED", "ETHUSDT_261225": "UNSUPPORTED",
                       "BTCUSDC": "UNSUPPORTED"}


def test_nothing_in_the_batch_claims_authority_or_real_data(chain):
    result = chain.run()
    text = json.dumps(result)
    assert (result["not_authority"], result["current_recommendation"], result["strategy_eligibility"]) == (True, False, "UNKNOWN")
    for row in result["cells"]:
        assert row["real_capture"] == "REAL_PASSIVE_CAPTURE_NOT_AUTHORIZED" and row["evidence_class"] == "CONTROLLED_FIXTURE"
        assert row["trade_eligibility"] == "NOT_GRANTED" and row["scientific_admission"] == "UNKNOWN"
        assert row["rights_state"] == "ABSENT"
    assert str(chain.root) not in text and "://" not in text


def test_replay_is_identical_and_independent_of_the_callers_decimal_settings(chain):
    first = encoded(chain.run())
    old = getcontext().prec
    getcontext().prec = 5
    try:
        assert encoded(chain.run()) == first
    finally:
        getcontext().prec = old


def test_load_verified_recomputes_and_refuses_an_edited_batch(chain):
    path = chain.root / "batch.json"
    paths = (chain.root / "request.json", chain.root / "capture", path, chain.a1)
    batch = chain.run()
    path.write_bytes(encoded(batch))
    assert obs.load_verified(*paths) == batch

    def forge(change):
        value = copy.deepcopy(batch)
        change(value)
        value["content_sha256"] = digest({k: v for k, v in value.items() if k != "content_sha256"})
        path.write_bytes(encoded(value))

    for change, reason in (
            (lambda v: v["cells"][5]["a1"].update(decision="REVIEW_QUEUE_ONLY"), "BATCH_MISMATCH"),
            (lambda v: v["cells"].reverse(), "BATCH_MISMATCH"), (lambda v: v["counts"].update(OBSERVED=9), "BATCH_MISMATCH"),
            (lambda v: v["labels"][0].update(state="KNOWN", outcome=1), "BATCH_MISMATCH"),
            (lambda v: v["validator"].update(repo_sha="0" * 40), "VALIDATOR_CHANGED"),
            (lambda v: v.update(schema="other"), "BATCH_VERSION")):
        forge(change)
        with pytest.raises(Rejected, match=reason):
            obs.load_verified(*paths)
    path.write_bytes(encoded(batch) + b"\n")
    with pytest.raises(Rejected, match="BATCH_MISMATCH"):
        obs.load_verified(*paths)


# F02: the universe

@pytest.mark.parametrize("change,expected", [
    ({"status": "SETTLING"}, ("DELISTED", "SETTLING")), ({"status": "PENDING_TRADING"}, ("SUSPENDED", "PENDING_TRADING")),
    ({"status": "NEW_THING"}, ("UNKNOWN", "UNRECOGNIZED_STATUS")), ({"status": None}, ("UNKNOWN", "UNRECOGNIZED_STATUS")),
    ({"contractType": "CURRENT_QUARTER"}, ("UNSUPPORTED", "CONTRACT_TYPE")),
    ({"marginAsset": "BTC"}, ("UNSUPPORTED", "QUOTE_OR_MARGIN_ASSET")),
    ({"baseAsset": "ETH"}, ("UNKNOWN", "IDENTITY_CONFLICT")), ({"pair": "ETHUSDT"}, ("UNKNOWN", "IDENTITY_CONFLICT")),
    ({"onboardDate": T + 1}, ("UNKNOWN", "CONTRACT_EPOCH")), ({"onboardDate": "1"}, ("UNKNOWN", "CONTRACT_EPOCH")),
    ({"deliveryDate": START}, ("DELISTED", "DELIVERY_DATE_PASSED")), ({"deliveryDate": None}, ("UNKNOWN", "DELIVERY_DATE")),
    ({"filters": []}, ("UNKNOWN", "RULES_INVALID")), ({"filters": None}, ("UNKNOWN", "RULES_INVALID")),
    ({"pricePrecision": 0}, ("UNKNOWN", "RULES_INVALID")),
])
def test_ineligible_contract_is_kept_with_a_reason(tmp_path, change, expected):
    tape = Tape().listing([listed("BTCUSDT", **change), listed("ETHUSDT")], START + 10)
    row, label, result = one(tmp_path, tape)
    entry = {e["symbol"]: e for e in result["listings"][0]["requested_entries"]}["BTCUSDT"]
    assert (entry["state"], entry["reason"]) == expected
    assert (row["disposition"], row["reason"], row["features"], label["state"]) == ("REFUSED", expected[1], {}, "INVALID")
    counts = result["listings"][0]["counts"]
    assert counts["entries"] == counts["listed_rows"] == 2 == sum(counts[s] for s in contract.STATES)


def test_duplicate_and_malformed_listing_rows_stay_counted(tmp_path):
    rows = [listed("BTCUSDT"), listed("BTCUSDT", onboardDate=EPOCH + 5), "junk", {"symbol": 5}, listed("ETHUSDT"),
            listed("<script>USDT")]
    row, _, result = one(tmp_path, Tape().listing(rows, START + 10))
    counts = result["listings"][0]["counts"]
    assert (row["reason"], counts["listed_rows"], counts["malformed_rows"], counts["entries"]) == ("DUPLICATE_SYMBOL", 6, 2, 3)
    assert "<script>" not in json.dumps(result)


@pytest.mark.parametrize("second,reason", [
    ([listed("ETHUSDT")], "ABSENT_FROM_LATEST_LISTING"), ([listed("BTCUSDT", status="CLOSE")], "CLOSE"),
    ([listed("BTCUSDT", onboardDate=T - HOUR)], "CONTRACT_EPOCH_MISMATCH")])
def test_later_listing_ends_the_contract_and_censors_its_label(tmp_path, second, reason):
    tape = base_tape().listing(second, T + 60_000)
    result = Case(tmp_path, tape, [cell(), cell(at=T + HOUR)]).run()
    assert [r["disposition"] for r in result["cells"]] == ["OBSERVED", "REFUSED"]
    assert result["cells"][1]["reason"] == reason
    assert (result["labels"][0]["state"], result["labels"][0]["reason"]) == ("CENSORED", reason)
    assert len(result["listings"]) == 2


def test_new_epoch_or_filters_never_inherit_data(tmp_path):
    changed = listed("BTCUSDT")
    contract_filter = next(f for f in changed["filters"] if f["filterType"] == "PRICE_FILTER")
    contract_filter["tickSize"] = "0.50"
    tape = base_tape().listing([changed], T + 1000)
    tape.delta("BTCUSDT", T + 2000, 1006, 1010, 1005)
    result = Case(tmp_path, tape, [cell(), cell(at=T + 5000)]).run()
    before, after = result["cells"]
    assert before["contract"]["contract_identity"] != after["contract"]["contract_identity"]
    assert after["disposition"] == "UNAVAILABLE" and {v["value"] for v in after["features"].values()} == {None}
    assert result["labels"][0]["reason"] == "CONTRACT_IDENTITY_CHANGED"


def test_contract_delivered_between_listing_and_cutoff_is_refused(tmp_path):
    tape = Tape().listing([listed("BTCUSDT", deliveryDate=T)], START + 10).complete("BTCUSDT", T - 1)
    result = Case(tmp_path, tape, [cell(at=T - 1), cell(at=T)]).run()
    assert [r["reason"] for r in result["cells"]] == [None, "DELIVERY_DATE_PASSED"]
    with pytest.raises(Rejected, match="DELIVERY_DATE_PASSED"):
        obs.instrument_definitions(tmp_path / "capture", result["capture"]["content_sha256"], T, ["BTCUSDT"])


def test_listing_history_is_not_invented(tmp_path):
    tape = Tape().listing([listed("BTCUSDT")], T + 1)
    result = Case(tmp_path, tape, [cell(at=T), cell(at=T + 1), cell(at=T + 2)]).run()
    assert [r["reason"] for r in result["cells"]] == ["NO_LISTING", "NO_FEATURE_KNOWN", "NO_FEATURE_KNOWN"]
    assert result["cells"][0]["contract"] is None and result["listings"][0]["history_before_first_seen"] == "UNKNOWN"


def test_stale_bad_or_regressed_listing_stops_use(tmp_path):
    stale = Tape(end=T + 2 * DAY).listing([listed("BTCUSDT")], START)
    assert one(tmp_path / "a", stale, cell(at=START + DAY + 1), label=T + DAY)[0]["reason"] == "LISTING_STALE" if (
        tmp_path / "a").mkdir() is None else None
    for name, extra, reason in (("b", b"{", "INVALID_JSON"),
                                ("c", {"serverTime": START - 9, "symbols": [listed("BTCUSDT")]}, "LISTING_REGRESSED")):
        (tmp_path / name).mkdir()
        tape = base_tape().add("exchange_info", extra, T, None)
        assert one(tmp_path / name, tape)[0]["reason"] == reason


# F05: clocks, freshness, labels

def test_nothing_received_after_the_cutoff_changes_a_row(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    short, long = base_tape(), base_tape()
    long.quote("BTCUSDT", T + 1, bid="90.0", ask="90.1").premium("BTCUSDT", T + 1, mark="50")
    long.klines("BTCUSDT", "1h", START, H0, T + 1, rows=bars(HOUR, START, H0, base=500))
    long.add("premium_index", b"{", T + 2).listing([listed("ETHUSDT")], T + 3)
    (a, _, _), (b, _, _) = one(tmp_path / "a", short), one(tmp_path / "b", long)
    assert a["features"] == b["features"] and a["disposition"] == "OBSERVED"


def test_bar_that_arrives_late_is_retrospective_only(tmp_path):
    tape = Tape().listing([listed("BTCUSDT")], START + 10).klines("BTCUSDT", "1h", START, H0 - HOUR, T)
    tape.klines("BTCUSDT", "1h", H0 - HOUR, H0, T + 1)
    row, label, _ = one(tmp_path, tape)
    assert state(row, "bar_return") == ("STALE", "LAST_CLOSED_BAR_MISSING") and label["bar_arrived_after_cutoff"] is True


@pytest.mark.parametrize("send,known", [(H0 - 900, False), (H0 + 999, False), (H0 + 1000, True), (None, False)])
def test_bar_counts_as_closed_only_when_that_is_proven(tmp_path, send, known):
    """An answer received after the close may have been written before it."""
    tape = Tape().listing([listed("BTCUSDT")], START + 10).klines("BTCUSDT", "1h", START, H0, T)
    tape.frames[-1][0]["send_ms"] = send
    row, _, result = one(tmp_path, tape)
    assert state(row, "bar_return") == (("KNOWN", None) if known else ("STALE", "LAST_CLOSED_BAR_MISSING"))
    tape = base_tape()
    tape.frames[1][0]["send_ms"] = send
    (tmp_path / "x").mkdir()
    covered = one(tmp_path / "x", tape, coverage=[WINDOW])[2]["native_m1_coverage"][0]
    assert covered["state"] == ("COVERED" if known else "REFUSED")


def test_bar_followed_by_a_later_one_is_closed(tmp_path):
    tape = Tape().listing([listed("BTCUSDT")], START + 10).klines("BTCUSDT", "15m", START, H0, H0 - 60_000)
    row = one(tmp_path, tape, cell(timeframe="15m", at=H0 - 60_000))[0]
    assert row["features"]["bar_return"]["event_ms"] == H0 - M15 - 1  # The forming bar is left out.


def test_answer_with_only_forming_or_future_bars_repairs_nothing(tmp_path):
    tape = base_tape().add("klines", b"{", T, interval="1h", window=(START, H0 - 1), limit=16)
    tape.klines("BTCUSDT", "1h", H0, H0 + HOUR, T).klines("BTCUSDT", "1h", H0 + 2 * HOUR, H0 + 3 * HOUR, T)
    row, _, result = one(tmp_path, tape)
    assert state(row, "bar_volume")[0] == "INVALID" and result["frames"]["not_usable"] == 1
    assert result["capture"]["verdicts"]["FUTURE_EVENT"] == 1


@pytest.mark.parametrize("timeframe", list(contract.STEPS))
def test_every_supported_clock_gives_features_and_labels(tmp_path, timeframe):
    step = contract.STEPS[timeframe]
    tape = Tape(start=H0 - 3 * DAY, end=H0 + 3 * DAY).listing([listed("BTCUSDT")], T - 100)
    for channel in contract.KLINES:
        tape.klines("BTCUSDT", timeframe, H0 - 2 * step, H0, T, channel)
    tape.klines("BTCUSDT", timeframe, H0, H0 + step, H0 + step + 2000)
    row, label, _ = one(tmp_path, tape, cell(timeframe=timeframe, at=T))
    close = [Decimal(b[4]) for b in bars(step, H0 - 2 * step, H0)]
    assert Decimal(row["features"]["bar_return"]["value"]) == (close[1] / close[0] - 1).quantize(Decimal("1e-12"))
    assert label["state"] == {"15m": "UNOBSERVED", "30m": "UNOBSERVED", "1h": "UNOBSERVED"}.get(timeframe, "PENDING")


def test_changed_bar_is_invalid_not_replaced(tmp_path):
    tape = base_tape().klines("BTCUSDT", "1h", H0 - HOUR, H0, T, rows=bars(HOUR, H0 - HOUR, H0, volume="11"))
    row = one(tmp_path, tape)[0]
    assert state(row, "bar_volume") == state(row, "bar_return") == ("INVALID", "CONFLICTING_BAR")
    assert row["disposition"] == "PARTIAL" and state(row, "quote_spread")[0] == "KNOWN"


@pytest.mark.parametrize("wait,quote,premium", [(9_980, "KNOWN", "KNOWN"), (9_981, "STALE", "KNOWN"), (59_991, "STALE", "STALE")])
def test_freshness_limits_are_exact(tmp_path, wait, quote, premium):
    row = one(tmp_path, base_tape(), cell(at=T + wait))[0]
    assert (state(row, "quote_spread")[0], state(row, "book_spread")[0], state(row, "mark_price")[0]) == (quote, quote, premium)


@pytest.mark.parametrize("damage,feature,expected", [
    (lambda t: t.add("book_ticker", b"{", T, session="s1"), "quote_spread", ("INVALID", "INVALID_JSON")),
    (lambda t: t.add("depth_delta", b"{", T, session="s1"), "book_spread", ("INVALID", "INVALID_JSON")),
    (lambda t: t.delta("BTCUSDT", T, 1010, 1011, 1009), "book_spread", ("INVALID", "SEQUENCE_GAP")),
    (lambda t: t.add("disconnect", b"", T, session="s1"), "book_spread", ("INVALID", "DISCONNECTED")),
    (lambda t: t.add("disconnect", b"", T, session="s1"), "quote_spread", ("UNKNOWN", "NO_USABLE_MESSAGE")),
    (lambda t: t.quote("BTCUSDT", T, bid="100.05"), "quote_spread", ("INVALID", "OFF_GRID_VALUE")),
    (lambda t: t.quote("BTCUSDT", T, u=101, b="99.0"), "quote_spread", ("INVALID", "CONFLICTING_DUPLICATE")),
    (lambda t: t.premium("BTCUSDT", T, mark="0"), "mark_index_basis", ("INVALID", "NUMBER_FORM")),
    (lambda t: t.add("funding", [], T, interval="8h", window=(START, T - 1), limit=9), "funding_realized_rate",
     ("INVALID", "EMPTY_RESPONSE")),
])
def test_bad_message_makes_only_its_own_feed_unusable(tmp_path, damage, feature, expected):
    tape = base_tape()
    damage(tape)
    row = one(tmp_path, tape)[0]
    assert state(row, feature) == expected and state(row, "bar_return")[0] == "KNOWN" and row["disposition"] == "PARTIAL"


def test_feed_recovers_only_with_new_good_data(tmp_path):
    tape = base_tape().add("book_ticker", b"{", T, session="s1").delta("BTCUSDT", T, 1010, 1011, 1009)
    tape.quote("BTCUSDT", T + 100).snapshot("BTCUSDT", T + 100, 1010)
    result = Case(tmp_path, tape, [cell(), cell(at=T + 100)]).run()
    for name in ("quote_spread", "book_spread"):
        assert [state(r, name)[0] for r in result["cells"]] == ["INVALID", "KNOWN"]


def test_old_connection_cannot_disturb_the_new_one(tmp_path):
    tape = base_tape().add("disconnect", b"", T, session="s1").quote("BTCUSDT", T, session="s2")
    tape.snapshot("BTCUSDT", T, 2000, session="s2").delta("BTCUSDT", T, 1999, 2001, 1998, session="s2")
    tape.delta("BTCUSDT", T, 1006, 1007, 1005, session="s1").quote("BTCUSDT", T, bid="99.0", session="s1")
    row, _, result = one(tmp_path, tape)
    assert row["disposition"] == "OBSERVED" and row["features"]["quote_bid"]["value"] == "100" and result["frames"]["refused"] == 2


def test_message_without_receipt_time_neither_adds_nor_removes(tmp_path):
    tape = base_tape()
    for extra in (lambda: tape.premium("BTCUSDT", T, mark="77"), lambda: tape.delta("BTCUSDT", T, 2000, 2001, 1999),
                  lambda: tape.listing([listed("ETHUSDT")], T), lambda: tape.add("book_ticker", b"{", T, session="s1")):
        extra()
        tape.frames[-1][0]["receive_ms"] = None
    row, _, result = one(tmp_path, tape)
    assert row["disposition"] == "OBSERVED" and row["features"]["mark_price"]["value"] == "101"
    assert result["frames"]["no_receipt_time"] == 4


def test_late_replays_and_dead_connections_do_no_harm(tmp_path):
    tape = base_tape().add("disconnect", b"", T, session="s1").quote("BTCUSDT", T, session="s2")
    tape.snapshot("BTCUSDT", T, 2000, session="s2").delta("BTCUSDT", T, 1999, 2001, 1998, session="s2")
    tape.quote("BTCUSDT", T, session="s2", E=T - 5000, b="98.0")  # An older state, delivered late.
    tape.delta("BTCUSDT", T, 1990, 1995, 1989, session="s2")  # Already inside the snapshot.
    tape.add("depth_delta", b"{", T, session="s1").quote("BTCUSDT", T, session="s1", bid="99.999999")
    row, _, result = one(tmp_path, tape)
    assert row["disposition"] == "OBSERVED" and row["features"]["quote_bid"]["value"] == "100"
    assert (result["frames"]["not_usable"], result["frames"]["refused"]) == (1, 2)


def test_contradicted_quote_stays_unusable_until_a_newer_event(tmp_path):
    tape = base_tape()
    first = json.loads(next(raw for e, raw in tape.frames if e["channel"] == "book_ticker"))
    tape.add("book_ticker", {**first, "b": "99.0"}, T, session="s1").add("book_ticker", first, T + 1, session="s1")
    tape.quote("BTCUSDT", T + 100)
    result = Case(tmp_path, tape, [cell(at=T + n) for n in (0, 1, 100)]).run()
    assert [state(r, "quote_spread")[0] for r in result["cells"]] == ["INVALID", "INVALID", "KNOWN"]


def test_repeats_and_late_replays_of_a_quote_change_nothing(tmp_path):
    tape = base_tape()
    first = json.loads(next(raw for e, raw in tape.frames if e["channel"] == "book_ticker"))
    tape.add("book_ticker", first, T + 3000, session="s1")  # The same state again.
    tape.add("book_ticker", {**first, "b": "99.0"}, T + 3001, session="s1").quote("BTCUSDT", T + 3002)
    tape.add("book_ticker", {**first, "E": T - 9000}, T + 3003, session="s1")  # Older than the contradiction.
    a, b = Case(tmp_path, tape, [cell(at=T + 3000), cell(at=T + 3003)]).run()["cells"]
    assert a["features"]["quote_receipt_delay"]["value"] == 20 and state(b, "quote_bid") == ("KNOWN", None)


def test_closed_connection_stays_closed_when_the_rules_change(tmp_path):
    changed = listed("BTCUSDT")
    next(f for f in changed["filters"] if f["filterType"] == "LOT_SIZE")["minQty"] = "0.002"
    tape = base_tape().add("disconnect", b"", T, session="s1").listing([changed], T + 10).quote("BTCUSDT", T + 100)
    row, _, result = one(tmp_path, tape, cell(at=T + 100))
    assert state(row, "quote_bid") == ("UNKNOWN", "NO_USABLE_MESSAGE") and result["frames"]["refused"] == 1


@pytest.mark.parametrize("order", [1, -1])
def test_two_versions_of_one_listing_are_both_refused(tmp_path, order):
    versions = [[listed("BTCUSDT")], [listed("BTCUSDT", status="TRADING_HALT")]][::order]
    tape = Tape().listing(versions[0], START + 10).listing(versions[1], START + 10).listing(versions[0], START + 10)
    tape.frames[-1][0]["receive_ms"] += 1  # Redelivery does not settle the question.
    tape.listing([listed("BTCUSDT")], T + 100)
    rows = Case(tmp_path, tape, [cell(), cell(at=T + 100)]).run()["cells"]
    assert [r["reason"] for r in rows] == ["CONFLICTING_LISTING", "NO_FEATURE_KNOWN"]


def test_nothing_from_before_a_contract_belongs_to_it(tmp_path):
    tape = Tape().listing([listed("BTCUSDT")], START + 10).listing([listed("BTCUSDT", onboardDate=T - 2000)], T - 1000)
    tape.quote("BTCUSDT", T, E=T - 6000).premium("BTCUSDT", T, time=T - 9000)
    tape.snapshot("BTCUSDT", T, 1000, E=T - 7000).delta("BTCUSDT", T, 995, 1005, 990, E=T - 7000)
    row = one(tmp_path, tape, cell(epoch=T - 2000))[0]
    assert {v["value"] for v in row["features"].values()} == {None} and row["contract"]["first_seen_ms"] == T - 1000
    assert state(row, "quote_bid") == ("INVALID", "BEFORE_CURRENT_CONTRACT")


def test_best_price_beyond_the_snapshot_page_is_unknown(tmp_path):
    tape = Tape().listing([listed("BTCUSDT")], START + 10)
    tape.snapshot("BTCUSDT", T, 1000, bids=[["100.0", "1"], ["99.0", "1"]], limit=None)
    tape.delta("BTCUSDT", T, 1000, 1001, 999, bids=[["100.0", "0"], ["50.0", "9"]])
    tape.delta("BTCUSDT", T + 5, 1002, 1003, 1001, bids=[["99.0", "0"]])
    before, after = Case(tmp_path, tape, [cell(), cell(at=T + 5)]).run()["cells"]
    assert state(before, "book_spread")[0] == "KNOWN"
    assert state(before, "book_bid_depth_5") == ("UNKNOWN", "FEWER_LEVELS_SEEN_THAN_REQUESTED")
    assert state(after, "book_spread") == state(after, "book_ask_depth_5") == ("UNKNOWN", "BEYOND_SNAPSHOT_RANGE")


def test_many_listing_refreshes_still_fit_in_one_batch(tmp_path):
    names = [listed(f"A{n}USDT") for n in range(150)]
    tape = Tape()
    for n in range(64):
        tape.listing([listed("BTCUSDT"), *names], T + n * 1000)
    result = Case(tmp_path, tape, [cell(at=T + n * 1000) for n in range(64)]).run()
    assert len(result["listings"]) == 64 and len(encoded(result)) < 1_000_000


@pytest.mark.parametrize("schedule,step,expected,native", [
    ("8h", H8, ("KNOWN", None), "SUPPORTED"), ("4h", 4 * HOUR, ("KNOWN", None), "UNSUPPORTED"),
    (None, H8, ("UNKNOWN", "SCHEDULE_UNKNOWN"), "UNKNOWN"), ("4h", H8, ("STALE", "SETTLEMENT_MISSING"), "UNKNOWN")])
def test_settlement_keeps_its_own_schedule(tmp_path, schedule, step, expected, native):
    tape = Tape().listing([listed("BTCUSDT")], START + 10).funding("BTCUSDT", START, H0, T, step=step, schedule=schedule, markPrice="")
    row = one(tmp_path, tape)[0]
    assert state(row, "funding_realized_rate") == expected
    assert (row["funding_schedule"], row["native_m1_schedule"]) == (schedule, native)
    if expected[0] == "KNOWN":  # An absent mark stays unknown. It is never zero.
        assert row["features"]["funding_realized_rate"]["event_ms"] == H0 - step + 3
        assert state(row, "funding_settlement_mark") == ("UNKNOWN", "NOT_PROVIDED_BY_SOURCE")
    assert state(row, "funding_indicated_rate") == ("UNKNOWN", "NO_USABLE_MESSAGE")


@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize("change,expected", [({}, "KNOWN"), ({"fundingRate": "0.0002"}, "INVALID")])
def test_one_settlement_seen_with_and_without_its_schedule(tmp_path, order, change, expected):
    seen = [("8h", {}), (None, change)][::order]
    tape = Tape().listing([listed("BTCUSDT")], START + 10)
    for schedule, extra in seen:
        tape.funding("BTCUSDT", START, H0, T, schedule=schedule, **extra)
    row = one(tmp_path, tape)[0]
    assert state(row, "funding_realized_rate")[0] == expected


@pytest.mark.parametrize("label,arrives,expected", [
    (H0 + 2 * HOUR - 1, None, ("PENDING", "NEXT_BAR_NOT_CLOSED")), (H0 + 2 * HOUR, None, ("UNOBSERVED", "NO_USABLE_NEXT_BAR")),
    (T + 2 * HOUR - 1, T + 2 * HOUR, ("UNOBSERVED", "NO_USABLE_NEXT_BAR")), (T + 2 * HOUR, T + 2 * HOUR, ("KNOWN", None))])
def test_label_life_cycle(tmp_path, label, arrives, expected):
    tape = base_tape()
    if arrives:
        tape.klines("BTCUSDT", "1h", H0 + HOUR, H0 + 2 * HOUR, arrives)
    row, seen, _ = one(tmp_path, tape, label=label)
    assert (seen["state"], seen["reason"]) == expected and seen["observation_id"] == row["observation_id"]
    assert (seen["outcome"] is not None) is (expected[0] == "KNOWN")


def test_label_clock_never_changes_the_row(tmp_path):
    for name in "ab":
        (tmp_path / name).mkdir()
    tape = base_tape().klines("BTCUSDT", "1h", H0, H0 + HOUR, T + HOUR)
    a, b = one(tmp_path / "a", tape, label=T)[0], one(tmp_path / "b", tape, label=LATER)[0]
    assert a == b


@pytest.mark.parametrize("change,reason", [
    (lambda r: r["cells"].append(r["cells"][0]), "DUPLICATE_CELL"), (lambda r: r.update(cells=[]), "CELL_COUNT"),
    (lambda r: r.update(cells=[cell(at=T + i) for i in range(65)]), "CELL_COUNT"), (lambda r: r.update(score=1), "CLOSED_FIELDS"),
    (lambda r: r["cells"][0].update(label="BUY"), "CLOSED_FIELDS"), (lambda r: r.update(label_as_of_ms=T - 1), "LABEL_BEFORE_CUTOFF"),
    (lambda r: r.update(label_as_of_ms=T + DAY), "CLOCK_OUTSIDE_CAPTURE"), (lambda r: r.update(capture_sha256="0" * 64), "CAPTURE_ANCHOR_MISMATCH"),
    (lambda r: r.update(capture_sha256=None), "CAPTURE_ANCHOR_REQUIRED"), (lambda r: r["cells"][0].update(as_of_ms=1.0), "CELL_CUTOFF"),
    (lambda r: r["cells"][0].update(as_of_ms=START - 1), "CLOCK_OUTSIDE_CAPTURE")])
def test_bad_request_is_refused_whole(tmp_path, change, reason):
    case = Case(tmp_path, base_tape(), [cell()])
    change(case.request)
    with pytest.raises(Rejected, match=reason):
        case.run()


def test_unsupported_clock_is_a_counted_refusal(tmp_path):
    assert one(tmp_path, base_tape(), cell(timeframe="5m"))[0]["reason"] == "UNSUPPORTED_TIMEFRAME"


@pytest.mark.parametrize("text", ["[" * 100_000, '{"schema": ' + "9" * 5000 + "}", ""], ids=["deep", "huge", "empty"])
def test_hostile_request_text_is_a_named_refusal(tmp_path, text):
    case = Case(tmp_path, base_tape(), [cell()])
    (tmp_path / "request.json").write_text(text, encoding="utf-8")
    with pytest.raises(Rejected, match="INVALID_JSON"):
        obs.observe(case.root / "request.json", case.root / "capture")


# F06: the advisory join

@pytest.fixture
def advised(tmp_path):
    a1 = Batch(tmp_path / "a1", [("BTCUSDT", iso(H0)), ("ETHUSDT", iso(H0))], archived=True)
    return Case(tmp_path, around_the_hour(Tape().listing([listed("BTCUSDT"), listed("ETHUSDT")], START + 10), "BTCUSDT", "ETHUSDT"),
                [cell("BTCUSDT", at=H0), cell("ETHUSDT", at=H0)], a1=a1), a1


def refresh(case, a1):
    """Regenerate the U01 batch from its originals, as a legitimate operator would."""
    a1.save()
    batch = u01.intake(a1.path)
    case.a1[1].write_bytes(encoded(batch))
    case.request["a1_observations_sha256"] = batch["content_sha256"]


def test_damaged_advisory_is_a_counted_state_not_a_trade_or_a_total_refusal(advised):
    case, a1 = advised
    a1.edit(0, "klines.raw.json", lambda v: v[0].__setitem__(4, "777"))
    result = case.run()
    assert {(r["a1"]["state"], r["a1"]["reason"]) for r in result["cells"]} == {("INVALID", "OBSERVATIONS_MISMATCH")}
    assert {r["a1"]["decision"] for r in result["cells"]} == {None} and result["counts"]["PARTIAL"] == 2
    refresh(case, a1)
    first, second = (r["a1"] for r in case.run()["cells"])
    assert (first["state"], first["decision"], second["state"]) == ("REFUSED", None, "JOINED")


@pytest.mark.parametrize("change,reason", [
    (lambda c: c.request.update(a1_observations_sha256="0" * 64), "A1_ANCHOR_MISMATCH"),
    (lambda c: c.a1[1].write_bytes(c.a1[1].read_bytes().replace(b'"HOLD"', b'"REVIEW"')), "OBSERVATIONS_MISMATCH"),
    (lambda c: c.a1[1].write_bytes(encoded({**json.loads(c.a1[1].read_bytes()), "validator": {"repo_sha": "0" * 40}})), "VALIDATOR_CHANGED"),
    (lambda c: c.a1[1].unlink(), "FILE_BOUND")])
def test_untrusted_advisory_batch_gives_no_decision(advised, change, reason):
    case, a1 = advised
    a1.edit(0, "advisory.json", lambda v: v.update(repo_sha="1" * 40))  # Produces a HOLD-like refusal text to edit.
    refresh(case, a1)
    before = case.a1[1].read_bytes()
    change(case)
    if case.a1[1].exists() and case.a1[1].read_bytes() == before and reason == "OBSERVATIONS_MISMATCH":
        case.a1[1].write_bytes(before.replace(b'"REFUSED"', b'"MISSING"', 1))
    result = case.run()
    assert {(r["a1"]["state"], r["a1"]["reason"], r["a1"]["decision"]) for r in result["cells"]} == {("INVALID", reason, None)}


def test_swapped_epoch_time_or_class_never_joins(tmp_path):
    a1 = Batch(tmp_path / "a1", [("BTCUSDT", iso(H0)), ("ETHUSDT", iso(H0 - HOUR))], archived=False)
    tape = Tape().listing([listed("BTCUSDT", onboardDate=EPOCH + 1), listed("ETHUSDT")], START + 10)
    case = Case(tmp_path, tape, [cell("BTCUSDT", epoch=EPOCH + 1, at=H0), cell("ETHUSDT", at=H0), cell("ETHUSDT", at=H0 - HOUR)], a1=a1)
    rows = case.run()["cells"]
    assert [(r["a1"]["state"], r["a1"]["reason"]) for r in rows][:2] == [
        ("INVALID", "CONTRACT_EPOCH_MISMATCH"), ("UNAVAILABLE", "NO_EXACT_MATCH")]
    assert rows[2]["a1"]["state"] == "JOINED" and rows[2]["a1"]["row"]["evidence_class"] == "SYNTHETIC_FIXTURE"
    real = {**rows[2]["a1"]["row"], "evidence_class": "ARCHIVED_NONCURRENT"}
    joined = obs.join_a1(cell("ETHUSDT", at=H0 - HOUR), {("ETHUSDT", H0 - HOUR): real}, None, contract.FIXTURE)
    assert (joined["state"], joined["reason"], joined["decision"]) == ("INVALID", "EVIDENCE_CLASS_MISMATCH", None)


def test_late_or_expired_advisory_stays_visible_as_such(advised):
    case, a1 = advised
    assert {r["a1"]["point_in_time"] for r in case.run()["cells"]} == {False}  # Fixture sources were captured after the as-of.
    a1.manifest["evaluation_clock"] = iso(H0 + 5 * DAY)
    refresh(case, a1)
    rows = case.run()["cells"]
    assert {(r["a1"]["state"], r["a1"]["reason"], r["a1"]["decision"]) for r in rows} == {("REFUSED", "STALE_TTL", None)}
    assert {r["disposition"] for r in rows} == {"PARTIAL"}


# F01: native M1 coverage

WINDOW = {"symbol": "BTCUSDT", "start_ms": START, "end_ms": H0}


@pytest.mark.parametrize("change,window,reason", [
    (lambda t: t.frames.pop(1), WINDOW, "NO_SEALED_RESPONSE"),
    (lambda t: None, {**WINDOW, "start_ms": START + HOUR}, "WINDOW_NOT_ON_8H_GRID"),
    (lambda t: None, {**WINDOW, "symbol": "ETHUSDT"}, "NOT_LISTED"),
    (lambda t: t.klines("BTCUSDT", "15m", START, H0, T + 1, rows=bars(M15, START, H0, volume="9")), WINDOW, "CONFLICTING_EVIDENCE"),
    # Same bars, but a field this package does not read differs.
    (lambda t: t.klines("BTCUSDT", "15m", START, H0, T + 1, rows=[[*b[:8], 987, *b[9:]] for b in bars(M15, START, H0)]),
     WINDOW, "CONFLICTING_RESPONSES")])
def test_native_coverage_refusals(tmp_path, change, window, reason):
    tape = base_tape()
    change(tape)
    result = one(tmp_path, tape, coverage=[window])[2]["native_m1_coverage"][0]
    assert (result["state"], result["reason"], result["clocks"]) == ("REFUSED", reason, None)


def test_bar_that_conflicts_elsewhere_is_not_coverage(tmp_path):
    tape = base_tape().klines("BTCUSDT", "1h", H0 - HOUR, H0, T, rows=bars(HOUR, H0 - HOUR, H0, volume="9"))
    row, _, result = one(tmp_path, tape, coverage=[WINDOW])
    assert state(row, "bar_volume") == ("INVALID", "CONFLICTING_BAR")
    assert result["native_m1_coverage"][0]["reason"] == "CONFLICTING_EVIDENCE"


@pytest.mark.parametrize("halted", [False, True])
def test_contradiction_survives_a_rules_change_or_a_halt(tmp_path, halted):
    changed = listed("BTCUSDT")
    next(f for f in changed["filters"] if f["filterType"] == "LOT_SIZE")["minQty"] = "0.002"
    tape = base_tape()
    if halted:
        tape.listing([listed("BTCUSDT", status="TRADING_HALT")], T)
    tape.klines("BTCUSDT", "1h", H0 - HOUR, H0, T, rows=bars(HOUR, H0 - HOUR, H0, volume="9"))
    tape.listing([changed], T + 10)
    result = Case(tmp_path, tape, [cell(at=T + 10)], coverage=[WINDOW]).run()
    assert result["native_m1_coverage"][0]["reason"] == "CONFLICTING_EVIDENCE"


def test_other_funding_schedule_is_not_forced_onto_the_native_grid(tmp_path):
    tape = Tape().listing([listed("BTCUSDT")], START + 10)
    for interval in ("15m", "1h"):
        tape.klines("BTCUSDT", interval, START, H0, T)
    tape.funding("BTCUSDT", START, H0, T, step=4 * HOUR, schedule="4h")
    assert one(tmp_path, tape, coverage=[WINDOW])[2]["native_m1_coverage"][0]["reason"] == "FUNDING_SCHEDULE_UNSUPPORTED"


def test_response_taken_before_its_window_closed_is_not_coverage(tmp_path):
    tape = Tape().listing([listed("BTCUSDT")], START + 10).klines("BTCUSDT", "15m", START, H0, H0 - 1000)
    assert one(tmp_path, tape, coverage=[WINDOW])[2]["native_m1_coverage"][0]["reason"] == "NO_SEALED_RESPONSE"


@pytest.mark.parametrize("rows,reason", [
    ([listed("BTCUSDT"), listed("BTCUSDT")], "DUPLICATE_SYMBOL"), ([listed("BTCUSDT", filters=[])], "RULES_INVALID"),
    ([listed("BTCUSDT", baseAsset="ETH")], "IDENTITY_CONFLICT"), ([listed("BTCUSDT", status="CLOSE")], "CLOSE"),
    ([listed("BTCUSDT", onboardDate=START + 5)], "BEFORE_CONTRACT_EPOCH")])
def test_no_coverage_for_a_contract_that_is_refused(tmp_path, rows, reason):
    tape = base_tape().listing(rows, T + 1000)
    before, after = (Case(root, tape, [cell()], coverage=[WINDOW], label=clock).run()["native_m1_coverage"][0]
                     for root, clock in ((tmp_path / "a", T), (tmp_path / "b", T + 1000)) if root.mkdir() is None)
    assert (before["state"], before["as_of_ms"]) == ("COVERED", T)  # Judged at the stated clock, not at the end.
    assert (after["state"], after["reason"]) == ("REFUSED", reason)


def test_coverage_comes_from_the_native_probe(tmp_path, monkeypatch):
    calls = []
    for name in ("fetch_public_probe", "validate_public_coverage"):
        real = getattr(m1, name)
        monkeypatch.setattr(m1, name, lambda *a, _r=real, _n=name, **k: calls.append(_n) or _r(*a, **k))
    assert one(tmp_path, base_tape(), coverage=[WINDOW])[2]["native_m1_coverage"][0]["state"] == "COVERED"
    assert calls == ["fetch_public_probe", "validate_public_coverage", "validate_public_coverage"]


# F03 / F07: command, locations, network

def arguments(case, output, **extra):
    paths = {"request": case.root / "request.json", "capture": case.root / "capture", "output": output, **extra}
    if case.a1:
        paths.update({"a1-manifest": case.a1[0], "a1-observations": case.a1[1]})
    return [str(x) for k, v in paths.items() for x in (f"--{k}", v)]


def test_command_writes_verifies_and_never_overwrites(chain, capsys):
    out, receipt = chain.root / "batch.json", chain.root / "receipt.json"
    chain.save()
    assert obs.main(arguments(chain, out)) == 3  # Written, with counted gaps.
    assert obs.main(arguments(chain, receipt, verify=out)) == 3
    value = json.loads(receipt.read_bytes())
    assert value["reproduced"] is True and value["batch_sha256"] == json.loads(out.read_bytes())["content_sha256"]
    before = out.read_bytes()
    assert obs.main(arguments(chain, out)) == 2 and out.read_bytes() == before
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {"state": "HOLD", "reason": "OUTPUT_EXISTS", "not_authority": True}


@pytest.mark.parametrize("form", sorted(FORMS))
@pytest.mark.parametrize("role", ["request", "capture", "output", "verify", "a1-manifest", "a1-observations"])
def test_every_supplied_path_is_judged_before_any_file_operation(tmp_path, capsys, forbid_file_access, role, form):
    text, reason = FORMS[form]
    paths = {k: str(tmp_path / k) for k in ("request", "capture", "output", "verify", "a1-manifest", "a1-observations")}
    paths[role] = text.format(root=tmp_path.as_posix())
    forbid_file_access()
    assert obs.main([x for k, v in paths.items() for x in (f"--{k}", v)]) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == reason


HOOK = """
import json, runpy, sys
seen = []
def hook(event, args):
    if event.startswith(("socket.connect", "socket.getaddrinfo", "socket.bind", "urllib", "http", "ftplib")):
        seen.append(event)
        raise OSError("NETWORK_DENIED")
    if event == "subprocess.Popen":
        command = args[1] if isinstance(args[1], str) else " ".join(args[1])
        if command != "git rev-parse HEAD":
            seen.append(command)
            raise OSError("CHILD_DENIED")
sys.addaudithook(hook)
if sys.argv[1] == "control":
    import socket, subprocess
    for attempt in (lambda: socket.create_connection(("127.0.0.1", 9)), lambda: subprocess.run(["curl", "x"])):
        try: attempt()
        except OSError: pass
else:
    module, sys.argv = sys.argv[1], sys.argv[1:]
    try: runpy.run_module(module, run_name="__main__")
    except SystemExit as exc: print("exit", exc.code)
print(json.dumps(seen))
"""


def test_whole_commands_use_no_network_and_only_one_git_child(chain, tmp_path):
    def run(*args):
        done = subprocess.run([sys.executable, "-B", "-c", HOOK, *map(str, args)], cwd=REPO, capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, done.stderr
        return done.stdout.splitlines()

    control = json.loads(run("control")[-1])
    assert any("socket" in x for x in control) and "curl x" in control  # The guard sees and stops both kinds.
    tape = chain.tape.write(tmp_path / "tape")
    lines = run("tools.data_ingestion.edgepath_observation_capture", "--tape", tape, "--output", tmp_path / "again")
    assert lines[-2:] == ["exit 0", "[]"] and json.loads(lines[0])["content_sha256"] == chain.sealed["content_sha256"]
    lines = run("tools.research_advisory.market_observation_review", *arguments(chain, tmp_path / "out.json"))
    assert lines[-2:] == ["exit 3", "[]"] and (tmp_path / "out.json").read_bytes() == encoded(chain.run())


def test_output_never_goes_into_a_sealed_folder(chain, capsys):
    inside = chain.root / "capture" / "new"
    chain.save()
    assert obs.main(arguments(chain, inside)) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "OUTPUT_IN_SEALED_FOLDER"
    with pytest.raises(Rejected, match="OUTPUT_IN_SEALED_FOLDER"):
        chain.tape.seal(inside)
    assert chain.run()["counts"]["OBSERVED"] == 4  # Still intact.


def test_native_definitions_come_only_from_eligible_sealed_rows(chain):
    path, sha = chain.root / "capture", chain.sealed["content_sha256"]
    source = obs.instrument_definitions(path, sha, T, ["BTCUSDT", "ETHUSDT"])
    assert source["symbols"] == [listed("BTCUSDT"), listed("ETHUSDT")]
    for symbol, reason in (("SOLUSDT", "TRADING_HALT"), ("BTCUSDC", "QUOTE_OR_MARGIN_ASSET"), ("XRPUSDT", "NOT_LISTED")):
        with pytest.raises(Rejected, match=reason):
            obs.instrument_definitions(path, sha, T, ["BTCUSDT", symbol])
    with pytest.raises(Rejected, match="NO_LISTING"):
        obs.instrument_definitions(path, sha, START, ["BTCUSDT"])
    with pytest.raises(Rejected, match="LISTING_STALE"):
        obs.instrument_definitions(path, sha, START + 2 * DAY, ["BTCUSDT"])
