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

authority_db = fixture.authority_db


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
            with monkeypatch.context() as patch:
                patch.setattr(native, "manual_research_loop", None)
                with pytest.raises(TypeError):
                    native.consume(**args, human_invocation=True)
            assert custody.receipt is None
        assert custody.receipt is None
        feedback, result, flow_id = run_fixture(human_invocation=True, **args)
        print("PREFECT_RUN", flow_id)
        assert feedback["candidate"] == candidate and feedback["runner_calls"] == 1
        assert feedback["real_scientific_trials"] == 0 and feedback["count"] == 2
        assert verify_m1_fixture_population(reader,contract,result["prepared"],result["fixture_observation"]) == 2
        assert native.verify_feedback(request=request, inputs=inputs, runtime=runtime, output=output,
                                      handoff=handoff, reader=reader, result=result, expected=feedback) == feedback
        print("U03", encoded(feedback).decode())
        results.append(feedback)
        if len(results) == 4:
            batch = native.aggregate(verified, results)
            assert batch["counts"] == dict(requested=260, candidates=16, accepted=4, blocked=0,
                                           completed=4, invalid=0, failed=0, skipped=0, variants=8)
            (output.parent / "native-batch.json").write_bytes(encoded(batch))
            with pytest.raises(Rejected, match="FEEDBACK_SET"):
                native.aggregate(verified, results + results[:1])
        for field in ("population_sha256", "custody_receipt"):
            changed = deepcopy(result["fixture_observation"])
            changed[field] = "sha256:" + "0"*64 if field == "population_sha256" else {}
            with pytest.raises((EvidenceBlocked, Refused, KeyError)):
                verify_m1_fixture_population(reader, contract, result["prepared"], changed)
        assert all(v["status"] == "successful" for v in feedback["variants"])
        assert any(v["metrics"]["fees"] > 0 and v["metrics"]["slippage"] > 0 for v in feedback["variants"])
        with pytest.raises(Rejected, match="FIXTURE_LEASE"):
            native.consume(**args, human_invocation=True)
        with pytest.raises(Rejected, match="FIXTURE_LEASE"):
            native.check(verified,request,handoff,custody,repo)
