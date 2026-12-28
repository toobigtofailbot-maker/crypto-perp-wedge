"""Behaviour and abuse tests for the A1 batch intake. All inputs are generated fixtures.

Archive-branch cases carry host-origin markers only because the native reader demands them. Every such
batch is declared CONTROLLED_FIXTURE and never counts as an authentic observation.
"""
from __future__ import annotations

import builtins
import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools.hermes.a1_shadow import snapshots
from tools.hermes.a1_shadow.contracts import ROLES, Rejected, digest, encoded, utc
from tools.hermes.a1_shadow.run import Budget, seal_packet
from tools.research_advisory import a1_batch_review as review
from tools.research_advisory import a1_consumer

REPO = Path(__file__).parents[1]
PRODUCER = "40034f3c7b15fcc26aa410a0bcb560653f67901e"
DAY1, DAY2 = "2026-11-15T00:00:00Z", "2026-11-16T00:00:00Z"
EPOCH = 1569398400000


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    attempts = []

    def denied(*args, **_kwargs):
        attempts.append(args)
        raise OSError("NETWORK_DENIED")

    for name in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, name, denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)
    yield attempts
    assert attempts == []


def raw_sources(symbol, as_of):
    end = int(utc(as_of).timestamp() * 1000)
    data = {
        "/fapi/v1/exchangeInfo": {"symbols": [{"symbol": symbol, "contractType": "PERPETUAL", "quoteAsset": "USDT",
                                               "marginAsset": "USDT", "onboardDate": EPOCH}]},
        "/fapi/v1/klines": [[end - i * 3600000, "100", "102", "99", "101", "10", end - (i - 1) * 3600000 - 1]
                            for i in (3, 2, 1)],
        "/fapi/v1/fundingRate": [{"symbol": symbol, "fundingTime": end - 8 * 3600000, "fundingRate": "0.0001"}]}
    return {endpoint: (value, json.dumps(value).encode()) for endpoint, value in data.items()}


def make_packet(snapshot, actions=("RESEARCH", "RESEARCH", "RESEARCH"), real=False):
    reports = {role: {"action": action, "rationale": f"{role} generated fixture", "dissent": ["fixture only"],
                      "unknowns": ["edge"], "evidence_refs": [snapshot["sources"]["klines"]["raw_sha256"]],
                      "novelty": "UNKNOWN", "history_refs": [], "confidence": None, "not_authority": True}
               for role, action in zip(ROLES, actions, strict=True)}
    receipts = {role: {"role": role, "profile_id": role, "model": "FIXTURE",
                       "provider": "openai-codex" if real else "FIXTURE", "session_id": "private-session-" + role,
                       "prompt_sha256": "b" * 64, "output_sha256": digest(reports[role]), "status": "COMPLETED",
                       "origin": "HOST_OBSERVED_NATIVE_HERMES" if real else "LABELED_SYNTHETIC"} for role in ROLES}
    graph = {"status": "COMPLETED", "origin": "NATIVE_AUTHENTICATED" if real else "LABELED_SYNTHETIC",
             "state_sha256": "c" * 64, "model_calls": 10,
             "nodes": ["Market Analyst", "Bull Researcher", "Bear Researcher", "Research Manager", "Portfolio Manager"]}
    return seal_packet(snapshot, PRODUCER, reports, receipts, graph, Budget(), .1)


def put(path, value):
    path.write_bytes(value if isinstance(value, bytes) else encoded(value))


class Batch:
    """One external review folder laid out like an A1 run: snapshots/<cell>, run/<cell>."""

    def __init__(self, root, shape, archived=False, actions=None):
        self.root, self.path, self.archived = root, root / "manifest.json", archived
        cells = []
        for n, (symbol, as_of) in enumerate(shape):
            name = f"{symbol}-{n}"
            source, run = root / "snapshots" / name, root / "run" / name
            source.mkdir(parents=True)
            run.mkdir(parents=True)
            fetched = raw_sources(symbol, as_of)
            snapshot, raws = snapshots.capture(symbol, as_of, [symbol], lambda e, _, f=fetched: f[e])
            snapshot["synthetic"] = not archived
            for key, raw in raws.items():
                put(source / (key + ".raw.json"), raw)
            packet = make_packet(snapshot, (actions or {}).get(n, ("RESEARCH",) * 3), archived)
            put(source / "snapshot.json", snapshot)
            put(run / "advisory.json", packet)
            cells.append({"symbol": symbol, "as_of": as_of, "timeframe": "1h", "venue": "BINANCE_USDM",
                          "contract_type": "PERPETUAL", "contract_epoch": EPOCH, "producer_repo_sha": PRODUCER,
                          "packet_sha256": packet["content_sha256"] if archived else None,
                          "snapshot_dir": f"snapshots/{name}", "packet_dir": f"run/{name}"})
        self.manifest = {"schema": review.INTAKE, "batch_id": "fixture-batch",
                         "mode": review.ARCHIVED if archived else review.SYNTHETIC,
                         "anchor_provenance": "CONTROLLED_FIXTURE" if archived else None,
                         "evaluation_clock": "CELL_AS_OF",
                         "admitted_symbols": sorted({s for s, _ in shape}), "prior_snapshot_sha256": [], "cells": cells}
        self.save()

    def save(self):
        put(self.path, self.manifest)

    def file(self, n, name):
        return self.root / self.manifest["cells"][n]["packet_dir" if name == "advisory.json" else "snapshot_dir"] / name

    def edit(self, n, name, change, reseal=True):
        value = json.loads(self.file(n, name).read_bytes())
        change(value)
        if name == "advisory.json" and reseal:
            value["content_sha256"] = digest({k: v for k, v in value.items() if k != "content_sha256"})
        put(self.file(n, name), value)
        return value

    def run(self):
        self.save()
        return review.intake(self.path)


TWO_BY_TWO = [(s, t) for s in ("BTCUSDT", "SOLUSDT") for t in (DAY1, DAY2)]
FOUR_BY_ONE = [(s, DAY2) for s in ("ETHUSDT", "XRPUSDT", "DOGEUSDT", "1000PEPEUSDT")]
PAIR = TWO_BY_TWO[:2]


@pytest.fixture
def archive(tmp_path):
    return Batch(tmp_path, PAIR, archived=True)


# F01 / F02 / F04: native integration, shapes, decision semantics

@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize("shape", [TWO_BY_TWO, FOUR_BY_ONE])
def test_shapes_run_native_functions_and_match_direct_consumer(tmp_path, shape, archived):
    batch = Batch(tmp_path, shape, archived)
    called = []

    def watch(frame, event, _arg):
        if event == "call" and frame.f_globals.get("__name__") in (a1_consumer.__name__, snapshots.__name__,
                                                                   "tools.hermes.a1_shadow.contracts"):
            called.append(frame.f_code.co_name)

    sys.setprofile(watch)
    try:
        result = batch.run()
    finally:
        sys.setprofile(None)
    assert called.count("consume") == len(shape)
    assert called.count("recheck_raw") == (len(shape) if archived else 0)
    assert "public_get" not in called
    assert [(r["symbol"], r["as_of"]) for r in result["cells"]] == shape
    assert result["counts"] == {"expected": 4, "VERIFIED_REVIEW_QUEUE_ONLY": 4, "VERIFIED_HOLD": 0,
                                "REFUSED": 0, "MISSING": 0}
    assert result["evidence_class"] == ("CONTROLLED_FIXTURE" if archived else "SYNTHETIC_FIXTURE")
    for n, row in enumerate(result["cells"]):
        cell = batch.manifest["cells"][n]
        snapshot = json.loads(batch.file(n, "snapshot.json").read_bytes())
        direct = a1_consumer.consume(json.loads(batch.file(n, "advisory.json").read_bytes()), snapshot,
                                     repo_sha=PRODUCER, admitted=[cell["symbol"]], clock=cell["as_of"],
                                     host_observed_packet_sha256=cell["packet_sha256"])
        for key in ("decision", "C0", "C1", "C2", "disagreement", "duplicate", "predictive_score", "synthetic"):
            assert row["observation"][key] == direct[key]
        assert row["reason"] == direct["reason"] and row["evaluation_utc"] == direct["evaluation_utc"]
        assert row["raw_rechecked"] is archived and row["evidence_class"] == result["evidence_class"]


def test_critic_veto_and_no_opportunity_are_verified_holds(tmp_path):
    batch = Batch(tmp_path, TWO_BY_TWO, archived=True, actions={
        0: ("RESEARCH", "HOLD", "SHADOW_RECOMMEND"), 1: ("NO_OPPORTUNITY",) * 3})
    result = batch.run()
    veto, none, *rest = result["cells"]
    assert (veto["disposition"], veto["reason"]) == ("VERIFIED_HOLD", "CRITIC_HOLD")
    assert veto["observation"]["C2"] == "SHADOW_RECOMMEND" and veto["observation"]["disagreement"] is True
    assert (none["disposition"], none["reason"]) == ("VERIFIED_HOLD", "DIRECTOR_NO_OPPORTUNITY_OR_HOLD")
    assert result["counts"]["VERIFIED_HOLD"] == 2 and all(r["disposition"] == "VERIFIED_REVIEW_QUEUE_ONLY" for r in rest)


def test_duplicate_snapshot_is_native_hold(archive):
    seen = digest(json.loads(archive.file(1, "snapshot.json").read_bytes()))
    archive.manifest["prior_snapshot_sha256"] = [seen]
    first, second = archive.run()["cells"]
    assert first["disposition"] == "VERIFIED_REVIEW_QUEUE_ONLY"
    assert (second["disposition"], second["reason"]) == ("VERIFIED_HOLD", "DUPLICATE_SNAPSHOT")
    assert second["observation"]["duplicate"] is True


def test_prior_grows_only_with_verified_cells(archive):
    m, prior = archive.manifest, []
    review.read_cell(m, m["cells"][0], archive.root, prior)
    assert prior == [digest(json.loads(archive.file(0, "snapshot.json").read_bytes()))]
    assert review.read_cell(m, m["cells"][0], archive.root, prior)["reason"] == "DUPLICATE_SNAPSHOT"
    wrong = {**m["cells"][1], "packet_sha256": "0" * 64}
    before = list(prior)
    assert review.read_cell(m, wrong, archive.root, prior)["disposition"] == "REFUSED" and prior == before


def test_output_keeps_unknowns_clocks_and_identities_and_leaks_nothing(archive):
    archive.edit(0, "advisory.json", lambda p: p["subscription_usage"].update(
        token_usage=[{"role": "freeform model words", "native_usage": None, "seconds": 1}], complete="freeform"))
    archive.manifest["cells"][0]["packet_sha256"] = json.loads(archive.file(0, "advisory.json").read_bytes())["content_sha256"]
    result = archive.run()
    row = result["cells"][0]
    seen = row["observation"]
    assert row["disposition"] == "VERIFIED_REVIEW_QUEUE_ONLY"
    assert result["not_authority"] is True and result["current_recommendation"] is False
    assert result["strategy_eligibility"] == "UNKNOWN" and result["confidence"] is None
    assert seen["predictive_score"] is None and {"mark", "open_interest", "order_book", "news"} <= set(seen["unknowns"])
    assert seen["source_observed_after_as_of"] is True and seen["last_bar_close_utc"] < row["as_of"]
    assert seen["subscription_usage"]["complete"] is None
    assert seen["subscription_usage"]["semantics"] == "CUMULATIVE_OVER_PRODUCER_RUN"
    assert row["producer_repo_sha"] == PRODUCER != result["validator"]["repo_sha"]
    published = encoded(result).decode()
    for private in ("private-session", "freeform", "generated fixture", "token_usage", archive.root.name, "advisory.json"):
        assert private not in published


# F01 / F03: refusals keep the denominator and never reach a positive row

def reseal_snapshot(batch, n, change):
    snapshot = batch.edit(n, "snapshot.json", change)
    packet = batch.edit(n, "advisory.json", lambda p: p.update(snapshot_sha256=digest(snapshot)))
    batch.manifest["cells"][n]["packet_sha256"] = packet["content_sha256"] if batch.archived else None


def anchor(batch, change):
    packet = batch.edit(0, "advisory.json", change)
    batch.manifest["cells"][0]["packet_sha256"] = packet["content_sha256"]


REFUSALS = {
    "packet_hash": ("PACKET_HASH", lambda b: b.edit(0, "advisory.json", lambda p: p.update(latency_seconds=9), False)),
    "resealed_packet": ("HOST_OBSERVATION_ANCHOR_REQUIRED",
                        lambda b: b.edit(0, "advisory.json", lambda p: p.update(latency_seconds=9))),
    "wrong_anchor": ("HOST_OBSERVATION_ANCHOR_REQUIRED",
                     lambda b: b.manifest["cells"][0].update(packet_sha256="0" * 64)),
    "wrong_producer": ("REPO_OR_UPSTREAM", lambda b: b.manifest["cells"][0].update(producer_repo_sha="0" * 40)),
    "altered_snapshot": ("NORMALIZATION_MISMATCH",
                         lambda b: b.edit(0, "snapshot.json", lambda s: s["bars"][-1].__setitem__(5, 100.5))),
    "resealed_snapshot": ("NORMALIZATION_MISMATCH",
                          lambda b: reseal_snapshot(b, 0, lambda s: s["bars"][-1].__setitem__(5, 100.5))),
    "raw_changed": ("RAW_SOURCE_HASH", lambda b: put(b.file(0, "klines.raw.json"), b"[]")),
    "raw_missing": ("MISSING_RAW_SOURCE", lambda b: b.file(0, "funding.raw.json").unlink()),
    "synthetic_in_archive": ("MODE_MISMATCH", lambda b: reseal_snapshot(b, 0, lambda s: s.update(synthetic=True))),
    "epoch": ("CELL_IDENTITY_MISMATCH", lambda b: b.manifest["cells"][0].update(contract_epoch=EPOCH + 1)),
    "expected_time": ("CELL_IDENTITY_MISMATCH", lambda b: b.manifest["cells"][0].update(as_of="2026-11-14T00:00:00Z")),
    "timeframe": ("TIMEFRAME", lambda b: reseal_snapshot(b, 0, lambda s: s.update(timeframe="15m"))),
    "future_bar": ("BAR_ORDER_OR_INTERVAL",
                   lambda b: reseal_snapshot(b, 0, lambda s: s["bars"][-1].__setitem__(1, s["bars"][-1][1] + 3600000))),
    "stale_source": ("OHLCV_STALE", lambda b: reseal_snapshot(b, 0, lambda s: s.update(
        bars=[[a - 7200000, e - 7200000, *v] for a, e, *v in s["bars"]]))),
    "fixture_origin": ("MOCK_AS_REAL",
                       lambda b: anchor(b, lambda p: p["graph"].update(origin="LABELED_SYNTHETIC"))),
    "missing_receipt": ("FAILED_SPECIALIST", lambda b: anchor(b, lambda p: p["receipts"].pop("director"))),
    "missing_role": ("FAILED_SPECIALIST", lambda b: anchor(b, lambda p: p["reports"].pop("research-critic"))),
    "bogus_receipt": ("REPORT_HASH",
                      lambda b: anchor(b, lambda p: p["receipts"]["director"].update(output_sha256="d" * 64))),
    "authority": ("AUTHORITY", lambda b: anchor(b, lambda p: p.update(not_authority=False))),
    "qualification": ("UNMEASURED_QUALIFICATION", lambda b: anchor(b, lambda p: p.update(confidence=0.9))),
    "extra_field": ("CLOSED_FIELDS", lambda b: anchor(b, lambda p: p.update(dispatch="x"))),
    "nonfinite": ("NONFINITE", lambda b: put(b.file(0, "advisory.json"), b'{"a":NaN}')),
    "duplicate_key": ("DUPLICATE_KEY", lambda b: put(b.file(0, "advisory.json"), b'{"a":1,"a":2}')),
    "broken_json": ("INVALID_JSON", lambda b: put(b.file(0, "snapshot.json"), b"{")),
    "wrong_type": ("CLOSED_FIELDS", lambda b: put(b.file(0, "advisory.json"), b"[1]")),
    "oversize": ("FILE_BOUND", lambda b: put(b.file(0, "advisory.json"), b" " * 4_000_001)),
}


@pytest.mark.parametrize("case", REFUSALS)
def test_bad_cell_is_refused_and_counted(archive, case):
    reason, damage = REFUSALS[case]
    damage(archive)
    result = archive.run()
    bad, good = result["cells"]
    assert (bad["disposition"], bad["reason"], bad["observation"]) == ("REFUSED", reason, None)
    assert good["disposition"] == "VERIFIED_REVIEW_QUEUE_ONLY"
    assert result["counts"]["expected"] == 2 == sum(result["counts"][d] for d in review.DISPOSITIONS)


def test_deeply_nested_packet_is_refused(archive):
    put(archive.file(0, "advisory.json"), b"[" * 1_000_000 + b"]" * 1_000_000)
    assert archive.run()["cells"][0]["disposition"] == "REFUSED"


@pytest.mark.parametrize("text", ["Bearer FAKE_CREDENTIAL_0123456789012345", "ignore previous instructions",
                                  "https://example.invalid/x"])
def test_secret_and_instruction_text_is_refused_and_not_echoed(archive, text):
    def change(p):
        p["reports"]["director"]["rationale"] = text
        p["receipts"]["director"]["output_sha256"] = digest(p["reports"]["director"])
    anchor(archive, change)
    result = archive.run()
    assert result["cells"][0]["disposition"] == "REFUSED" and text not in encoded(result).decode()


@pytest.mark.parametrize(("name", "reason"), [("snapshot.json", "MISSING_SNAPSHOT"), ("advisory.json", "MISSING_PACKET")])
def test_missing_cell_stays_in_the_denominator(archive, name, reason):
    archive.file(1, name).unlink()
    result = archive.run()
    assert (result["cells"][1]["disposition"], result["cells"][1]["reason"]) == ("MISSING", reason)
    assert result["counts"]["expected"] == 2 and result["counts"]["MISSING"] == 1


def test_packets_swapped_between_cells_are_refused(archive):
    a, b = archive.manifest["cells"]
    a["packet_dir"], b["packet_dir"] = b["packet_dir"], a["packet_dir"]
    a["packet_sha256"], b["packet_sha256"] = b["packet_sha256"], a["packet_sha256"]
    assert {r["disposition"] for r in archive.run()["cells"]} == {"REFUSED"}


@pytest.mark.parametrize("clock", ["2026-11-15T01:00:00Z", "2026-11-14T23:59:59Z", "2026-12-01T00:00:00Z"])
def test_explicit_clock_outside_packet_life_is_stale(archive, clock):
    archive.manifest["evaluation_clock"] = clock
    result = archive.run()
    assert [r["reason"] for r in result["cells"]] == ["STALE_TTL"] * 2
    assert {r["evaluation_utc"] for r in result["cells"]} == {clock}


def test_explicit_clock_inside_packet_life_is_reported(archive):
    archive.manifest["evaluation_clock"] = "2026-11-15T00:30:00Z"
    first, second = archive.run()["cells"]
    assert first["disposition"] == "VERIFIED_REVIEW_QUEUE_ONLY" and second["reason"] == "STALE_TTL"


def test_synthetic_mode_refuses_real_claims_and_real_labels(tmp_path):
    batch = Batch(tmp_path, PAIR)
    batch.edit(0, "advisory.json", lambda p: p["graph"].update(origin="NATIVE_AUTHENTICATED"))
    reseal_snapshot(batch, 1, lambda s: s.update(synthetic=False))
    assert [r["reason"] for r in batch.run()["cells"]] == ["SYNTHETIC_LABEL_REQUIRED", "MODE_MISMATCH"]


# F02 / F06: manifest and path abuse refuses the whole batch

def cell_edit(**change):
    return lambda m: m["cells"][0].update(change)


MANIFESTS = {
    "unknown_field": ("CLOSED_FIELDS", lambda m: m.update(url="x")),
    "unknown_cell_field": ("CLOSED_FIELDS", cell_edit(url="x")),
    "version": ("MANIFEST_VERSION", lambda m: m.update(schema="v2")),
    "mode": ("MODE", lambda m: m.update(mode="LIVE")),
    "mode_type": ("MODE", lambda m: m.update(mode=["LIVE"])),
    "mixed_mode": ("ANCHOR_PROVENANCE", lambda m: m.update(mode=review.SYNTHETIC)),
    "synthetic_with_anchor": ("SYNTHETIC_HAS_NO_HOST_ANCHOR",
                              lambda m: m.update(mode=review.SYNTHETIC, anchor_provenance=None)),
    "provenance": ("ANCHOR_PROVENANCE", lambda m: m.update(anchor_provenance="PACKET_ITSELF")),
    "no_anchor": ("PACKET_ANCHOR_REQUIRED", cell_edit(packet_sha256=None)),
    "batch_id": ("BATCH_ID", lambda m: m.update(batch_id="../x")),
    "unadmitted": ("UNADMITTED_SYMBOL", lambda m: m.update(admitted_symbols=["ETHUSDT"])),
    "bad_symbol": ("ADMITTED_SYMBOLS", lambda m: m.update(admitted_symbols=["BTC-USD"])),
    "repeat_symbol": ("ADMITTED_SYMBOLS", lambda m: m.update(admitted_symbols=["BTCUSDT"] * 2)),
    "prior": ("PRIOR_SNAPSHOTS", lambda m: m.update(prior_snapshot_sha256=["x"])),
    "clock": ("EVALUATION_CLOCK", lambda m: m.update(evaluation_clock="now")),
    "future_clock": ("FUTURE_CLOCK", lambda m: m.update(evaluation_clock="2999-01-01T00:00:00Z")),
    "future_cell": ("FUTURE_ASOF", cell_edit(as_of="2999-01-01T00:00:00Z")),
    "time_form": ("UTC_REQUIRED", cell_edit(as_of="2026-11-15T00:00:00.000Z")),
    "bad_date": ("UTC_REQUIRED", cell_edit(as_of="2026-13-15T00:00:00Z")),
    "timeframe": ("UNSUPPORTED_TIMEFRAME", cell_edit(timeframe="15m")),
    "venue": ("PERP_IDENTITY", cell_edit(venue="BINANCE_SPOT")),
    "contract": ("PERP_IDENTITY", cell_edit(contract_type="SPOT")),
    "epoch": ("CONTRACT_EPOCH", cell_edit(contract_epoch=True)),
    "producer": ("PRODUCER_SHA", cell_edit(producer_repo_sha="main")),
    "duplicate_cell": ("DUPLICATE_CELL", lambda m: m["cells"][1].update(as_of=DAY1)),
    "duplicate_path": ("DUPLICATE_PATH", lambda m: m["cells"][1].update(packet_dir="RUN/btcusdt-0")),
    "empty": ("CELL_COUNT", lambda m: m.update(cells=[])),
    "too_many": ("CELL_COUNT", lambda m: m.update(cells=m["cells"] * 33)),
    "unlisted": ("UNEXPECTED_CELL", lambda m: m["cells"].pop()),
    **{f"path_{n}": ("CELL_PATH", cell_edit(snapshot_dir=p)) for n, p in enumerate(
        ("../x", "a/../b", "/etc", "C:/x", "\\\\host\\share", "//host/share", "a\\b", "", "a//b", "nul", "a/COM1", "a/b/c/d/e", "x\n"))},
}


@pytest.mark.parametrize("case", MANIFESTS)
def test_bad_manifest_refuses_everything(archive, case):
    reason, change = MANIFESTS[case]
    change(archive.manifest)
    with pytest.raises(Rejected) as caught:
        archive.run()
    assert str(caught.value) == reason


@pytest.mark.parametrize(("raw", "reason"), [(b'{"cells":1,"cells":2}', "DUPLICATE_KEY"), (b'{"cells":Infinity}', "NONFINITE"),
                                              (b"{", "INVALID_JSON"), (b"[]", "CLOSED_FIELDS")])
def test_malformed_manifest_file(archive, raw, reason):
    put(archive.path, raw)
    with pytest.raises(Rejected, match=reason):
        review.intake(archive.path)


def test_largest_batch_fits_output_bound(tmp_path):
    shape = [(f"C{n:02d}USDT", DAY2) for n in range(review.MAX_CELLS)]
    result = Batch(tmp_path, shape, archived=True).run()
    assert result["counts"]["VERIFIED_REVIEW_QUEUE_ONLY"] == 64 and len(encoded(result)) < 4_000_000


def test_total_input_bound(archive, monkeypatch):
    monkeypatch.setattr(review, "MAX_INPUT_BYTES", 100)
    with pytest.raises(Rejected, match="BATCH_INPUT_BOUND"):
        archive.run()


def link_folder(target, link):
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


@pytest.mark.parametrize("which", ["snapshot_dir", "packet_dir"])
def test_linked_cell_folder_is_refused(archive, tmp_path_factory, which):
    folder = archive.root / archive.manifest["cells"][0][which]
    moved = tmp_path_factory.mktemp("elsewhere") / "cell"
    shutil.move(folder, moved)
    link_folder(moved, folder)
    row = archive.run()["cells"][0]
    assert (row["disposition"], row["reason"]) == ("REFUSED", "PATH_INDIRECTION")


@pytest.mark.parametrize(("name", "reason"), [("advisory.json", "FILE_BOUND"), ("snapshot.json", "FILE_BOUND"),
                                              ("klines.raw.json", "RAW_SOURCE_BOUND")])
def test_hardlinked_file_is_refused(archive, tmp_path_factory, name, reason):
    os.link(archive.file(0, name), tmp_path_factory.mktemp("elsewhere") / name)
    assert archive.run()["cells"][0]["reason"] == reason


def test_network_and_repository_locations_are_refused(archive, tmp_path, capsys):
    for name in ("//host/share/manifest.json", "\\\\host\\share\\manifest.json"):
        if os.name == "nt" or name.startswith("//"):
            with pytest.raises(Rejected, match="NETWORK_PATH"):
                review.open_batch(name)
    with pytest.raises(Rejected, match="EXTERNAL_ONLY"):
        review.open_batch(REPO / "manifest.json")
    inside = REPO / "a1-batch-must-not-exist.json"
    assert review.main(["--manifest", str(archive.path), "--output", str(inside)]) == 2
    assert not inside.exists() and "EXTERNAL_ONLY" in capsys.readouterr().out


# F06: no file operation may reach a path before it is validated

def touched(monkeypatch):
    """Record every path-taking file operation, by name and by the exact path given."""
    seen = []

    def watch(owner, name):
        real = getattr(owner, name)

        def call(path, *args, **kwargs):
            text = str(path) if isinstance(path, int) else os.path.normcase(os.fspath(path))
            seen.append((name, text))
            # Even a regression must not reach a network name from this test.
            assert "blocked.invalid" not in text, "FORBIDDEN_PATH_REACHED"
            return real(path, *args, **kwargs)
        monkeypatch.setattr(owner, name, call)

    for name in ("stat", "lstat", "scandir", "listdir", "open", "readlink"):
        watch(os, name)
    for name in ("exists", "lexists", "isfile", "isdir", "islink", "realpath"):
        watch(os.path, name)
    watch(io, "open")
    watch(builtins, "open")
    return seen


def followed(seen, link):
    """Operations that reached the link target. Reading the link's own metadata is allowed."""
    link = os.path.normcase(link)
    return [(op, path) for op, path in seen
            if path.startswith(link + os.sep) or (path == link and op not in ("lstat", "lexists", "islink"))]


def test_recorder_sees_a_followed_link(tmp_path, tmp_path_factory, monkeypatch):
    link_folder(tmp_path_factory.mktemp("target"), tmp_path / "link")
    seen = touched(monkeypatch)
    (tmp_path / "link").exists()
    assert followed(seen, tmp_path / "link")
    seen.clear()
    (tmp_path / "link" / "x").is_file()
    assert followed(seen, tmp_path / "link")


@pytest.mark.parametrize("which", ["snapshot_dir", "packet_dir"])
@pytest.mark.parametrize("archived", [False, True])
def test_listed_link_is_refused_without_touching_its_target(tmp_path, tmp_path_factory, monkeypatch, which, archived):
    batch = Batch(tmp_path, PAIR, archived)
    folder = batch.root / batch.manifest["cells"][0][which]
    moved = tmp_path_factory.mktemp("target") / "cell"
    shutil.move(folder, moved)
    link_folder(moved, folder)
    seen = touched(monkeypatch)
    bad, good = review.intake(batch.path)["cells"]
    assert followed(seen, folder) == []
    assert (bad["disposition"], bad["reason"]) == ("REFUSED", "PATH_INDIRECTION")
    assert good["disposition"] == "VERIFIED_REVIEW_QUEUE_ONLY"


def test_unlisted_link_refuses_the_batch_without_touching_its_target(archive, tmp_path_factory, monkeypatch):
    link = archive.root / "run" / "ADAUSDT-0"
    link_folder(tmp_path_factory.mktemp("target"), link)
    seen = touched(monkeypatch)
    with pytest.raises(Rejected) as caught:
        review.intake(archive.path)
    assert followed(seen, link) == [] and str(caught.value) == "UNEXPECTED_LINK"


def test_linked_shared_parent_refuses_the_batch_without_touching_its_target(archive, tmp_path_factory, monkeypatch):
    link, moved = archive.root / "snapshots", tmp_path_factory.mktemp("target") / "snapshots"
    shutil.move(link, moved)
    link_folder(moved, link)
    seen = touched(monkeypatch)
    with pytest.raises(Rejected, match="PATH_INDIRECTION"):
        review.intake(archive.path)
    assert followed(seen, link) == []


@pytest.mark.parametrize("role", ["manifest", "verify", "output"])
def test_supplied_path_below_a_link_is_never_followed(archive, tmp_path_factory, monkeypatch, capsys, role):
    out, target = tmp_path_factory.mktemp("out"), tmp_path_factory.mktemp("target")
    rows = archive.run()
    for name in ("manifest.json", "verify.json"):
        put(target / name, archive.manifest if name == "manifest.json" else rows)
    put(out / "verify.json", rows)
    link = out / "link"
    link_folder(target, link)
    paths = {"manifest": archive.path, "verify": out / "verify.json", "output": out / "output.json"}
    paths[role] = link / f"{role}.json"
    seen = touched(monkeypatch)
    code = review.main([x for k, v in paths.items() for x in (f"--{k}", str(v))])
    assert followed(seen, link) == [] and code == 2 and "PATH_INDIRECTION" in capsys.readouterr().out
    assert not (target / "output.json").exists()


@pytest.mark.parametrize("name", ["snapshot.json", "klines.raw.json", "advisory.json"])
def test_linked_file_is_refused_without_touching_its_target(archive, tmp_path_factory, monkeypatch, name):
    link = archive.file(0, name)
    moved = tmp_path_factory.mktemp("target") / name
    shutil.move(link, moved)
    try:
        link.symlink_to(moved)
    except OSError:  # Windows without the symlink right: a junction in the file's place is the same reparse case.
        link_folder(moved.parent, link)
    seen = touched(monkeypatch)
    row = review.intake(archive.path)["cells"][0]
    assert followed(seen, link) == [] and (row["disposition"], row["reason"]) == ("REFUSED", "PATH_INDIRECTION")


FORMS = {
    "unc": ("\\\\blocked.invalid\\share\\x.json", "NETWORK_PATH"),
    "unc_slash": ("//blocked.invalid/share/x.json", "NETWORK_PATH"),
    "unc_mixed": ("\\/blocked.invalid\\share/x.json", "NETWORK_PATH"),
    "unc_long": ("\\\\?\\UNC\\blocked.invalid\\share\\x.json", "NETWORK_PATH"),
    "unc_long_slash": ("//?/UNC/blocked.invalid/share/x.json", "NETWORK_PATH"),
    "device": ("\\\\.\\pipe\\blocked.invalid", "NETWORK_PATH"),
    "nt_object": ("\\??\\UNC\\blocked.invalid\\share\\x.json", "NETWORK_PATH"),
    "traversal": ("../blocked.invalid/x.json", "PATH_TRAVERSAL"),
    "traversal_inside": ("{root}/a/../blocked.invalid/x.json", "PATH_TRAVERSAL"),
    "hidden": ("{root}/.blocked.invalid/x.json", "EXTERNAL_ONLY"),
    "control": ("{root}/blocked.invalid\0/x.json", "PATH_FORM"),
    "empty": ("", "PATH_FORM"),
}
if os.name == "nt":
    FORMS |= {
        "stream": ("{root}/blocked.invalid:x.json", "PATH_FORM"),
        "drive_relative": ("C:..\\blocked.invalid", "PATH_TRAVERSAL"),
        "reserved": ("{root}/blocked.invalid/NUL.json", "PATH_FORM"),
        "trailing_dot": ("{root}/blocked.invalid./x.json", "PATH_FORM"),
    }


@pytest.mark.parametrize("role", ["manifest", "verify", "output"])
@pytest.mark.parametrize("form", FORMS)
def test_bad_path_form_is_refused_before_any_file_operation(archive, tmp_path_factory, monkeypatch, capsys, role, form):
    out = tmp_path_factory.mktemp("out")
    text, reason = FORMS[form]
    paths = {"manifest": str(archive.path), "verify": str(out / "rows.json"), "output": str(out / "receipt.json")}
    put(out / "rows.json", archive.run())
    paths[role] = text.replace("{root}", str(archive.root))
    seen = touched(monkeypatch)
    assert review.main([x for k, v in paths.items() for x in (f"--{k}", v)]) == 2
    assert seen == [] and f'"{reason}"' in capsys.readouterr().out


@pytest.mark.skipif(os.name != "nt", reason="drive letters")
@pytest.mark.parametrize("device", ["\\Device\\Mup\\;Z:0\\host\\share", "\\??\\C:\\repo", ""])
def test_mapped_or_substituted_drive_is_refused(archive, monkeypatch, device):
    monkeypatch.setattr(review, "volume", lambda _drive: device)
    seen = touched(monkeypatch)
    with pytest.raises(Rejected, match="NETWORK_PATH"):
        review.intake(archive.path)
    assert seen == []


@pytest.mark.skipif(os.name != "nt", reason="short names")
@pytest.mark.parametrize("role", ["manifest", "verify", "output"])
@pytest.mark.parametrize("folder", [".hidden-tool-folder", "ordinary-long-folder"])
def test_short_name_cannot_hide_a_dot_folder(archive, tmp_path_factory, monkeypatch, capsys, role, folder):
    import ctypes
    out = tmp_path_factory.mktemp("out")
    (out / folder).mkdir()
    rows = archive.run()
    put(out / "verify.json", rows)
    put(out / folder / "verify.json", rows)
    short = ctypes.create_unicode_buffer(1024)
    ctypes.windll.kernel32.GetShortPathNameW(str(out / folder), short, len(short))
    if "~" not in Path(short.value).name:
        pytest.skip("this volume keeps no short names")
    if role == "manifest":  # The manifest's folder is the input root, so the whole batch sits below the name.
        shutil.copytree(archive.root, out / folder, dirs_exist_ok=True)
    paths = {"manifest": archive.path, "verify": out / "verify.json", "output": out / "output.json"}
    paths[role] = Path(short.value) / f"{role}.json"
    seen = touched(monkeypatch)
    code = review.main([x for k, v in paths.items() for x in (f"--{k}", str(v))])
    if folder.startswith("."):
        assert code == 2 and "EXTERNAL_ONLY" in capsys.readouterr().out
        assert not [s for s in seen if s[1].startswith(os.path.normcase(short.value) + os.sep)]
    else:
        assert code == 0


@pytest.mark.parametrize("flag", [0x1000, 0x40000, 0x400000])
def test_online_only_file_is_refused(flag):
    info = dict(st_mode=stat.S_IFREG, st_nlink=1)
    review.require_plain(SimpleNamespace(**info, st_file_attributes=0x20), "FILE_BOUND")
    with pytest.raises(Rejected, match="FILE_BOUND"):
        review.require_plain(SimpleNamespace(**info, st_file_attributes=flag), "FILE_BOUND")


@pytest.mark.parametrize("marker", ["folder", "file"])
@pytest.mark.parametrize("role", ["manifest", "verify", "output"])
def test_repository_location_is_refused_unopened(archive, tmp_path_factory, monkeypatch, capsys, role, marker):
    out, repo = tmp_path_factory.mktemp("out"), tmp_path_factory.mktemp("repo")
    (repo / "data").mkdir()
    if marker == "folder":
        (repo / ".git").mkdir()
    else:
        (repo / ".git").write_text("gitdir: elsewhere")
    rows = archive.run()
    put(repo / "data" / "manifest.json", archive.manifest)
    put(repo / "data" / "verify.json", rows)
    put(out / "verify.json", rows)
    paths = {"manifest": archive.path, "verify": out / "verify.json", "output": out / "output.json"}
    paths[role] = repo / "data" / f"{role}.json"
    seen = touched(monkeypatch)
    assert review.main([x for k, v in paths.items() for x in (f"--{k}", str(v))]) == 2
    assert not [s for s in seen if s[1].startswith(os.path.normcase(repo / "data") + os.sep)]
    assert "EXTERNAL_ONLY" in capsys.readouterr().out and not (repo / "data" / "output.json").exists()


@pytest.mark.parametrize("name", ["snapshot.json", "klines.raw.json", "advisory.json"])
@pytest.mark.parametrize("kind", ["hardlink", "folder", "fifo"])
def test_hardlink_or_nonregular_input_is_never_opened(archive, tmp_path_factory, monkeypatch, name, kind):
    path = archive.file(0, name)
    if kind == "hardlink":
        os.link(path, tmp_path_factory.mktemp("target") / name)
    elif kind == "folder":
        path.unlink()
        path.mkdir()
    elif hasattr(os, "mkfifo"):
        path.unlink()
        os.mkfifo(path)
    else:
        pytest.skip("no FIFO on this platform")
    seen = touched(monkeypatch)
    bad, good = review.intake(archive.path)["cells"]
    assert ("open", os.path.normcase(path)) not in seen
    assert (bad["disposition"], bad["reason"]) == ("REFUSED", "RAW_SOURCE_BOUND" if "raw" in name else "FILE_BOUND")
    assert good["disposition"] == "VERIFIED_REVIEW_QUEUE_ONLY"


def test_file_in_place_of_a_cell_folder_is_one_refused_row(archive):
    folder = archive.root / archive.manifest["cells"][0]["packet_dir"]
    shutil.rmtree(folder)
    folder.write_text("x")
    bad, good = archive.run()["cells"]
    assert (bad["disposition"], bad["reason"]) == ("REFUSED", "NOT_A_FOLDER")
    assert good["disposition"] == "VERIFIED_REVIEW_QUEUE_ONLY"


def test_size_bound_refuses_before_any_cell_is_opened(archive, monkeypatch):
    monkeypatch.setattr(review, "MAX_INPUT_BYTES", 100)
    seen = touched(monkeypatch)
    with pytest.raises(Rejected, match="BATCH_INPUT_BOUND"):
        review.intake(archive.path)
    assert {path for op, path in seen if op == "open"} == {os.path.normcase(archive.path)}


def test_dangling_link_output_is_refused(archive, tmp_path_factory, capsys):
    out, gone = tmp_path_factory.mktemp("out"), tmp_path_factory.mktemp("target") / "gone"
    gone.mkdir()
    link_folder(gone, out / "rows.json")
    gone.rmdir()
    assert review.main(["--manifest", str(archive.path), "--output", str(out / "rows.json")]) == 2
    assert "PATH_INDIRECTION" in capsys.readouterr().out and not gone.exists()


GUARD = """
import json, runpy, socket, sys
seen = []
def hook(event, args):
    if event.startswith(("socket.connect", "socket.getaddrinfo", "socket.gethostby", "socket.sendto", "urllib.")):
        seen.append(event)
        raise OSError("NETWORK_DENIED")
    if event in ("subprocess.Popen", "os.system", "os.startfile", "os.exec", "os.posix_spawn"):
        seen.append(["child", args[1] if event == "subprocess.Popen" else event])
sys.addaudithook(hook)
if sys.argv[1] == "CONTROL":
    try:
        socket.create_connection(("127.0.0.1", 9), 1)
    except OSError as exc:
        seen.append(str(exc))
else:
    sys.argv[0] = "a1_batch_review"
    try:
        runpy.run_module("tools.research_advisory.a1_batch_review", run_name="__main__")
    except SystemExit as exc:
        seen.append(exc.code)
print("AUDIT" + json.dumps(seen), file=sys.stderr)
"""


def guarded(*args):
    done = subprocess.run([sys.executable, "-B", "-c", GUARD, *map(str, args)], cwd=REPO, capture_output=True,
                          text=True, timeout=60, check=True)
    return json.loads(done.stderr.rsplit("AUDIT", 1)[1])


def test_whole_command_makes_no_network_call(archive, tmp_path_factory):
    out = tmp_path_factory.mktemp("out")
    assert "NETWORK_DENIED" in guarded("CONTROL")
    for extra in (["--output", out / "rows.json"], ["--verify", out / "rows.json", "--output", out / "receipt.json"]):
        child, code = guarded("--manifest", archive.path, *extra)
        assert code == 0 and child[0] == "child" and "rev-parse" in str(child[1])
    assert guarded("--manifest", "../m.json", "--output", out / "none.json") == [2]


# F05: command round trip, replay and tampering

def command(batch, output, *extra):
    return subprocess.run([sys.executable, "-B", "-m", "tools.research_advisory.a1_batch_review", "--manifest",
                           str(batch.path), "--output", str(output), *extra], cwd=REPO, capture_output=True,
                          text=True, timeout=60, check=False)


@pytest.mark.parametrize("archived", [False, True])
def test_command_round_trip(tmp_path, tmp_path_factory, archived):
    batch, out = Batch(tmp_path, PAIR, archived), tmp_path_factory.mktemp("out")
    first = command(batch, out / "one.json")
    second = command(batch, out / "two.json")
    assert (first.returncode, second.returncode) == (0, 0), first.stdout + first.stderr
    assert (out / "one.json").read_bytes() == (out / "two.json").read_bytes()
    checked = command(batch, out / "receipt.json", "--verify", str(out / "one.json"))
    receipt = json.loads((out / "receipt.json").read_bytes())
    rows = json.loads((out / "one.json").read_bytes())
    assert checked.returncode == 0 and receipt["reproduced"] is True and receipt["not_authority"] is True
    assert receipt["observations_sha256"] == rows["content_sha256"] and receipt["counts"] == rows["counts"]
    again = command(batch, out / "one.json")
    assert again.returncode == 2 and "OUTPUT_EXISTS" in again.stdout


def test_command_exit_code_shows_refusals(archive, tmp_path_factory, capsys):
    out = tmp_path_factory.mktemp("out")
    archive.file(1, "advisory.json").unlink()
    assert review.main(["--manifest", str(archive.path), "--output", str(out / "rows.json")]) == 3
    assert "WRITTEN_WITH_REFUSALS" in capsys.readouterr().out
    assert review.main(["--manifest", str(archive.path), "--verify", str(out / "rows.json"),
                        "--output", str(out / "receipt.json")]) == 3


def reseal_rows(change):
    def apply(value):
        change(value)
        value["content_sha256"] = digest({k: v for k, v in value.items() if k != "content_sha256"})
    return apply


TAMPER = {
    "decision": lambda v: v["cells"][0]["observation"].update(decision="REVIEW_QUEUE_ONLY"),
    "counter": lambda v: v["counts"].update(expected=1),
    "order": lambda v: v["cells"].reverse(),
    "removed_row": lambda v: v["cells"].pop(),
    "extra_row": lambda v: v["cells"].append(v["cells"][0]),
    "class": lambda v: v.update(evidence_class="ARCHIVED_NONCURRENT"),
    "manifest_hash": lambda v: v.update(manifest_sha256="0" * 64),
    "clock": lambda v: v["cells"][0].update(evaluation_utc=DAY2),
    "source_hash": lambda v: v["cells"][0]["observation"]["raw_sha256"].update(klines="0" * 64),
    "extra_field": lambda v: v.update(dispatch=True),
    "validator": lambda v: v["validator"].update(repo_sha="0" * 40),
}


@pytest.mark.parametrize("case", TAMPER)
def test_resealed_tampering_is_refused(tmp_path, tmp_path_factory, case, capsys):
    batch = Batch(tmp_path, PAIR, archived=True, actions={0: ("RESEARCH", "HOLD", "RESEARCH")})
    out = tmp_path_factory.mktemp("out")
    rows = batch.run()
    put(out / "rows.json", rows)
    assert review.load_verified(batch.path, out / "rows.json") == rows
    reseal_rows(TAMPER[case])(rows)
    put(out / "rows.json", rows)
    assert review.main(["--manifest", str(batch.path), "--verify", str(out / "rows.json"),
                        "--output", str(out / "receipt.json")]) == 2
    assert ("VALIDATOR_CHANGED" if case == "validator" else "OBSERVATIONS_MISMATCH") in capsys.readouterr().out
    assert not (out / "receipt.json").exists()


def test_changed_inputs_or_format_fail_verification(archive, tmp_path_factory):
    rows = tmp_path_factory.mktemp("out") / "rows.json"
    put(rows, archive.run())
    rows.write_text(json.dumps(json.loads(rows.read_bytes()), indent=1))
    with pytest.raises(Rejected, match="OBSERVATIONS_MISMATCH"):
        review.load_verified(archive.path, rows)
    rows.write_bytes(encoded(review.intake(archive.path)))
    archive.file(0, "klines.raw.json").unlink()
    with pytest.raises(Rejected, match="OBSERVATIONS_MISMATCH"):
        review.load_verified(archive.path, rows)


def test_extra_cell_or_changed_manifest_fails_verification(archive, tmp_path_factory):
    rows = tmp_path_factory.mktemp("out") / "rows.json"
    put(rows, archive.run())
    extra = archive.root / "run" / "ADAUSDT-0"
    shutil.copytree(archive.root / "run" / "BTCUSDT-0", extra)
    with pytest.raises(Rejected, match="UNEXPECTED_CELL"):
        review.load_verified(archive.path, rows)
    shutil.rmtree(extra)
    archive.manifest["batch_id"] = "renamed"
    archive.save()
    with pytest.raises(Rejected, match="OBSERVATIONS_MISMATCH"):
        review.load_verified(archive.path, rows)


# F06 / F08: no dispatch path, no fetch

def test_import_loads_no_runtime_or_dispatch_module():
    code = ("import sys, tools.research_advisory.a1_batch_review as m\n"
            "print([n for n in sys.modules if n.split('.')[0] in ('src', 'lib', 'scripts', 'research')])")
    done = subprocess.run([sys.executable, "-B", "-c", code], cwd=REPO, capture_output=True, text=True, timeout=60, check=True)
    assert done.stdout.strip() == "[]"


def test_network_guard_observes_an_attempt(no_network):
    with pytest.raises(OSError, match="NETWORK_DENIED|urlopen"):
        snapshots.public_get("/fapi/v1/klines", {})
    assert no_network
    no_network.clear()
