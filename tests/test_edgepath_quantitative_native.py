"""Only the existing disposable test profile may supply the two custody databases."""
import os
from pathlib import Path
import pytest

from tests.test_edgepath_quantitative_contract import generated, START, END, SYMBOLS
from tools.hermes.a1_shadow.contracts import Rejected, encoded
from tools.research_advisory import edgepath_quantitative_native as native
from tools.research_advisory import edgepath_quantitative_review as review
from tools.research_advisory import edgepath_quantitative_contract as c
from tools.research_factory.evidence import verify_m1_fixture_population
import test_m1_native_fixture as fixture

@pytest.fixture(scope="module")
def authority_db(tmp_path_factory):
    # Keep all four audit records available to the final read-only batch replay.
    with pytest.MonkeyPatch.context() as patch:
        yield from fixture.authority_db.__wrapped__(tmp_path_factory.mktemp("u03-db"), patch)


@pytest.fixture(scope="module")
def panel(tmp_path_factory):
    root = tmp_path_factory.mktemp("u03-panel")
    runtime = Path(os.environ["CPW_U03_RUNTIME"])
    request, inputs = generated(root)
    verified = review.review(request, inputs, runtime)
    output = root / "review.json"
    output.write_bytes(encoded(verified.report))
    (root / "u03-request.json").write_bytes(encoded(request))
    return request, inputs, runtime, verified, output, []


def test_off(monkeypatch):
    def stop(*args, **kw):
        pytest.fail("unexpected dispatch")
    monkeypatch.setattr(native, "load_verified", stop)
    with pytest.raises(Rejected, match="DEFAULT_OFF"):
        native.consume(request=None, inputs=None, runtime=None, output=None,
                       handoff=None, custody=None, repo=None, created_at_utc=None)
    with pytest.raises(Rejected, match="FIXTURE_LEASE"):
        native.consume(request=None, inputs=None, runtime=None, output=None, human_invocation=True,
                       handoff=None, custody=None, repo=None, created_at_utc=None)


@pytest.mark.parametrize("clock", c.CLOCKS)
@pytest.mark.parametrize("symbol", SYMBOLS)
def test_native(authority_db, tmp_path, monkeypatch, symbol, clock, panel):
    from tools.prefect_integration.edgepath_quantitative_consumer import run_fixture
    request, inputs, runtime, verified, output, results = panel
    candidate, center = native.choice(verified, symbol, clock)
    repo, store, reader, contract, handoff, grant, envelope, _, attestation = fixture._open_cell(
        authority_db, tmp_path, monkeypatch, symbol, clock, fixture_rows=verified.sources[symbol,clock],
        fixture_window=dict(start_ms=START,end_ms=END), fixture_center=center,
        fixture_search_id=native.fixture_search_id(verified, candidate),
        protected_start=END + 10*86_400_000)
    with reader.authorize(attestation=attestation, request=grant, envelope=envelope,
                          contract=contract, repo_sha=contract.repo_sha) as custody:
        args = dict(request=request, inputs=inputs, runtime=runtime, output=output,
                    handoff=handoff, custody=custody, repo=repo, created_at_utc=fixture.CREATED)
        with pytest.raises(Rejected, match="DEFAULT_OFF"):
            run_fixture(**args)
        from copy import deepcopy
        from tools.research_autonomy.historical_source_gate import Refused
        from tools.research_factory.evidence import EvidenceBlocked
        if (symbol, clock) == ("BTCUSDT", "15m"):
            bad = deepcopy(verified.report)
            bad["outcomes"][clock]["result"]["ic"] = 0
            forged = tmp_path / "forged.json"
            forged.write_bytes(encoded(bad))
            with pytest.raises(Rejected, match="REVIEW_MISMATCH"):
                native.consume(**dict(args, output=forged), human_invocation=True)
            with pytest.raises(Rejected, match="FIXTURE_MODE"):
                native.binding(verified, request, handoff, None)
            with pytest.raises(Rejected, match="SOURCE_WINDOW"):
                native.binding(verified, dict(request, end_ms=END-c.H8), handoff, grant)
            for field, value, reason in (
                    ("epoch_id", "TEST-OTHER", "EPOCH"),
                    ("funding_sha256", "sha256:"+"0"*64, "SOURCE_BYTES"),
                    ("costs", grant.source.costs.model_copy(update={"fee_bps_taker": 7}), "COSTS")):
                source = grant.source.model_copy(update={field: value})
                other = grant.model_copy(update={"source": source})
                with pytest.raises(Rejected, match=reason):
                    native.binding(verified, request, handoff, other)
            with pytest.raises(ValueError, match="handoff content hash mismatch"):
                native.check(verified, request, handoff.model_copy(update={"search_id":"OTHER"}), custody, repo)
            alternate = deepcopy(verified)
            for trial in alternate.report["trials"]:
                if trial["candidate"]["key"][0::2] == [symbol, clock]:
                    trial["state"] = "SELECTED" if trial["center"] != center else "NOT_SELECTED"
            with pytest.raises(Rejected, match="DOMAIN"):
                native.binding(alternate, request, handoff, grant)
            for field in ("report", "candidate"):
                other = deepcopy(verified)
                if field == "report":
                    other.report["content_sha256"] = "0" * 64
                else:
                    selected = next(t for t in other.report["trials"] if t["id"] == candidate)
                    selected["id"] = "0" * 64
                with pytest.raises(Rejected, match="SELECTION_BINDING"):
                    native.binding(other, request, handoff, grant)
            with pytest.raises(Rejected, match="CELL"):
                native.binding(verified, request, handoff, grant.model_copy(update={"instrument":"ETHUSDT"}))
            with monkeypatch.context() as patch:
                patch.setattr(native, "manual_research_loop", None)
                with pytest.raises(TypeError):
                    native.consume(**args, human_invocation=True)
            assert custody.receipt is None
        assert custody.receipt is None
        feedback, result, flow_id = run_fixture(human_invocation=True, **args)
        assert all(result[k] is False for k in ("candidate_authority", "canonical_authority",
                                                 "runtime_authority", "capital_authority"))
        print("PREFECT_RUN", flow_id)
        assert feedback["candidate"] == candidate and feedback["runner_calls"] == 1
        assert feedback["real_scientific_trials"] == 0 and feedback["count"] == 2
        assert verify_m1_fixture_population(reader,contract,result["prepared"],result["fixture_observation"]) == 2
        assert native.verify_feedback(request=request, inputs=inputs, runtime=runtime, output=output,
                                      handoff=handoff, reader=reader, result=result, expected=feedback) == feedback
        print("U03", encoded(feedback).decode())
        proof = dict(handoff=handoff, reader=reader, result=result, expected=feedback)
        if (symbol, clock) == ("BTCUSDT", "15m"):
            replacement = deepcopy(verified)
            replacement.report["content_sha256"] = "1" * 64
            with pytest.raises(Rejected, match="SELECTION_BINDING"):
                native._verify_feedback(replacement, request, **proof)
            with pytest.raises(Rejected, match="AUTHORITY"):
                native._verify_feedback(verified, request, **dict(proof, result=dict(result, runtime_authority=True)))
        results.append(proof)
        from tools.hermes.a1_shadow.contracts import digest
        forged = deepcopy(feedback)
        forged["variants"][0]["metrics"]["fees"] = -1
        forged["content_sha256"] = digest({k:v for k,v in forged.items() if k != "content_sha256"})
        with pytest.raises(Rejected, match="FEEDBACK_MISMATCH"):
            native._verify_feedback(verified, request, **dict(proof, expected=forged))
        (output.parent / f"{symbol}-{clock}-handoff.json").write_bytes(encoded(handoff.model_dump(mode="json")))
        (output.parent / f"{symbol}-{clock}-population.json").write_bytes(
            encoded(result["fixture_observation"]["population"]))
        (output.parent / f"{symbol}-{clock}-mapping.json").write_bytes(encoded(result["prepared"]))
        if len(results) == 4:
            batch = native.aggregate(request=request, inputs=inputs, runtime=runtime, output=output, proofs=results)
            assert len({item["custody"] for item in batch["results"]}) == 4
            assert batch["counts"] == dict(requested=260, candidates=16, accepted=4, blocked=0,
                                           completed=4, invalid=0, failed=0, skipped=0, variants=8)
            (output.parent / "native-batch.json").write_bytes(encoded(batch))
            assert batch["outcomes"] == {"successful": 8}
            assert any(v["metrics"]["fees"] > 0 and v["metrics"]["slippage"] > 0
                       for item in batch["results"] for v in item["variants"])
        for field in ("population_sha256", "custody_receipt"):
            changed = deepcopy(result["fixture_observation"])
            changed[field] = "sha256:" + "0"*64 if field == "population_sha256" else {}
            with pytest.raises((EvidenceBlocked, Refused, KeyError)):
                verify_m1_fixture_population(reader, contract, result["prepared"], changed)
        assert all(v["status"] == "successful" for v in feedback["variants"])
        assert len({v["assignment"] for v in feedback["variants"]}) == 2
        assert {v["assignment"] for v in feedback["variants"]} == {p["fingerprint"] for p in feedback["proposals"]}
        with pytest.raises(Rejected, match="FIXTURE_LEASE"):
            native.consume(**args, human_invocation=True)
        with pytest.raises(Rejected, match="FIXTURE_LEASE"):
            native.check(verified,request,handoff,custody,repo)
