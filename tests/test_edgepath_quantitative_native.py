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
def test_native(authority_db, tmp_path, monkeypatch, symbol, clock):
    from tools.prefect_integration.edgepath_quantitative_consumer import run_fixture
    runtime = Path(os.environ["CPW_U03_RUNTIME"])
    request, inputs = generated(tmp_path)
    verified = review.review(request, inputs, runtime)
    output = tmp_path / "review.json"
    output.write_bytes(encoded(verified.report))
    candidate, trend = native.choice(verified, symbol, clock)
    repo, store, reader, contract, handoff, grant, envelope, _, attestation = fixture._open_cell(
        authority_db, tmp_path, monkeypatch, symbol, clock, fixture_rows=verified.sources[symbol,clock],
        fixture_window=dict(start_ms=START,end_ms=END), fixture_trend=trend,
        protected_start=END + 10*86_400_000)
    with reader.authorize(attestation=attestation, request=grant, envelope=envelope,
                          contract=contract, repo_sha=contract.repo_sha) as custody:
        args = dict(request=request, inputs=inputs, runtime=runtime, output=output,
                    handoff=handoff, custody=custody, repo=repo, created_at_utc=fixture.CREATED)
        with pytest.raises(Rejected, match="DEFAULT_OFF"):
            run_fixture(**args)
        feedback, result = run_fixture(human_invocation=True, **args)
        assert feedback["candidate"] == candidate and feedback["runner_calls"] == 1
        assert feedback["real_scientific_trials"] == 0 and feedback["count"] == 2
        assert verify_m1_fixture_population(reader,contract,result["prepared"],result["fixture_observation"]) == 2
        assert native.verify_feedback(request=request, inputs=inputs, runtime=runtime, output=output,
                                      handoff=handoff, reader=reader, result=result, expected=feedback) == feedback
        print("U03", encoded(feedback).decode())
        with pytest.raises(Rejected, match="FIXTURE_LEASE"):
            native.check(verified,request,handoff,custody,repo)
