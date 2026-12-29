"""Only verified U03 fixture results may select a native TEST_ONLY subdomain."""
from hashlib import sha256
from collections import Counter
import json

from tools.hermes.a1_shadow.contracts import require, digest, encoded
from tools.research_autonomy import historical_source_gate as gate
from tools.research_autonomy.contract_builder import contract_from_payload
from tools.research_autonomy.handoff import validate_handoff, replay_handoff
from tools.research_autonomy.m1_source import M1_VERSION, M1_ROOT, M1Source
from tools.research_factory.evidence import verify_m1_fixture_population
from tools.research_factory.manual_loop import manual_research_loop
from .edgepath_quantitative_review import load_verified


def choice(verified, symbol, clock):
    matches = [t for t in verified.report["trials"] if t["state"] == "SELECTED"
               and t["candidate"]["key"][0::2] == [symbol, clock]]
    require(len(matches) == 1, "NO_COMPATIBLE_CANDIDATE")
    trial = matches[0]
    graph = trial["candidate"]["graph"]
    require(graph in (["bar_return"], ["bar_return", "funding_realized_rate"]), "UNSUPPORTED_NATIVE_STRUCTURE")
    center = 50 if len(graph) == 1 else 100
    require(trial.get("center", center) == center, "DOMAIN")
    return trial["id"], center


def fixture_search_id(verified, candidate):
    """Bind the exact selection in the native contract before custody is issued."""
    return "TEST-ONLY-U03-" + digest([verified.report["content_sha256"], candidate])


def source_hashes(verified, symbol, clock):
    bars, events = verified.sources[symbol, clock]
    common = dict(classification="TEST_ONLY", instrument=symbol, epoch_id=f"TEST-EPOCH-{symbol}")
    def identity(data):
        return "sha256:" + sha256(json.dumps(data).encode()).hexdigest()
    return identity(dict(common, timeframe=clock, rows=bars)), identity(dict(common, rows=events))


def check(verified, request, handoff, custody, repo):
    handoff = validate_handoff(handoff)
    require(type(custody) is gate.HistoricalLease and type(custody.request) is gate.M1Request
            and custody._root == repo.resolve(strict=True) and custody.receipt is None
            and custody.study is None and custody._leases, "FIXTURE_LEASE")
    contract, candidate = binding(verified, request, handoff, custody.request)
    custody.verify_unchanged()
    replay_handoff(handoff, store=custody._gate.store, repo_root=repo)
    return contract, candidate


def binding(verified, request, handoff, native):
    require(type(native) is gate.M1Request, "FIXTURE_MODE")
    source = native.source
    contract = contract_from_payload(handoff.frozen_contract.model_dump(mode="json"))
    require(type(source) is M1Source and contract.data_version == M1_VERSION
            and contract.contract_hash == handoff.contract_hash == native.contract_hash
            and contract.data_identity == native.data_identity
            and contract.repo_sha == native.repo_sha and contract.strategy_spec_id == "STRAT-SPEC-0003"
            and handoff.resulting_denominator == handoff.requested_wave_count == 2, "CONTRACT")
    candidate, center = choice(verified, source.instrument, source.timeframe)
    require((source.instrument,source.timeframe) == (native.instrument,native.timeframe), "CELL")
    require(len(verified.sources[source.instrument, source.timeframe][0]) >= 120, "WARMUP")
    require(source.epoch_id == f"TEST-EPOCH-{source.instrument}" and source.epoch_window == source.effective_window,
            "EPOCH")
    require((source.ohlcv_sha256, source.funding_sha256) ==
            source_hashes(verified, source.instrument, source.timeframe), "SOURCE_BYTES")
    require((source.effective_window.start_ms, source.effective_window.end_ms) ==
            (request["start_ms"], request["end_ms"]), "SOURCE_WINDOW")
    require(source.costs.model_dump() == dict(qualification="TEST_ONLY", fee_bps_taker=5,
            fee_bps_maker=2, slippage_bps=3, funding_notional="entry_price"), "COSTS")
    require(source.identity == native.data_identity, "SOURCE_IDENTITY")
    domains = {p.name: (p.low, p.high, p.step) for p in handoff.frozen_contract.parameter_space}
    require(domains == {"center_lookback_bars": (center,center,50), "vol_lookback_bars": (30,50,20),
                       "trend_lookback_bars": (100,100,100)}, "DOMAIN")
    require(contract.seed == 17 and contract.max_proposals == contract.max_scientific_trials == 2 and
            len(handoff.proposal_records) == 2 and all(
            p.status == "ACCEPTED_FOR_SCIENTIFIC_EXECUTION" and p.params.get("center_lookback_bars") == center
            and p.params.get("trend_lookback_bars") == 100 for p in handoff.proposal_records), "PROPOSAL")
    require({p.params.get("vol_lookback_bars") for p in handoff.proposal_records} == {30, 50}, "VARIANTS")
    require(contract.search_id == fixture_search_id(verified, candidate), "SELECTION_BINDING")
    require(native.search_id == contract.search_id and native.campaign_id == contract.campaign_id
            and native.strategy_spec_hash == contract.strategy_spec_hash
            and native.envelope_sha256 == contract.envelope_content_sha256, "CUSTODY_BINDING")
    return contract, candidate


def consume(*, request, inputs, runtime, output, handoff, custody, repo, created_at_utc,
            human_invocation=False):
    require(human_invocation is True, "DEFAULT_OFF")
    require(type(custody) is gate.HistoricalLease and type(custody.request) is gate.M1Request
            and custody.receipt is None and custody._leases, "FIXTURE_LEASE")
    verified = load_verified(request, inputs, runtime, output)
    contract, candidate = check(verified, request, handoff, custody, repo)
    result = manual_research_loop(store=custody._gate.store, handoff=handoff, repo_root=repo,
                                  preparation_root=repo / M1_ROOT / "prepared",
                                  output_root=repo / M1_ROOT / "outputs", created_at_utc=created_at_utc,
                                  human_invocation=True, custody=custody)
    return feedback_for(verified, candidate, contract, handoff, custody._gate, result), result


def feedback_for(verified, candidate, contract, handoff, reader, result):
    require(result["schema_version"] == "research_factory_report_v1" and result["noncanonical"] is True
            and all(result[k] is False for k in ("factory_enabled", "candidate_authority", "runtime_authority",
                                                 "capital_authority", "canonical_authority")), "AUTHORITY")
    feedback = dict(schema="cpw_u03_native_feedback_v1", candidate=candidate,
                    review=verified.report["content_sha256"], contract=contract.contract_hash,
                    handoff=handoff.content_sha256, disposition=result["disposition"],
                    runner_calls=result["runner_calls"], real_scientific_trials=0, qualification="UNKNOWN")
    if result["runner_calls"] == 0:
        require(result["disposition"] == "research_blocked", "DISPOSITION")
        feedback["reasons"] = result["withholding_reasons"]
    else:
        require(result["runner_calls"] == 1 and result["real_scientific_trials"] == 0
                and result["disposition"] == ("research_failed" if result["fixture_observation"]["aborted"]
                                              else "research_insufficient_evidence"), "DISPOSITION")
        observation = result["fixture_observation"]
        count = verify_m1_fixture_population(reader, contract, result["prepared"], observation)
        require(count == 2 and observation["real_scientific_trials"] == 0, "DENOMINATOR")
        feedback.update(source=observation["execution"]["source"],
                        request=digest(reader.verify_commit(observation["custody_receipt"]).model_dump(mode="json")),
                        envelope=contract.envelope_content_sha256, repo_sha=contract.repo_sha,
                        proposals=[dict(id=p.proposal_id, status=p.status, params=p.params,
                                        fingerprint=p.params_fingerprint) for p in handoff.proposal_records],
                        mapping=observation["execution"]["mapping_sha256"],
                        population=observation["population_sha256"],
                        custody=digest(observation["custody_receipt"]), count=count,
                        variants=[dict(id=r["variant_id"], status=r["outcome_category"], metrics=r["metrics"],
                                       assignment=r["assignment_hash"], coverage=r["data_coverage"])
                                  for r in observation["population"]["variant_result_rows"]])
    feedback["content_sha256"] = digest(feedback)
    return feedback


def aggregate(*, request, inputs, runtime, output, proofs, expected=None):
    """Rebuild from sealed inputs and native custody. A feedback digest alone is insufficient."""
    verified = load_verified(request, inputs, runtime, output)
    feedback = [_verify_feedback(verified, request, **proof) for proof in proofs]
    selected = {t["id"] for t in verified.report["trials"] if t["state"] == "SELECTED"}
    by_id = {}
    for item in feedback:
        identity = item["candidate"]
        require(identity in selected and identity not in by_id and
                item["review"] == verified.report["content_sha256"] and
                item["content_sha256"] == digest({k: v for k, v in item.items() if k != "content_sha256"})
                and item["real_scientific_trials"] == 0, "FEEDBACK_SET")
        by_id[identity] = item
    variants = [v for item in feedback for v in item.get("variants", [])]
    outcomes = Counter(v["status"] for v in variants)
    counts = dict(requested=len(verified.report["rows"]), candidates=len(verified.report["trials"]),
                  accepted=sum(x["runner_calls"] == 1 for x in feedback),
                  blocked=len(selected) - sum(x["runner_calls"] == 1 for x in feedback),
                  completed=sum(x["disposition"] == "research_insufficient_evidence" and
                                all(v["status"] == "successful" for v in x["variants"]) for x in feedback),
                  invalid=outcomes["invalid"],
                  failed=sum(outcomes[k] for k in ("failed", "errored", "aborted")),
                  skipped=len(selected - by_id.keys()), variants=len(variants))
    result = dict(schema="cpw_u03_native_batch_v1", review=verified.report["content_sha256"],
                  counts=counts, missing=sorted(selected - by_id.keys()), results=[by_id[k] for k in sorted(by_id)],
                  outcomes=dict(outcomes), qualification="UNKNOWN", real_scientific_trials=0)
    result["content_sha256"] = digest(result)
    if expected is not None:
        require(encoded(result) == encoded(expected), "BATCH_MISMATCH")
    return result


def verify_feedback(*, request, inputs, runtime, output, handoff, reader, result, expected):
    """Read-only replay against durable native custody, without a new lease or dispatch."""
    verified = load_verified(request, inputs, runtime, output)
    return _verify_feedback(verified, request, handoff=handoff, reader=reader, result=result, expected=expected)


def _verify_feedback(verified, request, *, handoff, reader, result, expected):
    require(type(reader) is gate.HistoricalSourceGate, "FIXTURE_READER")
    handoff = validate_handoff(handoff)
    require(result["runner_calls"] == 1, "NO_NATIVE_POPULATION")
    native = reader.verify_commit(result["fixture_observation"]["custody_receipt"])
    contract, candidate = binding(verified, request, handoff, native)
    # Consumption advances the lineage. The durable observation binds execution,
    # which binds the prepared mapping and its original pre-dispatch handoff.
    require(result["prepared"]["handoff_sha256"] == handoff.content_sha256 and
            reader.store.load_contract(handoff.search_id).contract_hash == contract.contract_hash,
            "CONSUMED_HANDOFF")
    actual = feedback_for(verified, candidate, contract, handoff, reader, result)
    require(encoded(actual) == encoded(expected), "FEEDBACK_MISMATCH")
    return actual
