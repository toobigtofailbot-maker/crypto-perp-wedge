"""D3-2: custodian-authorized, study-specific historical nonholdout source custody.

Reuses the 02J owner-controlled custodian/revocation records, `nonholdout_control` table and
`nonholdout_read` audit event. Adds only a historical designation grammar
(`cpw_nonholdout_historical_v1`) that 02J's synthetic validator can never accept, and an
OS-enforced use-time lease. No migration, second ledger, approval or scientific authority.

Order enforced for the original-study route: authorize (custodial integrity read under an
OS lease) -> D4 `_execution_binding` may hash -> fresh Karl marker -> `consume_for_run`
(durable recheck, single use) -> runner -> `verify_unchanged` -> `verify_commit` at
terminal commit. Unsupported storage fails closed.

Threat model: trusts the host OS, the custodian key and Karl's owner DB connection. The
lease blocks writes/renames/deletes of the leased file and its ancestors on Windows and
requires FS_IMMUTABLE_FL on Linux; it does not stop other local processes from reading.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import sys
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from psycopg import Connection
from psycopg import Error as DatabaseError
from psycopg.pq import TransactionStatus
from pydantic import Field, ValidationError, model_validator

from .envelope import canonical_json, content_hash, validate_envelope
from .m1_source import M1_REAL_ROOT, M1_REAL_VERSION, M1_ROOT, M1_VERSION, M1HistoricalSource, M1Source, Symbol
from .models import Count, Identity, Positive, RepoSha, Sha, StrictModel
from .nonholdout_qualification import (
    CADENCE,
    Custodian,
    Interval,
    NonHoldoutQualification,
    _code_sha,
    _now,
    _parse,
    _valid,
)
from .store import AuthorityConflict, ResearchAuthorityStore

SCHEMA = "cpw_nonholdout_historical_v1"
M1_SCHEMA = "cpw_m1_fixture_custody_v1"
M1_REAL_SCHEMA = "cpw_m1_historical_custody_v1"
M1_EXECUTION_SCHEMA = "cpw_m1_historical_custody_v2"
M1_REAL_BLOCK = "BLOCKED_M1_REAL_GATE_C_SIGNATURE_AND_EXECUTE_AUTHORITY"
M1_RECEIPT = "cpw_m1_fixture_reader_use_v1"
M1_ROLES = ("ohlcv_input", "funding_input")
ROLES = ("ohlcv_input", "d4_catalog_slice", "d2_import_report")
STORAGE = {"win32": "windows_share_deny_write_v1", "linux": "linux_immutable_flag_v1"}
REFUSAL = "BLOCKED_NONHOLDOUT_CUSTODY"
REVOKED = "BLOCKED_DATA_USE_OR_REVOKED"
RepoPath = Annotated[str, Field(pattern=r"^[A-Za-z0-9_./-]+$", max_length=400)]


class Refused(AuthorityConflict):
    """Bounded refusal code only; never echoes inputs or protected bytes."""


class HistoricalObject(StrictModel):
    role: Literal["ohlcv_input", "d4_catalog_slice", "d2_import_report"]
    repo_path: RepoPath
    sha256: Sha
    byte_length: Positive
    device: Count
    inode: Positive

    @model_validator(mode="after")
    def role_path(self):
        root, suffix = {
            "ohlcv_input": ("data/processed/d4a/", ".csv"),
            "d4_catalog_slice": ("research/data_slices/", ".catalog_slice.json"),
            "d2_import_report": ("research/data_slices/", ".import_report.json"),
        }[self.role]
        if (not self.repo_path.startswith(root) or not self.repo_path.endswith(suffix)
                or any(p in {"", ".", ".."} for p in self.repo_path.split("/"))):
            raise ValueError("role-scoped ordinary repo path required")
        return self


class HistoricalRequest(StrictModel):
    schema_version: Literal["cpw_nonholdout_historical_v1"]
    purpose: Literal["historical_nonholdout_study_read"]
    repository: Literal["toobigtofailbot-maker/crypto-perp-wedge"]
    repo_sha: RepoSha
    campaign_id: Identity
    search_id: Identity
    contract_hash: Sha
    strategy_spec_hash: Sha
    original_parent_sha256: Sha
    contamination_domain_id: Identity
    holdout_id: Identity
    envelope_sha256: Sha
    protocol_sha256: Sha
    data_identity: Identity
    data_version: Identity
    instrument: Literal["BTCUSDT"]
    venue: Literal["Binance USDT-M"]
    market: Literal["perpetual"]
    timeframe: Literal["15m"]
    # The D4 adapter consumes the entire physical object: it IS the effective window.
    effective_window: Interval
    label_horizon_bars: Literal[0]
    fitting: Literal["none"]
    storage: Literal["windows_share_deny_write_v1", "linux_immutable_flag_v1"]
    objects: Annotated[tuple[HistoricalObject, ...], Field(min_length=3, max_length=3)]

    @model_validator(mode="after")
    def closed_dependencies(self):
        if tuple(o.role for o in self.objects) != ROLES:
            raise ValueError("exactly the three D4 inputs in order")
        if len({o.repo_path for o in self.objects}) != 3:
            raise ValueError("distinct objects required")
        step = CADENCE["15m"]
        if self.effective_window.start_ms % step or self.effective_window.end_ms % step:
            raise ValueError("partial bar window")
        return self


class M1Object(HistoricalObject):
    role: Literal["ohlcv_input", "funding_input"]

    @model_validator(mode="after")
    def role_path(self):
        if (not self.repo_path.startswith(M1_ROOT)
                or not self.repo_path.endswith("/" + self.role + ".json")
                or any(part in {"", ".", ".."} for part in self.repo_path.split("/"))):
            raise ValueError("M1 source must be a role-scoped TEST_ONLY JSON object")
        return self


class M1Request(HistoricalRequest):
    schema_version: Literal["cpw_m1_fixture_custody_v1"]
    purpose: Literal["m1_fixture_read"]
    data_version: Literal["cpw_m1_fixture_source_v1"]
    instrument: Symbol
    timeframe: Literal["15m", "1h"]
    objects: tuple[M1Object, M1Object]
    source: M1Source

    @model_validator(mode="after")
    def closed_dependencies(self):
        source = self.source
        if ((self.data_identity, self.instrument, self.timeframe, self.effective_window)
                != (source.identity, source.instrument, source.timeframe, source.effective_window)
                or self.original_parent_sha256 != self.strategy_spec_hash
                or tuple(obj.role for obj in self.objects) != M1_ROLES
                or tuple(obj.sha256 for obj in self.objects) != (source.ohlcv_sha256, source.funding_sha256)
                or not all(value.startswith("TEST-ONLY-") for value in (self.campaign_id, self.search_id))):
            raise ValueError("M1 custody must bind the complete fixture cell and source pair")
        return self

    def execution_binding(self, *, mapping_sha256, seed):
        return {
            "mode": "M1_TEST_ONLY",
            "data_slice_identity": self.data_identity,
            "contract_hash": self.contract_hash,
            "mapping_sha256": mapping_sha256,
            "deterministic_seed": seed,
            "funding_cost_mode": "on",
            "source": self.source.model_dump(mode="json"),
        } | {obj.role + "_path": obj.repo_path for obj in self.objects} | {
            obj.role + "_sha256": obj.sha256 for obj in self.objects
        }


class M1HistoricalObject(M1Object):
    @model_validator(mode="after")
    def role_path(self):
        parts = self.repo_path.split("/")
        if (not self.repo_path.startswith(M1_REAL_ROOT + "sources/")
                or not self.repo_path.endswith("/" + self.role + ".json")
                or any(part in {"", ".", ".."} for part in parts)):
            raise ValueError("M1 historical source must use its isolated role path")
        return self


class M1HistoricalRequest(M1Request):
    schema_version: Literal["cpw_m1_historical_custody_v1"]
    purpose: Literal["m1_historical_study_read"]
    data_version: Literal["cpw_m1_historical_source_v1"]
    objects: tuple[M1HistoricalObject, M1HistoricalObject]
    source: M1HistoricalSource
    owner_execution_marker_sha256: Sha

    @model_validator(mode="after")
    def closed_dependencies(self):
        source = self.source
        if ((self.data_identity, self.instrument, self.timeframe, self.effective_window)
                != (source.identity, source.instrument, source.timeframe, source.effective_window)
                or self.original_parent_sha256 != self.strategy_spec_hash
                or tuple(obj.role for obj in self.objects) != M1_ROLES
                or tuple(obj.sha256 for obj in self.objects) != (source.ohlcv_sha256, source.funding_sha256)
                or any(value.startswith("TEST-ONLY-") for value in (self.campaign_id, self.search_id))):
            raise ValueError("M1 historical request/source identity mismatch")
        return self


class M1ExecutionRequest(M1HistoricalRequest):
    schema_version: Literal["cpw_m1_historical_custody_v2"]
    study_authorization_id: Identity


class HistoricalDesignation(StrictModel):
    record_id: Identity
    approved_by: Literal["Karl"]
    approval_reference: Identity
    custodian_id: Identity
    valid_from_ms: Count
    valid_until_ms: Positive
    request: HistoricalRequest
    protected_mapping_complete: Literal[True]
    protected_intervals: Annotated[tuple[Interval, ...], Field(min_length=1)]


class M1Designation(HistoricalDesignation):
    approval_reference: Literal["TEST-ONLY"]
    request: M1Request


def _schema(value):
    return value.schema_version if isinstance(value, HistoricalRequest) else value["schema_version"]


def _designation_model(request):
    if _schema(request) == M1_EXECUTION_SCHEMA:
        from .m1_study_authorization import M1OwnerDesignation

        return M1OwnerDesignation
    return M1Designation if _schema(request) == M1_SCHEMA else HistoricalDesignation


class HistoricalAttestation(StrictModel):
    attestation_id: Identity
    custodian_id: Identity
    designation_id: Identity
    designation_sha256: Sha
    request_sha256: Sha
    valid_from_ms: Count
    valid_until_ms: Positive
    signature_hex: Annotated[str, Field(pattern=r"^[0-9a-f]{128}$")]


def signing_bytes(attestation: HistoricalAttestation, *, m1_fixture: bool = False, m1_execution: bool = False) -> bytes:
    # Domain-separated from 02J so a synthetic signature can never authorize history.
    domain = (b"CPW-M1-HISTORICAL-CUSTODY-V2\x00" if m1_execution else
              b"CPW-M1-TEST-ONLY\x00" if m1_fixture else b"CPW-NONHOLDOUT-HISTORICAL-D3-2\x00")
    return domain + canonical_json(
        attestation.model_dump(mode="json", exclude={"signature_hex"})
    ).encode("ascii")


def _sha256_handle(fd: int) -> str:
    digest = hashlib.sha256()
    os.lseek(fd, 0, os.SEEK_SET)
    while chunk := os.read(fd, 1 << 20):
        digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _components(root: Path, repo_path: str) -> list[Path]:
    """Repo root, every directory, then the file; indirection anywhere is refused."""
    parts = PurePosixPath(repo_path).parts
    if any(p in {"", ".", ".."} for p in parts):
        raise Refused(REFUSAL)
    chain, cursor = [root], root
    for part in parts:
        cursor = cursor / part
        attrs = cursor.lstat()
        if stat.S_ISLNK(attrs.st_mode) or getattr(attrs, "st_file_attributes", 0) & 0x400:
            raise Refused(REFUSAL)
        chain.append(cursor)
    return chain


class _WindowsLease:
    """Share-read-only file handle plus no-delete-share ancestor handles (blocks swap)."""

    def __init__(self, chain: list[Path]):
        import ctypes
        import msvcrt
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                       wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        self._kernel, self._dirs, self.fd = kernel, [], None
        generic_read, share_read, share_write = 0x80000000, 0x1, 0x2
        open_existing, backup, no_reparse = 3, 0x02000000, 0x00200000
        invalid = wintypes.HANDLE(-1).value
        anchors = [*reversed(chain[-1].parents), *chain[1:-1]]
        try:
            for directory in dict.fromkeys(anchors):
                handle = kernel.CreateFileW(str(directory), generic_read, share_read | share_write,
                                            None, open_existing, backup | no_reparse, None)
                if handle in (None, invalid):
                    raise Refused(REFUSAL)
                self._dirs.append(handle)
            handle = kernel.CreateFileW(str(chain[-1]), generic_read, share_read, None,
                                        open_existing, no_reparse, None)
            if handle in (None, invalid):
                raise Refused(REFUSAL)
            self.fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        while self._dirs:
            self._kernel.CloseHandle(self._dirs.pop())


class _LinuxLease:
    """Requires FS_IMMUTABLE_FL on the file and every directory up to the repo root."""

    FS_IOC_GETFLAGS, FS_IMMUTABLE_FL = 0x80086601, 0x10

    def __init__(self, chain: list[Path]):
        import array
        import fcntl

        self.fd = None
        opened = []
        try:
            for index, path in enumerate(chain):
                last = index == len(chain) - 1
                flags = os.O_RDONLY | os.O_NOFOLLOW | (0 if last else os.O_DIRECTORY)
                fd = os.open(path, flags)
                opened.append(fd)
                value = array.array("l", [0])
                try:
                    fcntl.ioctl(fd, self.FS_IOC_GETFLAGS, value, True)
                except OSError:
                    raise Refused("UNSUPPORTED_IMMUTABLE_STORAGE") from None
                if not value[0] & self.FS_IMMUTABLE_FL:
                    raise Refused("UNSUPPORTED_IMMUTABLE_STORAGE")
            self.fd = opened.pop()
        finally:
            for fd in opened:
                os.close(fd)

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def _lease(chain: list[Path], storage: str):
    if STORAGE.get(sys.platform) != storage:
        raise Refused("UNSUPPORTED_IMMUTABLE_STORAGE")
    return (_WindowsLease if sys.platform == "win32" else _LinuxLease)(chain)


class HistoricalLease:
    """Nonreusable, in-memory custody of the exact designated objects for one study."""

    def __init__(self, gate, root, designation, attestation, request, leases, study=None):
        self._gate, self._root = gate, root
        self.designation, self.attestation, self.request = designation, attestation, request
        self._leases = leases
        self.receipt = None
        self.study = study

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        for lease in self._leases.values():
            lease.close()
        self._leases = {}

    def _identity(self, obj: HistoricalObject) -> None:
        lease = self._leases.get(obj.role)
        if lease is None or lease.fd is None:
            raise Refused(REFUSAL)
        facts, path_facts = os.fstat(lease.fd), (self._root / obj.repo_path).stat()
        if (facts.st_dev, facts.st_ino, facts.st_size) != (obj.device, obj.inode, obj.byte_length) or (
            path_facts.st_dev, path_facts.st_ino) != (facts.st_dev, facts.st_ino):
            raise Refused(REFUSAL)

    def require_preread(self, paths) -> None:
        """Called before D4 `_execution_binding` hashes or parses any historical byte."""
        expected = [(self._root / o.repo_path).absolute() for o in self.request.objects]
        given = [(Path(p) if Path(p).is_absolute() else self._root / p).absolute() for p in paths]
        if given != expected:
            raise Refused(REFUSAL)
        with self._gate.store._transaction() as conn:
            self._gate._durable(conn, self.attestation, self.request)
            if type(self.request) is M1ExecutionRequest:
                from .m1_study_authorization import verify_m1_execution_scope

                verify_m1_execution_scope(conn, self._gate, self.study, self.request, consumed=True)
        for obj in self.request.objects:
            self._identity(obj)

    def verify_unchanged(self) -> None:
        for obj in self.request.objects:
            self._identity(obj)
            if _sha256_handle(self._leases[obj.role].fd) != obj.sha256:
                raise Refused(REFUSAL)

    def read_m1_fixture(self, execution, *, fixture_binding_sha256):
        if type(self.request) is not M1Request:
            raise Refused(REFUSAL)
        self.require_preread([obj.repo_path for obj in self.request.objects])
        receipt = self.consume_for_run(execution=execution, approval_sha256=fixture_binding_sha256)
        return [_read_handle(self._leases[role].fd) for role in M1_ROLES], receipt

    def read_m1_execution(self, execution):
        if type(self.request) is not M1ExecutionRequest:
            raise Refused(REFUSAL)
        from .m1_study_authorization import execution_marker

        expected = execution_marker(self.request, self.study["prepared"], self.study["output_root"])
        if execution != expected:
            raise Refused("M1_STUDY_EXECUTION_SUBSTITUTION")
        self.require_preread([obj.repo_path for obj in self.request.objects])
        receipt = self.consume_for_run(execution=execution,
                                       approval_sha256=content_hash(self.study["authorization"]))
        return tuple(_read_handle(self._leases[role].fd) for role in M1_ROLES), receipt

    def consume_for_run(self, *, execution, approval_sha256: str) -> dict:
        """After the fresh Karl marker and before the runner: durable recheck, single use."""
        if self.receipt is not None:
            raise Refused("ATTESTATION_ALREADY_USED")
        for obj in self.request.objects:
            if execution.get(obj.role + "_path") != obj.repo_path or execution.get(obj.role + "_sha256") != obj.sha256:
                raise Refused(REFUSAL)
        if execution.get("data_slice_identity") != self.request.data_identity:
            raise Refused(REFUSAL)
        if type(self.request) is not M1ExecutionRequest:
            self.verify_unchanged()
        payload = {
            "phase": "historical_runner_use",
            "request_sha256": self.attestation.request_sha256,
            "attestation": self.attestation.model_dump(mode="json"),
            "execution_sha256": content_hash(dict(execution)),
            "approval_sha256": approval_sha256,
        }
        event_id = "nonholdout-read:" + self.attestation.attestation_id
        try:
            with self._gate.store._transaction() as conn:
                self._gate._durable(conn, self.attestation, self.request)
                if type(self.request) is M1ExecutionRequest:
                    from .m1_study_authorization import verify_m1_execution_scope

                    verify_m1_execution_scope(conn, self._gate, self.study, self.request, consumed=True)
                    self.verify_unchanged()
                if conn.execute("SELECT 1 FROM research_authority.authority_audit WHERE event_id=%s",
                                (event_id,)).fetchone():
                    raise Refused("ATTESTATION_ALREADY_USED")
                self._gate.store._audit(conn, event_id=event_id, event_type="nonholdout_read", payload=payload,
                                        campaign=self._gate.store._campaign(conn, self.request.campaign_id))
        except (DatabaseError, ValidationError, ValueError, TypeError) as exc:
            if isinstance(exc, Refused):
                raise
            raise Refused(REVOKED) from None
        self.receipt = {
            "schema_version": (M1_RECEIPT if type(self.request) is M1Request
                               else "cpw_historical_custody_use_receipt_v1"),
            "audit_event_id": event_id,
            "attestation_id": self.attestation.attestation_id,
            "designation_id": self.attestation.designation_id,
            "campaign_id": self.request.campaign_id,
            "request_sha256": self.attestation.request_sha256,
            "execution_sha256": payload["execution_sha256"],
            "approval_sha256": approval_sha256,
            "not_authority": True,
        }
        if type(self.request) is M1Request:
            self.receipt["test_only"] = True
        if type(self.request) is M1ExecutionRequest:
            self.receipt.update(schema_version="cpw_m1_historical_reader_use_v2", study=self.study)
        return dict(self.receipt)


class HistoricalSourceGate:
    def __init__(self, store: ResearchAuthorityStore, repo_root: Path):
        self.store = store
        self.root = repo_root.resolve(strict=True)
        self._native = NonHoldoutQualification(store)

    def designate(self, record) -> None:
        """Owner connection only (same privilege as 02J control); stores an immutable designation."""
        try:
            request = record.request if isinstance(record, HistoricalDesignation) else record["request"]
            record = _parse(_designation_model(request), record)
            raw = record.model_dump(mode="json")
            payload = {"record_id": record.record_id, "kind": "designation", "record": raw,
                       "content_sha256": content_hash(raw)}
            event_id = "nonholdout:" + record.record_id
            with self.store._transaction() as conn:
                allowed = conn.execute(
                    "SELECT has_table_privilege(current_user,'research_authority.nonholdout_control','INSERT') AS ok"
                ).fetchone()["ok"]
                if not allowed:
                    raise Refused("OWNER_CONNECTION_REQUIRED")
                if self.store._replay(conn, event_id, "nonholdout_control", payload):
                    return
                self.store._audit(conn, event_id=event_id, event_type="nonholdout_control", payload=payload)
                conn.execute("INSERT INTO research_authority.nonholdout_control VALUES (%s,%s,%s,%s,%s)",
                             (record.record_id, "designation", canonical_json(raw), content_hash(raw), event_id))
        except (KeyError, TypeError, ValueError, OSError, DatabaseError):
            raise Refused("CONTROL_REFUSED") from None

    def _durable(self, conn, attestation, request):
        """Current durable authority, revocation, validity and holdout state; never cached."""
        designation = self._native._record(conn, attestation.designation_id, "designation", _designation_model(request))
        custodian = self._native._record(conn, attestation.custodian_id, "custodian", Custodian)
        self._native._unrevoked(conn, attestation.attestation_id)
        contract = self.store._load_contract(conn, request.search_id)
        if contract.contract_hash != request.contract_hash:
            raise Refused("DURABLE_BINDING")
        campaign = self.store._campaign(conn, request.campaign_id)
        row = conn.execute("SELECT semantic_payload FROM research_authority.envelope_registry "
                           "WHERE envelope_id=%s AND envelope_version=%s",
                           (campaign["envelope_id"], campaign["envelope_version"])).fetchone()
        envelope = validate_envelope(json.loads(row["semantic_payload"]), repo_sha=request.repo_sha)
        self.store._active_envelope(conn, envelope)
        if campaign["state"] != "open":
            raise Refused("CLOSED_CAMPAIGN")
        snapshot = self.store._snapshot(conn, request.campaign_id)
        if (snapshot.envelope_content_sha256 != request.envelope_sha256
                or snapshot.contamination_domain_id != request.contamination_domain_id
                or snapshot.holdout.holdout_id != request.holdout_id
                or snapshot.holdout.state != "unexposed" or snapshot.holdout.contaminated):
            raise Refused("DURABLE_BINDING")
        if (designation.custodian_id != attestation.custodian_id or designation.request != request
                or content_hash(designation.model_dump(mode="json")) != attestation.designation_sha256
                or content_hash(request.model_dump(mode="json")) != attestation.request_sha256):
            raise Refused("ATTESTATION_BINDING")
        m1 = type(request) is M1Request
        if type(request) is M1ExecutionRequest:
            test_only = designation.authorization.mode == "TEST_ONLY"
            if (test_only != (custodian.approval_reference == "TEST-ONLY")
                    or any(value.startswith("TEST-ONLY-") != test_only
                           for value in (custodian.record_id, attestation.attestation_id))):
                raise Refused("M1_CUSTODIAN_MODE_SCOPE")
        if m1 and (custodian.approval_reference != "TEST-ONLY" or not all(
            value.startswith("TEST-ONLY-") for value in (custodian.record_id, designation.record_id,
                                                        attestation.attestation_id)
        )):
            raise Refused("M1_TEST_ONLY_CUSTODY_REQUIRED")
        if m1 or type(request) is M1ExecutionRequest:
            self.store._search_active(conn, contract)
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(custodian.public_key_hex)).verify(
            bytes.fromhex(attestation.signature_hex), signing_bytes(
                attestation, m1_fixture=m1, m1_execution=type(request) is M1ExecutionRequest))
        now = _now(conn)
        for record in (designation, custodian, attestation):
            _valid(record, now)
        return designation

    def authorize(self, *, attestation, request, envelope, contract, repo_sha: str, study=None) -> HistoricalLease:
        if _schema(request) == M1_EXECUTION_SCHEMA:
            from .m1_study_authorization import authorize_m1_execution

            return authorize_m1_execution(self, attestation=attestation, request=request, envelope=envelope,
                                          contract=contract, repo_sha=repo_sha, study=study)
        return self._authorize_sources(attestation=attestation, request=request, envelope=envelope,
                                       contract=contract, repo_sha=repo_sha)

    def _authorize_sources(self, *, attestation, request, envelope, contract, repo_sha, study=None):
        """Custodial integrity read only: verifies and leases bytes; grants no runner use."""
        leases = {}
        try:
            real = _schema(request) == M1_EXECUTION_SCHEMA and study is not None
            if not real and (_schema(request) == M1_REAL_SCHEMA or getattr(contract, "data_version", None) == M1_REAL_VERSION):
                _parse(M1HistoricalRequest, request)
                # The committed Gate C write audit does not verify a historical study signature.
                raise Refused(M1_REAL_BLOCK)
            attestation = _parse(HistoricalAttestation, attestation)
            m1 = _schema(request) == M1_SCHEMA
            request = _parse(M1ExecutionRequest if real else M1Request if m1 else HistoricalRequest, request)
            if ((contract.data_version == M1_VERSION) != m1
                    or (contract.data_version == M1_REAL_VERSION) != real):
                raise Refused("STUDY_BINDING")
            if m1 or real:
                if type(self.store) is not ResearchAuthorityStore:
                    raise Refused(REFUSAL)
                request.source.require_partition(contract.split_protocol)
            if repo_sha != _code_sha():
                raise Refused("STALE_CODE")
            envelope = validate_envelope(envelope, repo_sha=repo_sha)
            protocol = envelope.scientific_protocol
            if (request.repo_sha != repo_sha or request.envelope_sha256 != envelope.content_sha256
                    or request.protocol_sha256 != content_hash(protocol.model_dump(mode="json"))):
                raise Refused("CODE_ENVELOPE_BINDING")
            if (request.campaign_id, request.search_id, request.contract_hash, request.strategy_spec_hash,
                request.data_identity, request.data_version, request.repo_sha,
                request.holdout_id) != (contract.campaign_id, contract.search_id, contract.contract_hash,
                                        contract.strategy_spec_hash, contract.data_identity,
                                        contract.data_version, contract.repo_sha,
                                        contract.split_protocol.final_holdout_ref):
                raise Refused("STUDY_BINDING")
            if (m1 or real) and (request.instrument not in envelope.surface.instruments
                       or request.timeframe not in envelope.surface.timeframes):
                raise Refused("CODE_ENVELOPE_BINDING")
            with self.store._transaction() as conn:
                self.store._active_envelope(conn, envelope)
                designation = self._durable(conn, attestation, request)
                if real:
                    from .m1_study_authorization import verify_m1_execution_scope

                    verify_m1_execution_scope(conn, self, study, request, consumed=True)
                horizon = (protocol.purge_bars + protocol.embargo_bars) * CADENCE[request.timeframe]
                window = request.effective_window
                if any(window.start_ms - horizon < h.end_ms and h.start_ms < window.end_ms + horizon
                       for h in designation.protected_intervals):
                    raise Refused("PROTECTED_OVERLAP")
                if window.end_ms > _now(conn):
                    raise Refused("INCOMPLETE_AVAILABILITY")
                if conn.execute("SELECT 1 FROM research_authority.authority_audit WHERE event_id=%s",
                                ("nonholdout-read:" + attestation.attestation_id,)).fetchone():
                    raise Refused("ATTESTATION_ALREADY_USED")
            # Pin every object before reading any byte, then hash through the leased handles.
            for obj in request.objects:
                leases[obj.role] = _lease(_components(self.root, obj.repo_path), request.storage)
            lease = HistoricalLease(self, self.root, designation, attestation, request, leases, study)
            if real:
                with self.store._transaction() as conn:
                    self._durable(conn, attestation, request)
                    verify_m1_execution_scope(conn, self, study, request, consumed=True)
                    lease.verify_unchanged()
            else:
                lease.verify_unchanged()
            if m1 or real:
                return lease
            catalog = json.loads(_read_handle(leases["d4_catalog_slice"].fd))
            if (catalog.get("slice_identity", {}).get("data_slice_identity") != request.data_identity
                    or catalog.get("normalized", {}).get("sha256") != request.objects[0].sha256.removeprefix("sha256:")
                    or catalog.get("normalized", {}).get("path", "").replace("\\", "/") != request.objects[0].repo_path):
                raise Refused(REFUSAL)
            report = json.loads(_read_handle(leases["d2_import_report"].fd))
            if (report.get("normalized", {}).get("sha256") != catalog["normalized"]["sha256"]
                    or report.get("normalized", {}).get("path", "").replace("\\", "/") != request.objects[0].repo_path):
                raise Refused(REFUSAL)
            _verify_coverage(request, contract, catalog, report, leases["ohlcv_input"].fd)
            return lease
        except Refused:
            for item in leases.values():
                item.close()
            raise
        except (AuthorityConflict, ValidationError, ValueError, TypeError, KeyError, OSError,
                InvalidSignature, DatabaseError):
            for item in leases.values():
                item.close()
            raise Refused(REFUSAL) from None

    def verify_commit(self, receipt: dict, *, _transaction=None):
        """Recheck custody in the native terminal transaction, or as a standalone diagnostic."""
        from .store import _terminal_evidence

        try:
            if _transaction is not None:
                if (_transaction is not _terminal_evidence.get()
                        or _transaction[0] is not self.store or _transaction[2] != self.root
                        or type(_transaction[1]) is not Connection
                        or _transaction[1].info.transaction_status != TransactionStatus.INTRANS):
                    raise Refused(REVOKED)
                return self._verify_commit(_transaction[1], receipt)
            with self.store._transaction() as conn:
                request = self._verify_commit(conn, receipt)
                if type(request) in (M1Request, M1ExecutionRequest):
                    return request
        except Refused:
            raise
        except (AuthorityConflict, ValidationError, ValueError, TypeError, KeyError, IndexError, DatabaseError):
            raise Refused(REVOKED) from None

    def m1_observation(self, receipt, observation_sha256, *, record=False):
        """Bind fixture evidence using the existing native audit transaction."""
        if type(self.store) is not ResearchAuthorityStore:
            raise Refused(REVOKED)
        with self.store._transaction() as conn:
            request = self._verify_commit(conn, receipt)
            if type(request) is not M1Request:
                raise Refused(REVOKED)
            event_id = receipt["audit_event_id"] + ":m1-observation"
            payload = {
                "phase": "m1_fixture_observation",
                "use_receipt": receipt,
                "observation_sha256": observation_sha256,
            }
            if not self.store._replay(conn, event_id, "nonholdout_read", payload):
                if not record:
                    raise Refused("M1_TEST_ONLY_OBSERVATION_ABSENT")
                self.store._audit(conn, event_id=event_id, event_type="nonholdout_read",
                                  payload=payload, campaign=self.store._campaign(conn, request.campaign_id))
            return request

    def _verify_commit(self, conn, receipt):
        row = conn.execute("SELECT normalized_payload FROM research_authority.authority_audit "
                           "WHERE event_id=%s AND event_type='nonholdout_read'",
                           (receipt["audit_event_id"],)).fetchone()
        if row is None:
            raise Refused(REVOKED)
        used = json.loads(row["normalized_payload"])["input"]
        attestation = _parse(HistoricalAttestation, used["attestation"])
        if (used["execution_sha256"] != receipt["execution_sha256"]
                or used["approval_sha256"] != receipt["approval_sha256"]
                or attestation.attestation_id != receipt["attestation_id"]):
            raise Refused(REVOKED)
        if receipt.get("schema_version") == "cpw_m1_historical_reader_use_v2":
            from .m1_study_authorization import M1OwnerDesignation, verify_m1_execution_scope

            model = M1OwnerDesignation
        else:
            model = M1Designation if receipt.get("schema_version") == M1_RECEIPT else HistoricalDesignation
        designation = self._native._record(conn, attestation.designation_id, "designation", model)
        if model is M1Designation and (
                used["phase"] != "historical_runner_use"
                or receipt["audit_event_id"] != "nonholdout-read:" + attestation.attestation_id
                or used["request_sha256"] != receipt["request_sha256"]
                or receipt.get("not_authority") is not True
                or receipt.get("test_only") is not True):
            raise Refused(REVOKED)
        self._durable(conn, attestation, designation.request)
        if type(designation.request) is M1ExecutionRequest:
            verify_m1_execution_scope(conn, self, receipt["study"], designation.request, consumed=True)
            if (used["phase"] != "historical_runner_use"
                    or used["request_sha256"] != receipt["request_sha256"]
                    or receipt["approval_sha256"] != content_hash(receipt["study"]["authorization"])):
                raise Refused(REVOKED)
        if (receipt.get("designation_id") != designation.record_id
                or receipt.get("campaign_id") != designation.request.campaign_id
                or receipt.get("request_sha256") != attestation.request_sha256):
            raise Refused(REVOKED)
        return designation.request


def _read_handle(fd: int) -> bytes:
    os.lseek(fd, 0, os.SEEK_SET)
    chunks = []
    while chunk := os.read(fd, 1 << 20):
        chunks.append(chunk)
    return b"".join(chunks)


def _verify_coverage(request, contract, catalog, report, fd):
    """Bind the entire leased primitive D4 CSV, not a selected strategy window."""
    import pandas as pd

    def ms(value):
        stamp = pd.Timestamp(value)
        if stamp.tzinfo is None or stamp.utcoffset().total_seconds() != 0:
            raise ValueError("UTC required")
        if stamp.value % 1_000_000:
            raise ValueError("millisecond precision required")
        return stamp.value // 1_000_000

    try:
        step = CADENCE["15m"]
        window = request.effective_window
        expected = (window.start_ms, window.end_ms)
        development = tuple(ms(v) for v in contract.split_protocol.development_window.split("/"))
        coverage = catalog["range"]
        count = (window.end_ms - window.start_ms) // step
        if (development != expected or catalog["catalog_version"] != request.data_version
                or catalog["source_type"] != "offline_bulk_or_local_file" or catalog["stream"] != "ohlcv"
                or (ms(coverage["start_utc"]), ms(coverage["end_utc"]) + step) != expected
                or coverage != report["range"]
                or type(coverage["row_count"]) is not int or coverage["row_count"] != count
                or type(coverage["expected_row_count"]) is not int or coverage["expected_row_count"] != count):
            raise Refused("PHYSICAL_COVERAGE_MISMATCH")
        frame = pd.read_csv(io.BytesIO(_read_handle(fd)))
        times = frame["open_time_ms"]
        if (len(frame) != count or times.dtype.kind not in "iu"
                or times.tolist() != list(range(*expected, step))):
            raise Refused("PHYSICAL_COVERAGE_MISMATCH")
        if "open_time" in frame and [ms(v) for v in frame["open_time"]] != times.tolist():
            raise Refused("PHYSICAL_COVERAGE_MISMATCH")
        if "close_time_ms" in frame and (frame["close_time_ms"] != times + step - 1).any():
            raise Refused("PHYSICAL_COVERAGE_MISMATCH")
    except (ValueError, TypeError, KeyError, OverflowError):
        raise Refused("PHYSICAL_COVERAGE_MISMATCH") from None
