"""A2 native TEST_ONLY custody, Gate C, Governor and runner integration."""

import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from test_m1_gate_c import m1_gate_fixture
from test_m1_native_fixture import _open_cell, authority_db, CREATED, START, END
from tools.canon_intake import spec_writer
from tools.data_ingestion.ccxt_public_funding_adapter import normalize_raw_row
from tools.research_autonomy import historical_source_gate as gate
from tools.research_autonomy import m1_study_authorization as authz
from tools.research_autonomy.envelope import content_hash
from tools.research_autonomy.m1_source import M1StudyQualification
from tools.research_autonomy.nonholdout_qualification import Custodian, Revocation
from tools.research_autonomy.store import AuthorityConflict
from tools.research_factory import mapper
from tools.research_factory.evidence import EvidenceBlocked
from tools.research_factory.manual_loop import manual_research_loop, reconcile_m1_historical_run


def _sha(raw):
    return "sha256:" + hashlib.sha256(raw).hexdigest()


@pytest.fixture
def a2_study(authority_db, tmp_path, monkeypatch, request):
    symbol, clock = getattr(request, "param", ("ETHUSDT", "15m"))
    parent = tmp_path / "native-parent"
    proposed, gate_path, _ = m1_gate_fixture(parent, symbol, clock)
    spec_writer.write_approved_strategy_spec(repo_root=parent, proposed_content_path=proposed, gate_c_path=gate_path)
    documents = {}

    def transform(repo, fields, objects):
        streams = {}
        for obj in objects:
            path = repo / obj["repo_path"]
            rows = json.loads(path.read_text())["rows"]
            test_path = path.parent.parent / "TEST_ONLY" / path.name
            test_path.parent.mkdir(exist_ok=True)
            path.rename(test_path)
            path = test_path
            obj["repo_path"] = path.relative_to(repo).as_posix()
            name = clock
            if obj["role"] == "funding_input":
                name = "funding"
                rows = [normalize_raw_row(row | {"markPrice": "110.0"}, page_index=0, row_index=i,
                                          expected_symbol=symbol) for i, row in enumerate(rows)]
            raw = json.dumps(rows).encode()
            path.write_bytes(raw)
            info = path.stat()
            obj.update(sha256=_sha(raw), byte_length=len(raw), device=info.st_dev, inode=info.st_ino)
            fields["ohlcv_sha256" if name == clock else "funding_sha256"] = obj["sha256"]
            streams[name] = {"sha256": obj["sha256"].split(":")[1], "bytes": len(raw), "rows": len(rows)}
        documents.update({
            "provenance": json.dumps({"classification": "PUBLIC_CANDIDATE_ONLY", "start_ms": START,
                                       "end_ms_exclusive": END, "symbols": {symbol: {"streams": streams}}}),
            "terms": "TEST_ONLY source rights evidence",
            "epoch": json.dumps({"instrument": symbol, "epoch_id": fields["epoch_id"],
                                 "epoch_window": fields["epoch_window"], "basis": "historical_exchange_evidence",
                                 "evidence_refs": ["TEST_ONLY"]}),
            "fees": json.dumps({"instrument": symbol, "fee_epoch": fields["costs"]["fee_epoch"],
                                "fee_bps_taker": 5., "fee_bps_maker": 2., "tier": "TEST_ONLY",
                                "evidence_refs": ["TEST_ONLY"]}),
            "slippage": json.dumps({"method": "fixed_bps", "bps": 3., "evidence_refs": ["TEST_ONLY"]}),
            "funding": json.dumps({"funding_notional": "exchange_settlement_mark",
                                   "event_timestamp": "actual_exchange_funding_time", "signal_use": "cost_only"}),
        })
        fields.update(provenance_sha256=_sha(documents["provenance"].encode()),
                      epoch_evidence_sha256=_sha(documents["epoch"].encode()),
                      terms_evidence_sha256=_sha(documents["terms"].encode()),
                      gate_c_approval_sha256=mapper.file_hash(repo / "scratch/gate_c.json"))
        fields["costs"].update(funding_notional="exchange_settlement_mark",
                                fee_schedule_sha256=_sha(documents["fees"].encode()),
                                slippage_model_sha256=_sha(documents["slippage"].encode()),
                                funding_notional_approval_sha256=_sha(documents["funding"].encode()))

    repo, store, reader, contract, handoff, old, envelope, controller, _ = _open_cell(
        authority_db, tmp_path, monkeypatch, symbol, clock, historical=True,
        native_parent=parent, source_transform=transform,
    )
    monkeypatch.setattr(authz, "_code_sha", lambda: contract.repo_sha)
    output_root = "scratch/m1/historical/TEST_ONLY/OBSERVATION"
    prepared = mapper.prepare_wave(store=store, handoff=handoff, contract=contract, repo_root=repo,
                                    output_root=repo / "scratch/m1/historical/prepared",
                                    created_at_utc=CREATED, m1_source=old.source)
    raw = old.model_dump(mode="json") | {"schema_version": gate.M1_EXECUTION_SCHEMA,
                                         "study_authorization_id": "TEST-ONLY-A2-AUTH"}
    request = gate.M1ExecutionRequest.model_validate_json(json.dumps(raw))
    raw["owner_execution_marker_sha256"] = content_hash(authz.execution_marker(request, prepared, output_root))
    request = gate.M1ExecutionRequest.model_validate_json(json.dumps(raw))
    qualification = M1StudyQualification(schema_version="cpw_m1_source_qualification_v2", mode="TEST_ONLY",
        source_identity=request.source.identity, provider="BINANCE_PUBLIC_REST", analysis_use="noncommercial_research",
        commercial_license_sha256=None, as_of_ms=END, documents=documents)
    now = int(time.time() * 1000)
    owner_key, custodian_key = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    key = authz.M1TrustedOwnerKey(schema_version="cpw_m1_study_owner_key_v1", key_id="TEST-ONLY-A2-OWNER",
        mode="TEST_ONLY", public_key_hex=owner_key.public_key().public_bytes_raw().hex(),
        valid_from_ms=now-60000, valid_until_ms=now+600000)
    original = {"gate_c_approval": "scratch/gate_c.json"}
    authorization = authz.M1StudyExecution(
        schema_version="cpw_m1_study_execute_v2", purpose="one_historical_scientific_wave", mode="TEST_ONLY",
        authorization_id=request.study_authorization_id, key_id=key.key_id, repository=request.repository,
        repo_sha=contract.repo_sha, campaign_id=contract.campaign_id, search_id=contract.search_id,
        contract_sha256=contract.contract_hash, custody_request_sha256=content_hash(request.model_dump(mode="json")),
        handoff_sha256=handoff.content_sha256, prepared_mapping_sha256=content_hash(prepared),
        trial_count=len(prepared["mapping"]), valid_from_ms=now-60000, valid_until_ms=now+600000,
        signature_hex="0"*128, designation_id="TEST-ONLY-A2-DESIGNATION",
        qualification_sha256=content_hash(qualification.model_dump(mode="json")),
        original_evidence_sha256=content_hash(original), expected_output_root=output_root,
    )
    authorization = authorization.model_copy(update={"signature_hex": owner_key.sign(authz.signing_bytes(authorization)).hex()})
    custodian = Custodian(record_id="TEST-ONLY-A2-CUSTODIAN", approved_by="Karl", approval_reference="TEST-ONLY",
        public_key_hex=custodian_key.public_key().public_bytes_raw().hex(), valid_from_ms=now-60000,
        valid_until_ms=now+600000)
    controller.control("custodian", custodian)
    designation = authz.M1OwnerDesignation(schema_version="cpw_m1_owner_study_custody_v2",
        record_id=authorization.designation_id, approved_by="Karl", approval_reference="TEST-ONLY",
        custodian_id=custodian.record_id, valid_from_ms=now-60000, valid_until_ms=now+600000, request=request,
        owner_key=key, authorization=authorization, protected_mapping_complete=True,
        protected_intervals=(gate.Interval(start_ms=END+86400000,end_ms=END+2*86400000),))
    gate.HistoricalSourceGate(controller.store, repo).designate(designation)
    attestation = gate.HistoricalAttestation(attestation_id="TEST-ONLY-A2-ATTESTATION", custodian_id=custodian.record_id,
        designation_id=designation.record_id, designation_sha256=content_hash(designation.model_dump(mode="json")),
        request_sha256=content_hash(request.model_dump(mode="json")), valid_from_ms=now-60000,
        valid_until_ms=now+600000, signature_hex="0"*128)
    attestation = attestation.model_copy(update={"signature_hex": custodian_key.sign(
        gate.signing_bytes(attestation,m1_execution=True)).hex()})
    study = {"authorization":authorization.model_dump(mode="json"), "handoff":handoff.model_dump(mode="json"),
             "prepared":prepared,"qualification":qualification.model_dump(mode="json"),
             "original_evidence":original,"output_root":output_root}
    args = dict(attestation=attestation,request=request,envelope=envelope,contract=contract,
                repo_sha=contract.repo_sha,study=study)
    return reader,args,store,repo,handoff,controller


@pytest.mark.parametrize("a2_study", [
    ("ETHUSDT", "15m"), ("ETHUSDT", "1h"), ("BTCUSDT", "15m"), ("BTCUSDT", "1h"),
    ("SOLUSDT", "15m"),
], indirect=True)
def test_eth_first_native_signed_fixture_runs_real_wire_format(a2_study):
    reader,args,store,repo,handoff,_=a2_study
    with reader.authorize(**args) as lease:
        result = manual_research_loop(
            store=store, repo_root=repo, handoff=handoff, preparation_root=repo / "scratch/m1/historical/prepared",
            output_root=repo / args["study"]["output_root"], created_at_utc=CREATED,
            human_invocation=True, custody=lease,
        )
    path = repo / result["historical_observation_binding"]["path"]
    report = json.loads(path.read_bytes())
    prepared = result["prepared"]
    assert report["mode"]=="TEST_ONLY" and report["real_scientific_trials"]==0
    assert result["terminal_commitments"] == []
    with pytest.raises(EvidenceBlocked, match="owner-controlled"):
        reconcile_m1_historical_run(store=store, repo_root=repo, observation_path=path)
    assert path.is_file() and not report["aborted"]
    for role,pop in report["populations"].items():
        assert len(pop["variant_result_rows"])==prepared["scientific_denominator"]==2
        assert all(row["outcome_category"]=="successful" for row in pop["variant_result_rows"])
        assert all(row["data_coverage"]["timeframe"]==args["request"].timeframe for row in pop["variant_result_rows"])
        assert pop["backtest_assumption_summary"]["funding_notional"]=="exchange_settlement_mark"
    assert report["populations"]["in_sample"]["result_population_id"] != report["populations"]["out_of_sample"]["result_population_id"]
    with pytest.raises(AuthorityConflict):
        reader.authorize(**args)


@pytest.mark.parametrize("field", ["prepared", "qualification", "output_root", "authorization"])
def test_signed_scope_mutation_fails_before_read(a2_study,monkeypatch,field):
    reader,args,*_=a2_study
    changed=json.loads(json.dumps(args["study"]))
    if field=="prepared": changed[field]["scientific_denominator"]=1
    elif field=="qualification": changed[field]["as_of_ms"]+=1
    elif field=="output_root": changed[field]+="_CHANGED"
    else: changed[field]["signature_hex"]="0"*128
    def forbidden(*a,**k): pytest.fail("invalid scope reached historical leases")
    monkeypatch.setattr(gate,"_lease",forbidden)
    with pytest.raises(ValueError): reader.authorize(**(args|{"study":changed}))


def test_authorization_consumed_atomically_after_crash(a2_study,monkeypatch):
    reader,args,*_=a2_study
    def fail(*a,**k): raise gate.Refused("TEST_ONLY lease failure")
    monkeypatch.setattr(gate,"_lease",fail)
    with pytest.raises(gate.Refused): reader.authorize(**args)
    with pytest.raises(gate.Refused,match="ALREADY_USED"): reader.authorize(**args)


def test_concurrent_replay_has_one_native_lease(a2_study):
    reader,args,*_=a2_study
    barrier=Barrier(2)
    def attempt():
        barrier.wait(timeout=20)
        try:
            with reader.authorize(**args): return True
        except AuthorityConflict: return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _:attempt(),range(2)))==[False,True]


def test_revocation_after_leasing_denies_use(a2_study):
    reader,args,_,_,_,controller=a2_study
    with reader.authorize(**args) as lease:
        controller.control("revocation",Revocation(record_id="TEST-ONLY-REVOKE-OWNER", approved_by="Karl",
            approval_reference="TEST-ONLY",target_id=args["study"]["authorization"]["key_id"],action="revoke",successor_id=None))
        with pytest.raises(AuthorityConflict,match="REVOKED"):
            lease.require_preread([obj.repo_path for obj in lease.request.objects])
