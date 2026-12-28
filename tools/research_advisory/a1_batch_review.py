"""Manual offline intake of already captured A1 advisories. Rows are review evidence, never authority."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from tools.hermes.a1_shadow import contracts, snapshots
from tools.hermes.a1_shadow.contracts import (
    Rejected,
    check_path,
    closed,
    digest,
    encoded,
    read_json,
    require,
    safe_text,
    stamp,
    utc,
    verify_snapshot,
    write_json,
)

from . import a1_consumer

INTAKE = "cpw_a1_batch_intake_v1"
OBSERVATIONS = "cpw_a1_batch_observations_v1"
RECEIPT = "cpw_a1_batch_verification_v1"
ARCHIVED = "ARCHIVED_ADVISORY_REPLAY"
SYNTHETIC = "SYNTHETIC_FIXTURE_REPLAY"
EVIDENCE = {"HOST_PRINTED_LOG": "ARCHIVED_NONCURRENT", "OPERATOR_SUPPLIED": "ARCHIVED_NONCURRENT",
            "CONTROLLED_FIXTURE": "CONTROLLED_FIXTURE"}
DISPOSITIONS = ("VERIFIED_REVIEW_QUEUE_ONLY", "VERIFIED_HOLD", "REFUSED", "MISSING")
MAX_CELLS = 64
MAX_LIST = 1024
MAX_INPUT_BYTES = 256_000_000
RAW = ("exchange_info", "klines", "funding")
SHA256, GIT_SHA = r"[0-9a-f]{64}", r"[0-9a-f]{40}"
FOLDER = r"(?!(?i:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:/|$))[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
BAD_INPUT = (LookupError, TypeError, ValueError, ArithmeticError, AttributeError, RecursionError, OSError)


def text(value, pattern, reason):
    require(isinstance(value, str) and re.fullmatch(pattern, value) is not None, reason)


def hashes(value, pattern, reason):
    require(isinstance(value, list) and len(value) <= MAX_LIST, reason)
    for item in value:
        text(item, pattern, reason)
    require(len(set(value)) == len(value), reason)


def verify_manifest(m):
    closed(m, "schema batch_id mode anchor_provenance evaluation_clock admitted_symbols prior_snapshot_sha256 cells")
    require(m["schema"] == INTAKE, "MANIFEST_VERSION")
    text(m["batch_id"], r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", "BATCH_ID")
    require(m["mode"] in (ARCHIVED, SYNTHETIC), "MODE")
    if m["mode"] == ARCHIVED:
        require(isinstance(m["anchor_provenance"], str) and m["anchor_provenance"] in EVIDENCE, "ANCHOR_PROVENANCE")
    else:
        require(m["anchor_provenance"] is None, "ANCHOR_PROVENANCE")
    now = datetime.now(UTC)
    if m["evaluation_clock"] != "CELL_AS_OF":
        text(m["evaluation_clock"], r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", "EVALUATION_CLOCK")
        require(utc(m["evaluation_clock"]) <= now, "FUTURE_CLOCK")
    hashes(m["admitted_symbols"], r"[A-Z0-9]{2,16}USDT", "ADMITTED_SYMBOLS")
    hashes(m["prior_snapshot_sha256"], SHA256, "PRIOR_SNAPSHOTS")
    cells = m["cells"]
    require(isinstance(cells, list) and 1 <= len(cells) <= MAX_CELLS, "CELL_COUNT")
    for c in cells:
        closed(c, "symbol as_of timeframe venue contract_type contract_epoch producer_repo_sha packet_sha256 snapshot_dir packet_dir")
        require(isinstance(c["symbol"], str) and c["symbol"] in m["admitted_symbols"], "UNADMITTED_SYMBOL")
        text(c["as_of"], r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", "UTC_REQUIRED")
        require(utc(c["as_of"]) <= now, "FUTURE_ASOF")
        require(c["timeframe"] == "1h", "UNSUPPORTED_TIMEFRAME")
        require(c["venue"] == "BINANCE_USDM" and c["contract_type"] == "PERPETUAL", "PERP_IDENTITY")
        require(type(c["contract_epoch"]) is int and c["contract_epoch"] > 0, "CONTRACT_EPOCH")
        text(c["producer_repo_sha"], GIT_SHA, "PRODUCER_SHA")
        if m["mode"] == ARCHIVED:
            text(c["packet_sha256"], SHA256, "PACKET_ANCHOR_REQUIRED")
        else:
            require(c["packet_sha256"] is None, "SYNTHETIC_HAS_NO_HOST_ANCHOR")
        for name in ("snapshot_dir", "packet_dir"):
            text(c[name], rf"{FOLDER}(?:/{FOLDER}){{0,3}}", "CELL_PATH")
    require(len({(c["symbol"], c["as_of"]) for c in cells}) == len(cells), "DUPLICATE_CELL")
    for name in ("snapshot_dir", "packet_dir"):
        require(len({c[name].casefold() for c in cells}) == len(cells), "DUPLICATE_PATH")
    return m


def open_batch(path):
    """Read the manifest. Its own external folder is the only input root."""
    path = Path(path).absolute()
    for name in (str(path), os.path.realpath(path)):
        require(not name.startswith(("\\\\", "//")), "NETWORK_PATH")
    require(not any((p / ".git").exists() for p in path.parents), "EXTERNAL_ONLY")
    return verify_manifest(read_json(path)), path.parent


def check_inputs(root, cells):
    """Bound the total size and refuse unlisted sibling cells. One folder level, no crawl."""
    folders = {root / c[name] for c in cells for name in ("snapshot_dir", "packet_dir")}
    listed = {os.path.normcase(p) for p in folders}
    for parent in {p.parent for p in folders}:
        check_path(parent)
        if parent.is_dir():
            with os.scandir(parent) as entries:
                for n, entry in enumerate(entries):
                    require(n < MAX_LIST, "FOLDER_BOUND")
                    artifacts = [Path(entry.path) / name for name in ("snapshot.json", "advisory.json")]
                    require(os.path.normcase(entry.path) in listed
                            or not any(p.exists() for p in artifacts), "UNEXPECTED_CELL")
    files = [root / c["packet_dir"] / "advisory.json" for c in cells]
    files += [root / c["snapshot_dir"] / name for c in cells
              for name in ("snapshot.json", *(r + ".raw.json" for r in RAW))]
    require(sum(p.stat().st_size for p in files if p.exists()) <= MAX_INPUT_BYTES, "BATCH_INPUT_BOUND")


def validator_identity():
    """The reading code, distinct from the producer commit recorded in each packet."""
    code = {Path(m.__file__).name: hashlib.sha256(Path(m.__file__).read_bytes().replace(b"\r\n", b"\n")).hexdigest()
            for m in (contracts, snapshots, a1_consumer)}
    code[Path(__file__).name] = hashlib.sha256(Path(__file__).read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=Path(__file__).parent, env=env,
                              capture_output=True, text=True, timeout=30, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        raise Rejected("VALIDATOR_IDENTITY") from None
    text(head, GIT_SHA, "VALIDATOR_IDENTITY")
    return {"repo_sha": head, "code_sha256": code}


def evidence_class(m):
    """Repeated on every row, so a fixture row keeps its label outside its batch."""
    return EVIDENCE.get(m["anchor_provenance"], "SYNTHETIC_FIXTURE")


def millis(value):
    return stamp(datetime.fromtimestamp(value // 1000, UTC))


def usage_numbers(usage):
    """Bounded numbers only. A1 counts are cumulative over its run, so rows must not be summed."""
    names = ("requests_reserved", "max_requests", "observed_tokens", "max_observed_tokens")
    return {**{k: usage[k] if type(usage[k]) is int else None for k in names},
            "complete": usage["complete"] if isinstance(usage["complete"], bool) else None,
            "semantics": "CUMULATIVE_OVER_PRODUCER_RUN"}


def read_cell(m, cell, root, prior):
    row = {**{k: v for k, v in cell.items() if k not in ("snapshot_dir", "packet_dir", "packet_sha256")},
           "expected_packet_sha256": cell["packet_sha256"], "evidence_class": evidence_class(m), "disposition": "REFUSED", "reason": None,
           "evaluation_utc": cell["as_of"] if m["evaluation_clock"] == "CELL_AS_OF" else m["evaluation_clock"],
           "raw_rechecked": False, "observation": None}
    folder = root / cell["snapshot_dir"]
    snapshot_path, packet_path = folder / "snapshot.json", root / cell["packet_dir"] / "advisory.json"
    try:
        for path, reason in ((snapshot_path, "MISSING_SNAPSHOT"), (packet_path, "MISSING_PACKET")):
            check_path(path)
            if not path.exists():
                return {**row, "disposition": "MISSING", "reason": reason}
        snapshot = verify_snapshot(read_json(snapshot_path))
        require(snapshot["synthetic"] is (m["mode"] == SYNTHETIC), "MODE_MISMATCH")
        for key in ("symbol", "as_of", "timeframe", "venue", "contract_type", "contract_epoch"):
            require(snapshot[key] == cell[key], "CELL_IDENTITY_MISMATCH")
        if m["mode"] == ARCHIVED:
            for name in RAW:
                require((folder / (name + ".raw.json")).exists(), "MISSING_RAW_SOURCE")
            snapshots.recheck_raw(snapshot, folder)
            row["raw_rechecked"] = True
        packet = read_json(packet_path)
        record = a1_consumer.consume(packet, snapshot, repo_sha=cell["producer_repo_sha"],
                                     admitted=m["admitted_symbols"], clock=row["evaluation_utc"], prior=prior,
                                     host_observed_packet_sha256=cell["packet_sha256"])
        # The native reader adds usage only after every integrity check, so a HOLD without it is a refusal.
        if "subscription_usage" not in record:
            return {**row, "reason": record["reason"]}
        if m["mode"] == SYNTHETIC:
            origins = [packet["graph"]["origin"], *(r["origin"] for r in packet["receipts"].values())]
            require(set(origins) == {"LABELED_SYNTHETIC"}, "SYNTHETIC_LABEL_REQUIRED")
        snapshot_sha = digest(snapshot)
        observed = {name: s["observed_utc"] for name, s in snapshot["sources"].items()}
        observation = {
            **{k: record[k] for k in ("decision", "C0", "C1", "C2", "disagreement", "duplicate",
                                      "predictive_score", "synthetic", "latency_seconds")},
            "snapshot_sha256": snapshot_sha, "packet_sha256": packet["content_sha256"],
            "raw_sha256": {name: s["raw_sha256"] for name, s in snapshot["sources"].items()},
            "source_observed_utc": observed,
            "source_observed_after_as_of": any(utc(t) > utc(cell["as_of"]) for t in observed.values()),
            "last_bar_close_utc": millis(snapshot["bars"][-1][1]),
            "last_funding_utc": millis(snapshot["funding"][-1][0]),
            "expires_utc": packet["expires_utc"], "unknowns": snapshot["unknowns"],
            "subscription_usage": usage_numbers(record["subscription_usage"])}
    except Rejected as exc:
        return {**row, "reason": str(exc)}
    except BAD_INPUT:
        return {**row, "reason": "MALFORMED_ARTIFACT"}
    prior.append(snapshot_sha)
    queued = record["decision"] == "REVIEW_QUEUE_ONLY"
    return {**row, "disposition": DISPOSITIONS[0] if queued else DISPOSITIONS[1],
            "reason": record["reason"], "observation": observation}


def intake(manifest_path):
    """Replay every listed cell through the native reader and return one row per cell, in order."""
    m, root = open_batch(manifest_path)
    check_inputs(root, m["cells"])
    prior = list(m["prior_snapshot_sha256"])
    rows = [read_cell(m, cell, root, prior) for cell in m["cells"]]
    counts = {name: sum(r["disposition"] == name for r in rows) for name in DISPOSITIONS}
    result = {"schema": OBSERVATIONS, "not_authority": True, "batch_id": m["batch_id"], "mode": m["mode"],
              "evidence_class": evidence_class(m),
              "anchor_provenance": m["anchor_provenance"], "anchor_is_custody_proof": False,
              "current_recommendation": False, "point_in_time_metadata_claimed": False,
              "manifest_sha256": digest(m), "validator": validator_identity(),
              "strategy_eligibility": "UNKNOWN", "confidence": None,
              "counts": {"expected": len(m["cells"]), **counts}, "cells": rows}
    result["content_sha256"] = digest(result)
    safe_text(encoded(result).decode())
    return result


def load_verified(manifest_path, observations_path):
    """Consumer entry point: return rows recomputed from the original inputs, or refuse."""
    path = Path(observations_path).absolute()
    claimed = read_json(path)
    rebuilt = intake(manifest_path)
    require(isinstance(claimed, dict) and claimed.get("schema") == OBSERVATIONS, "OBSERVATIONS_VERSION")
    require(claimed.get("validator") == rebuilt["validator"], "VALIDATOR_CHANGED")
    require(path.read_bytes() == encoded(rebuilt), "OBSERVATIONS_MISMATCH")
    return rebuilt


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--manifest", required=True, help="external manifest; its folder is the input root")
    p.add_argument("--verify", help="recompute this observation batch and write a receipt to --output")
    p.add_argument("--output", required=True, help="new external file")
    args = p.parse_args(argv)
    try:
        output = Path(args.output).absolute()
        require(not os.path.realpath(output).startswith(("\\\\", "//")), "NETWORK_PATH")
        require(not output.exists(), "OUTPUT_EXISTS")
        if args.verify:
            batch = load_verified(args.manifest, args.verify)
            result = {"schema": RECEIPT, "not_authority": True, "reproduced": True, "batch_id": batch["batch_id"],
                      "evidence_class": batch["evidence_class"], "manifest_sha256": batch["manifest_sha256"],
                      "observations_sha256": batch["content_sha256"], "validator": batch["validator"],
                      "counts": batch["counts"]}
            result["content_sha256"] = digest(result)
        else:
            result = intake(args.manifest)
        write_json(output, result)
    except (Rejected, *BAD_INPUT) as exc:
        reason = str(exc) if isinstance(exc, Rejected) else "MALFORMED_OR_UNAVAILABLE_INPUT"
        print(json.dumps({"state": "HOLD", "reason": reason, "not_authority": True}))
        return 2
    counts = result["counts"]
    complete = counts["REFUSED"] == counts["MISSING"] == 0
    print(json.dumps({"state": "WRITTEN" if complete else "WRITTEN_WITH_REFUSALS", "schema": result["schema"], "content_sha256": result["content_sha256"],
                      "counts": counts, "not_authority": True}))
    return 0 if complete else 3


if __name__ == "__main__":
    raise SystemExit(main())
