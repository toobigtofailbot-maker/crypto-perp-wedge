"""M1 owner signature verification and single-use accounting, with no runner activation."""

import json
from pathlib import Path
from typing import Annotated, Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import Field

from .envelope import canonical_json, content_hash
from .handoff import replay_handoff, validate_handoff
from .historical_source_gate import HistoricalAttestation, HistoricalDesignation, M1ExecutionRequest, M1HistoricalRequest, Refused
from .m1_source import M1_REAL_MAPPING, M1_REAL_ROOT, M1_REAL_VERSION
from .models import Count, Identity, Positive, RepoSha, ScientificProtocol, Sha, StrictModel
from .nonholdout_qualification import HexKey, NonHoldoutQualification, _code_sha, _now, _parse, _valid
from .store import ResearchAuthorityStore

_DOMAIN = b"CPW-M1-HISTORICAL-STUDY-EXECUTE-V1\x00"


class M1TrustedOwnerKey(StrictModel):
    """Trust input for the verifier's host, never part of the signed request."""
    schema_version: Literal["cpw_m1_study_owner_key_v1"]
    key_id: Identity
    public_key_hex: HexKey
    mode: Literal["TEST_ONLY", "OWNER_CONTROLLED"]
    valid_from_ms: Count
    valid_until_ms: Positive


class M1StudyAuthorization(StrictModel):
    schema_version: Literal["cpw_m1_study_execute_v1"]
    purpose: Literal["one_historical_scientific_wave"]
    mode: Literal["TEST_ONLY", "OWNER_CONTROLLED"]
    authorization_id: Identity
    key_id: Identity
    repository: Literal["toobigtofailbot-maker/crypto-perp-wedge"]
    repo_sha: RepoSha
    campaign_id: Identity
    search_id: Identity
    contract_sha256: Sha
    custody_request_sha256: Sha
    handoff_sha256: Sha
    prepared_mapping_sha256: Sha
    trial_count: Positive
    valid_from_ms: Count
    valid_until_ms: Positive
    signature_hex: Annotated[str, Field(pattern=r"^[0-9a-f]{128}$")]


def signing_bytes(authorization: M1StudyAuthorization) -> bytes:
    domain = (_DOMAIN if type(authorization) is M1StudyAuthorization
              else b"CPW-M1-HISTORICAL-STUDY-EXECUTE-V2\x00")
    return domain + canonical_json(
        authorization.model_dump(mode="json", exclude={"signature_hex"})
    ).encode("ascii")


def _verify_signature(authorization, trusted_key, now):
    if (authorization.key_id, authorization.mode) != (trusted_key.key_id, trusted_key.mode):
        raise Refused("M1_OWNER_KEY_SCOPE")
    _valid(trusted_key, now)
    _valid(authorization, now)
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(trusted_key.public_key_hex)).verify(
            bytes.fromhex(authorization.signature_hex), signing_bytes(authorization)
        )
    except InvalidSignature:
        raise Refused("M1_OWNER_SIGNATURE_INVALID") from None


def _verify_binding(authorization, request, handoff, prepared, contract, protocol):
    source = request.source
    source.require_partition(contract.split_protocol)
    source.require_protocol(protocol)
    if ((authorization.repository, authorization.repo_sha, authorization.campaign_id,
         authorization.search_id, authorization.contract_sha256, authorization.custody_request_sha256,
         authorization.handoff_sha256, authorization.prepared_mapping_sha256)
            != (request.repository, contract.repo_sha, contract.campaign_id, contract.search_id,
                contract.contract_hash, content_hash(request.model_dump(mode="json")),
                handoff.content_sha256, content_hash(prepared))
            or (request.repo_sha, request.campaign_id, request.search_id, request.contract_hash,
                request.strategy_spec_hash, request.envelope_sha256, request.contamination_domain_id,
                request.holdout_id, request.data_identity, request.protocol_sha256)
            != (contract.repo_sha, contract.campaign_id, contract.search_id, contract.contract_hash,
                contract.strategy_spec_hash, contract.envelope_content_sha256, contract.contamination_domain_id,
                contract.split_protocol.final_holdout_ref, contract.data_identity,
                content_hash(protocol.model_dump(mode="json")))):
        raise Refused("M1_STUDY_SCOPE_MISMATCH")

    accepted = [p for p in handoff.proposal_records if p.status == "ACCEPTED_FOR_SCIENTIFIC_EXECUTION"]
    expected = [{
        "campaign_id": p.campaign_id,
        "search_id": p.search_id,
        "contract_hash": p.contract_hash,
        "proposal_id": p.proposal_id,
        "scientific_trial_id": p.scientific_trial_id,
        "params_fingerprint": p.params_fingerprint,
        "variant_id": f"VAR-{p.proposal_sequence + 1:06d}",
        "parameter_values": p.params,
    } for p in sorted(accepted, key=lambda item: item.proposal_sequence)]
    if (contract.data_version != M1_REAL_VERSION
            or prepared.get("schema_version") != M1_REAL_MAPPING
            or (prepared.get("repo_sha"), prepared.get("contract_hash"), prepared.get("handoff_sha256"),
                prepared.get("source_spec_sha256"), prepared.get("m1_source"))
            != (contract.repo_sha, contract.contract_hash, handoff.content_sha256,
                contract.strategy_spec_hash, source.model_dump(mode="json"))
            or prepared.get("scientific_denominator") != authorization.trial_count
            or not 1 <= len(accepted) == authorization.trial_count <= contract.wave_size
            or handoff.resulting_denominator > contract.max_scientific_trials
            or prepared.get("mapping") != expected
            or len({p.scientific_trial_id for p in accepted if p.scientific_trial_id}) != len(accepted)):
        raise Refused("M1_STUDY_WAVE_MISMATCH")


def verify_and_consume_m1_study(
    *, store: ResearchAuthorityStore, repo_root: Path, trusted_key, authorization, request, handoff, prepared,
) -> str:
    """Consume an exact signed scope under the native lock. Returns an audit ID, not a lease.

    This entrypoint accepts fixture trust only. Real trust registration, historical
    reading and scientific execution are separate owner-controlled gates.
    """
    if type(store) is not ResearchAuthorityStore:
        raise Refused("M1_NATIVE_STORE_REQUIRED")
    auth = _parse(M1StudyAuthorization, authorization)
    key = _parse(M1TrustedOwnerKey, trusted_key)
    request = _parse(M1HistoricalRequest, request)
    handoff = validate_handoff(handoff)
    # Snapshot mutable metadata before either hashing or validating its contents.
    prepared = json.loads(canonical_json(prepared))
    if auth.repo_sha != _code_sha() or auth.repo_sha != handoff.repo_sha:
        raise Refused("M1_STALE_CODE")
    if auth.mode != "TEST_ONLY" or key.mode != "TEST_ONLY":
        raise Refused("M1_OWNER_TRUST_NOT_PROVISIONED")
    if not all(item.startswith("TEST-ONLY-") for item in (auth.key_id, auth.authorization_id)):
        raise Refused("M1_OWNER_KEY_SCOPE")
    waves = {proposal.wave_id for proposal in handoff.proposal_records}
    if len(waves) != 1:
        raise Refused("M1_STUDY_WAVE_MISMATCH")
    wave_id = next(iter(waves))

    # Recheck the exact lineage under the consumption lock after native replay.
    replay_handoff(handoff, store=store, repo_root=repo_root)
    protocol = _parse(ScientificProtocol, store.load_scientific_protocol(handoff.search_id))
    event_id = "m1-owner-study:" + auth.authorization_id
    payload = {
        "phase": "m1_owner_study_verification",
        "mode": auth.mode,
        "authorization_sha256": content_hash(auth.model_dump(mode="json")),
        "owner_key_sha256": content_hash(key.model_dump(mode="json")),
        "search_id": handoff.search_id,
        "wave_id": wave_id,
    }
    with store._transaction() as conn:
        _verify_signature(auth, key, _now(conn))
        for target in (key.key_id, auth.authorization_id):
            NonHoldoutQualification._unrevoked(conn, target)
        contract = store._load_contract(conn, handoff.search_id)
        store._search_active(conn, contract)
        snapshot = store._snapshot(conn, contract.campaign_id)
        if ((snapshot.lineage_version, snapshot.lineage_sha256)
                != (handoff.authority_lineage_version, handoff.authority_lineage_sha256)
                or snapshot.holdout.state != "unexposed" or snapshot.holdout.contaminated):
            raise Refused("M1_STALE_LINEAGE_OR_HOLDOUT")
        _verify_binding(auth, request, handoff, prepared, contract, protocol)
        if store._replay(conn, event_id, "nonholdout_read", payload) or conn.execute(
            """SELECT 1 FROM research_authority.authority_audit
               WHERE campaign_id=%s AND event_type='nonholdout_read'
               AND normalized_payload::jsonb->'input'->>'phase'='m1_owner_study_verification'
               AND normalized_payload::jsonb->'input'->>'search_id'=%s
               AND normalized_payload::jsonb->'input'->>'wave_id'=%s""",
            (contract.campaign_id, contract.search_id, wave_id),
        ).fetchone():
            raise Refused("M1_OWNER_STUDY_ALREADY_USED")
        store._audit(conn, event_id=event_id, event_type="nonholdout_read", payload=payload,
                     campaign=store._campaign(conn, contract.campaign_id))
    return event_id


class M1StudyExecution(M1StudyAuthorization):
    schema_version: Literal["cpw_m1_study_execute_v2"]
    designation_id: Identity
    qualification_sha256: Sha
    original_evidence_sha256: Sha
    expected_output_root: Annotated[str, Field(pattern=r"^scratch/m1/historical/(TEST_ONLY|results)/[A-Za-z0-9_-]+$")]


class M1OwnerDesignation(HistoricalDesignation):
    """Versioned owner control in the existing immutable custody table."""

    schema_version: Literal["cpw_m1_owner_study_custody_v2"]
    request: M1ExecutionRequest
    owner_key: M1TrustedOwnerKey
    authorization: M1StudyExecution


def execution_marker(request, prepared, output_root):
    """The signed request binds these bytes without a circular signature hash."""
    return {
        "mode": "M1_HISTORICAL_V2", "data_slice_identity": request.data_identity,
        "contract_hash": request.contract_hash, "mapping_sha256": content_hash(prepared),
        "output_root": output_root,
        **{obj.role + "_path": obj.repo_path for obj in request.objects},
        **{obj.role + "_sha256": obj.sha256 for obj in request.objects},
    }


def _verify_m1_gate_c(root, contract, source, evidence, mode):
    """Read-only reproduction of the native Spec crossing. It grants no study authority."""
    from tools.canon_intake import spec_writer as writer
    from tools.research_factory.original_source import _committed, digest, path, semantic_hash
    from .m1_source import exact_json

    if type(evidence) is not dict or set(evidence) != {"gate_c_approval"}:
        raise Refused("M1_NATIVE_GATE_C_REQUIRED")
    relative = f"research/strategy_specs/{contract.strategy_spec_id}.strategy_spec.json"
    spec_raw = _committed(root, relative, contract.repo_sha)
    spec = exact_json(spec_raw)
    golden = exact_json(_committed(root, "research/strategy_specs/STRAT-SPEC-0003.strategy_spec.json", contract.repo_sha))
    if (contract.strategy_spec_id == "STRAT-SPEC-0003" or semantic_hash(spec) == semantic_hash(golden)
            or digest(spec_raw) != contract.strategy_spec_hash):
        raise Refused("M1_ORIGINAL_PARENT_REQUIRED")
    gate_path = evidence["gate_c_approval"]
    if (not isinstance(gate_path, str) or not gate_path.startswith("scratch/")
            or not gate_path.endswith(".json") or gate_path.startswith(M1_REAL_ROOT + "sources/")):
        raise Refused("M1_GATE_C_METADATA_PATH")
    gate_raw = path(root, gate_path).read_bytes()
    gate = exact_json(gate_raw)
    records = [exact_json(line) for line in _committed(root, writer.AUDIT_PATH.as_posix(), contract.repo_sha).splitlines() if line.strip()]
    matched = [r for r in records if r.get("canonical_target_path") == relative]
    if len(matched) != 1 or len([r for r in records if r.get("approval_id") == gate.get("approval_id")]) != 1:
        raise Refused("M1_GATE_C_AUDIT")
    audit = matched[0]
    if (digest(gate_raw) != source.gate_c_approval_sha256
            or audit.get("approval_record_sha256") != source.gate_c_approval_sha256
            or audit.get("approved_content_sha256") != contract.strategy_spec_hash
            or audit.get("schema_version") != "gate_c_strategy_spec_write_audit_v1"
            or audit.get("writer_version") != writer.WRITER_VERSION
            or audit.get("validation_outcome") != "passed_before_write"
            or audit.get("approved_by") != "Karl" or gate.get("approved_by") != "Karl"
            or gate.get("approval_scope") != "one_append_only_canonical_strategy_spec_write"
            or gate.get("authorizes_execution") is not False or gate.get("content_reviewed") is not True
            or audit.get("source_hashes") != gate.get("source_hashes")):
        raise Refused("M1_GATE_C_CONTENT_BINDING")
    scope = writer.validate_approval_scope(gate)
    if scope is None or scope["mode"] != mode:
        raise Refused("M1_GATE_C_MODE_SCOPE")
    if (audit.get("m1_scope") != scope
                              or audit.get("approval_schema_version") != writer.M1_APPROVAL_VERSION):
        raise Refused("M1_GATE_C_SCOPE_BINDING")
    draft_id = gate["source_draft_id"]
    if not isinstance(draft_id, str) or writer.DRAFT_ID_RE.fullmatch(draft_id) is None:
        raise Refused("M1_GATE_C_DRAFT_ID")
    expected_paths = {
        "source_draft": (writer.DRAFT_ROOT / f"{draft_id}.draft_packet.json").as_posix(),
        "review_trail": (writer.REVIEW_ROOT / f"{draft_id}.review_events.jsonl").as_posix(),
        "eligibility_report": f"scratch/WP-CANON-ELIGIBILITY-VALIDATOR-01/reports/{draft_id}.eligibility_report.json",
    }
    for key, expected_path in expected_paths.items():
        if gate[key]["path"] != expected_path:
            raise Refused("M1_GATE_C_SOURCE_ROLE")
        path(root, expected_path)
    refs = {key: writer._verify_ref(root, gate[key], key) for key in expected_paths}
    for key, ref in refs.items():
        path(root, ref[0])
        if (audit[key]["path"], audit[key]["sha256"]) != ref[:2]:
            raise Refused("M1_GATE_C_SOURCE_BINDING")
    writer._validate_draft(exact_json(refs["source_draft"][3]), refs["source_draft"][0],
                           gate["source_draft_id"], gate["source_hashes"])
    reviews = writer._validate_reviews(refs["review_trail"][3], gate["source_draft_id"])
    writer._validate_eligibility(exact_json(refs["eligibility_report"][3]), gate["source_draft_id"], refs, reviews)
    writer._independent_checks(spec, relative, refs, gate["approval_id"], m1_scope=scope)
    source.require_spec(spec)


def verify_m1_execution_scope(conn, gate, study, request, *, consumed):
    """No token or caller-supplied key can replace a current native owner record."""
    from .m1_source import M1StudyQualification
    from tools.research_factory.evidence import _load_m1_preparation

    if type(study) is not dict or set(study) != {
        "authorization", "handoff", "prepared", "qualification", "original_evidence", "output_root",
    }:
        raise Refused("M1_SIGNED_STUDY_REQUIRED")
    auth = _parse(M1StudyExecution, study["authorization"])
    qualification = _parse(M1StudyQualification, study["qualification"])
    handoff = validate_handoff(study["handoff"])
    waves = {proposal.wave_id for proposal in handoff.proposal_records}
    if len(waves) != 1:
        raise Refused("M1_STUDY_WAVE_MISMATCH")
    designation = gate._native._record(conn, auth.designation_id, "designation", M1OwnerDesignation)
    key = designation.owner_key
    if (designation.request != request or designation.authorization != auth
            or request.study_authorization_id != auth.authorization_id
            or auth.mode != qualification.mode
            or auth.repo_sha != _code_sha() or auth.repo_sha != handoff.repo_sha):
        raise Refused("M1_STUDY_OWNER_SCOPE")
    if auth.mode == "TEST_ONLY":
        if (not all(v.startswith("TEST-ONLY-") for v in (auth.authorization_id, auth.key_id, designation.record_id))
                or designation.approval_reference != "TEST-ONLY"
                or not all(v.startswith("FIXTURE-HISTORICAL-") for v in (request.campaign_id, request.search_id))
                or not all(obj.repo_path.startswith(M1_REAL_ROOT + "sources/TEST_ONLY/") for obj in request.objects)
                or not auth.expected_output_root.startswith(M1_REAL_ROOT + "TEST_ONLY/")):
            raise Refused("M1_TEST_ONLY_SCOPE")
    elif (any(v.startswith(("TEST-ONLY-", "FIXTURE-HISTORICAL-")) for v in (
              auth.authorization_id, auth.key_id, designation.record_id, request.campaign_id, request.search_id))
          or any(obj.repo_path.startswith(M1_REAL_ROOT + "sources/TEST_ONLY/") for obj in request.objects)
          or designation.approval_reference == "TEST-ONLY"
          or not auth.expected_output_root.startswith(M1_REAL_ROOT + "results/")):
        raise Refused("M1_OWNER_KEY_SCOPE")
    if auth.mode == "OWNER_CONTROLLED":
        import subprocess

        observed = subprocess.run(
            ["git", "diff", "--no-ext-diff", "--quiet", auth.repo_sha, "--",
             "lib/backtest.py", "research/schemas", "tools/canon_intake", "tools/data_ingestion",
             "tools/lab_pipeline", "tools/registry", "tools/research_autonomy",
             "tools/research_factory", "tools/research_runner", "tools/research_search"],
            cwd=Path(__file__).resolve().parents[2], capture_output=True,
        )
        if observed.returncode != 0:
            raise Refused("M1_STALE_EXECUTION_CODE")
    _verify_signature(auth, key, _now(conn))
    _valid(designation, _now(conn))
    for target in (auth.authorization_id, key.key_id):
        gate._native._unrevoked(conn, target)
    contract = gate.store._load_contract(conn, request.search_id)
    gate.store._search_active(conn, contract)
    snapshot = gate.store._snapshot(conn, contract.campaign_id)
    if snapshot.holdout.state != "unexposed" or snapshot.holdout.contaminated:
        raise Refused("M1_STALE_LINEAGE_OR_HOLDOUT")
    if not consumed and (snapshot.lineage_version, snapshot.lineage_sha256) != (
        handoff.authority_lineage_version, handoff.authority_lineage_sha256,
    ):
        raise Refused("M1_STALE_LINEAGE_OR_HOLDOUT")
    envelope_row = conn.execute(
        "SELECT semantic_payload FROM research_authority.envelope_registry WHERE envelope_id=%s AND envelope_version=%s",
        (contract.envelope_id, contract.envelope_version),
    ).fetchone()
    protocol = _parse(ScientificProtocol, json.loads(envelope_row["semantic_payload"])["scientific_protocol"])
    _verify_binding(auth, request, handoff, study["prepared"], contract, protocol)
    _load_m1_preparation(gate.root, study["prepared"], contract, request,
                        M1_REAL_MAPPING, M1_REAL_ROOT, M1_REAL_VERSION)
    if (content_hash(qualification.model_dump(mode="json")) != auth.qualification_sha256
            or content_hash(study["original_evidence"]) != auth.original_evidence_sha256
            or study["output_root"] != auth.expected_output_root
            or request.owner_execution_marker_sha256 != content_hash(
                execution_marker(request, study["prepared"], study["output_root"]))):
        raise Refused("M1_STUDY_EVIDENCE_SUBSTITUTION")
    qualification.require_source(request.source)
    if qualification.as_of_ms > _now(conn):
        raise Refused("M1_SOURCE_AS_OF_FUTURE")
    _verify_m1_gate_c(gate.root, contract, request.source, study["original_evidence"], auth.mode)
    event_id = "m1-owner-study:" + auth.authorization_id
    payload = {"phase": "m1_historical_execute_v2", "study_sha256": content_hash(study),
               "request_sha256": content_hash(request.model_dump(mode="json")),
               "search_id": request.search_id, "wave_id": next(iter(waves))}
    old = gate.store._replay(conn, event_id, "nonholdout_read", payload)
    if bool(old) != consumed:
        raise Refused("M1_OWNER_STUDY_ALREADY_USED" if old else "M1_STUDY_NOT_CONSUMED")
    return auth, event_id, payload


def authorize_m1_execution(gate, *, attestation, request, envelope, contract, repo_sha, study):
    """A crash consumes the scope. Recovery never silently repeats a possible trial."""
    if type(gate.store) is not ResearchAuthorityStore or study is None:
        raise Refused("M1_SIGNED_STUDY_REQUIRED")
    request = _parse(M1ExecutionRequest, request)
    attestation = _parse(HistoricalAttestation, attestation)
    study = json.loads(canonical_json(study))
    with gate.store._transaction() as conn:
        if conn.execute("SELECT 1 FROM research_authority.authority_audit WHERE event_id=%s",
                        ("m1-owner-study:" + request.study_authorization_id,)).fetchone():
            raise Refused("M1_OWNER_STUDY_ALREADY_USED")
    replay_handoff(validate_handoff(study["handoff"]), store=gate.store, repo_root=gate.root)
    with gate.store._transaction() as conn:
        auth, event_id, payload = verify_m1_execution_scope(conn, gate, study, request, consumed=False)
        if attestation.designation_id != auth.designation_id:
            raise Refused("M1_SIGNED_DESIGNATION_SUBSTITUTION")
        gate._durable(conn, attestation, request)
        if conn.execute(
            """SELECT 1 FROM research_authority.authority_audit
               WHERE campaign_id=%s AND event_type='nonholdout_read'
               AND normalized_payload::jsonb->'input'->>'phase'='m1_historical_execute_v2'
               AND normalized_payload::jsonb->'input'->>'search_id'=%s
               AND normalized_payload::jsonb->'input'->>'wave_id'=%s""",
            (request.campaign_id, request.search_id, payload["wave_id"]),
        ).fetchone():
            raise Refused("M1_OWNER_STUDY_ALREADY_USED")
        gate.store._audit(conn, event_id=event_id, event_type="nonholdout_read", payload=payload,
                          campaign=gate.store._campaign(conn, request.campaign_id))
    return gate._authorize_sources(attestation=attestation, request=request, envelope=envelope,
                                    contract=contract, repo_sha=repo_sha, study=study)
