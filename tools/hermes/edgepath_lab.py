"""Manually invoked, bounded U04 research lab. The only downstream path is a fixture lease."""
from dataclasses import dataclass
import time
import os
import stat
from pathlib import Path
from hashlib import sha256
from copy import deepcopy
from uuid import UUID

from tools.data_ingestion.edgepath_observation_contract import new_output, safe_path
from tools.hermes.a1_shadow.contracts import digest, require, write_json
from tools.research_advisory import edgepath_lab_reader as reader
from tools.research_advisory import edgepath_quantitative_review as quantitative
from tools.research_advisory import edgepath_quantitative_native as native


@dataclass(frozen=True)
class Round:
    cohort: reader.Cohort
    proofs: tuple
    attempts: tuple
    comparison: dict | None


def freeze(cohort, source_hash, previous):
    """Pin exact original inputs and the permitted policy before running the worker."""
    files = [Path(__file__), Path(reader.__file__), Path(reader.graph.__file__),
             Path(reader.__file__).with_name("edgepath_lab_inspect.lock.json")]
    code = {p.name: sha256(p.read_bytes()).hexdigest() for p in files}
    run_id = digest([cohort.request["inputs"], source_hash, code])
    return reader.seal(dict(schema="cpw_u04_manifest_v1", mode="TEST_ONLY", policy=deepcopy(reader.POLICY),
                            run_id=run_id, code=code, skill_version="U04-ICM-v1",
                            roles=reader.graph.profile_identity(cohort.seat), inputs=digest(cohort.request),
                            cutoff=cohort.request["end_ms"] + 4000, source=source_hash,
                            previous=previous["content_sha256"] if previous else None,
                            not_authority=True))


def validate(manifest, cohort, source_hash, previous):
    require(manifest == freeze(cohort, source_hash, previous), "MANIFEST_BINDING")
    require(cohort.request["end_ms"] - cohort.request["start_ms"] == 6*reader.DAY and
            len(cohort.inputs) == 7 and len(cohort.request["grid"]) == 260, "COHORT_BOUND")
    if previous:
        require(cohort.request["start_ms"] > previous["cutoff"], "COHORT_OVERLAP")
    reader.source_broker(cohort.source, source_hash, manifest["cutoff"])
    require(cohort.runtime == cohort.seat / "runtime" and cohort.output.name == "review.json"
            and cohort.source == cohort.output.parent / "literature.json", "COHORT_PATH")


def check_time(deadline):
    require(time.monotonic() < deadline, "LAB_TIMEOUT")


def check_space(root):
    """Count external fixture artifacts, never follow junctions or hard links."""
    used = 0
    for folder, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            info = os.lstat(os.path.join(folder, name))
            require(not (info.st_file_attributes & 0x400), "LAB_LINK")
            if stat.S_ISREG(info.st_mode):
                require(info.st_nlink == 1, "LAB_LINK")
                used += info.st_size
                require(used <= reader.POLICY["limits"]["bytes"], "LAB_BYTES")
    return used


def run(*, root, first, manifest, second, lease, human_invocation=False):
    """The fixture harness supplies a fresh lease per admitted task and nothing else."""
    require(human_invocation is True, "DEFAULT_OFF")
    root = safe_path(root)
    require(reader.a1.lookup(root) is not None and root.is_dir(), "LAB_ROOT")
    deadline = time.monotonic() + reader.POLICY["limits"]["seconds"]
    validate(manifest, first, manifest["source"], None)
    require(first.output.parent == root / "one", "COHORT_PATH")
    require(not (root / "started.json").exists(), "OUTPUT_EXISTS")
    # The claim lives outside the run directory, so selecting another output path
    # cannot retry the same frozen inputs after an ambiguous dispatch.
    write_json(new_output(first.seat / ("claim-" + manifest["run_id"] + ".json")), manifest)
    write_json(new_output(root / "started.json"), manifest)
    rounds, records = [], []
    attempts_started = []
    stage = "START"
    cohort = first
    try:
        for index in (1, 2):
            stage = "COHORT"
            check_time(deadline)
            check_space(root)
            previous = records[-1] if records else None
            if previous:
                cohort, source_hash = second(previous)
                check_time(deadline)
                previous = reader.retrieve(root / "memory1.json", previous, cohort.request["end_ms"] + 4000)
                manifest = freeze(cohort, source_hash, previous)
                validate(manifest, cohort, source_hash, previous)
                require(cohort.output.parent == root / "two" and cohort.seat == first.seat, "COHORT_PATH")
                write_json(new_output(root / "manifest2.json"), manifest)
            check_time(deadline)
            stage = "WORKER"
            verified = quantitative.review(cohort.request, cohort.inputs, cohort.runtime)
            check_time(deadline)
            write_json(new_output(cohort.output), verified.report)
            stage = "RANKING"
            proposal = reader.plan(cohort, verified, manifest["source"], previous)
            write_json(new_output(root / f"request{index}.json"), proposal)
            if previous:
                baseline = reader.plan(cohort, verified, manifest["source"], previous, baseline=True)
                require(baseline["submitted"][0]["cell"] != proposal["submitted"][0]["cell"],
                        "NO_DECISION_CHANGE")
                write_json(new_output(root / "baseline.json"), baseline)
            proofs, attempts = [], []
            for task in proposal["submitted"]:
                check_time(deadline)
                check_space(root)
                cell = task["cell"]
                candidate, center = native.choice(verified, *cell)
                require(candidate == task["candidate"], "CANDIDATE")
                stage = "LEASE"
                started = dict(round=index, cell=cell, candidate=candidate, request=proposal["content_sha256"])
                write_json(new_output(root / f"claim{index}-{cell[0]}-{cell[1]}.json"), started)
                attempts_started.append(started)
                with lease(cohort, verified, tuple(cell), center) as grant:
                    from tools.prefect_integration.edgepath_quantitative_consumer import run_fixture
                    stage = "PREFECT"
                    check_time(deadline)
                    feedback, result, flow_id = run_fixture(**cohort.original(), **grant, human_invocation=True)
                    proof = dict(handoff=grant["handoff"], reader=grant["custody"]._gate,
                                 result=result, expected=feedback)
                check_time(deadline)
                require(proof["expected"]["candidate"] == candidate, "DISPATCH_BINDING")
                attempt = dict(flow_id=str(UUID(str(flow_id))), feedback=proof["expected"])
                write_json(new_output(root / f"attempt{index}-{cell[0]}-{cell[1]}.json"),
                           attempt)
                attempts.append(attempt)
                native_dir = root / f"{cell[0]}-{cell[1]}"
                native_dir.mkdir(exist_ok=True)
                write_json(new_output(native_dir / "handoff.json"), proof["handoff"].model_dump(mode="json"))
                write_json(new_output(native_dir / "population.json"), result["fixture_observation"]["population"])
                write_json(new_output(native_dir / "mapping.json"), result["prepared"])
                stage = "READ_BACK"
                native.verify_feedback(**cohort.original(), **proof)
                check_time(deadline)
                proofs.append(proof)
            stage = "AGGREGATE"
            batch, record = reader.evaluate(cohort, proposal, proofs, previous, attempts=attempts, verified=verified)
            check_time(deadline)
            write_json(new_output(root / f"aggregate{index}.json"), batch)
            write_json(new_output(root / f"memory{index}.json"), record)
            comparison = None
            if index == 1:
                stage = "BENCHMARK"
                comparison = reader.benchmark(cohort, proposal, record, proofs, verified)
                check_time(deadline)
                write_json(new_output(root / "benchmark.json"), comparison)
            rounds.append(Round(cohort, tuple(proofs), tuple(attempts), comparison))
            records.append(record)
        queue = reader.observe(records, records[-1]["cutoff"], rounds[0].comparison)
        check_time(deadline)
        check_space(root)
        write_json(new_output(root / "queue.json"), queue)
        check_time(deadline)
        write_json(new_output(first.seat / ("completed-" + records[0]["inputs"] + ".json")),
                   dict(queue=queue["content_sha256"], manifest=digest(reader.local(root / "started.json")),
                        not_authority=True))
        return tuple(rounds), queue
    except Exception as exc:
        write_json(new_output(root / "hold.json"), dict(state="HOLD", reason=type(exc).__name__,
                                                         stage=stage, attempts=attempts_started,
                                                         completed_rounds=len(rounds), not_authority=True))
        raise


def read(*, root, rounds, expected, cutoff):
    """Reconcile original inputs and durable observations, never acquire a new lease."""
    root = safe_path(root)
    require(reader.a1.lookup(root) is not None and root.is_dir(), "LAB_ROOT")
    deadline = time.monotonic() + reader.POLICY["limits"]["read_seconds"]
    check_space(root)
    require(len(rounds) == 2 and not (root / "hold.json").exists(), "INCOMPLETE_RUN")
    records = []
    for index, item in enumerate(rounds, 1):
        cohort = item.cohort
        check_time(deadline)
        require(cohort.output.parent == root / ("one" if index == 1 else "two"), "COHORT_PATH")
        manifest = reader.local(root / ("started.json" if index == 1 else "manifest2.json"))
        previous = records[-1] if records else None
        validate(manifest, cohort, manifest["source"], previous)
        if index == 1:
            require(reader.local(cohort.seat / ("claim-" + manifest["run_id"] + ".json")) == manifest,
                    "CLAIM_MISMATCH")
            anchor = reader.local(cohort.seat / ("completed-" + manifest["inputs"] + ".json"))
            require(anchor == dict(queue=expected["content_sha256"], manifest=digest(manifest),
                                   not_authority=True), "QUEUE_ANCHOR")
            require(reader.local(root / "benchmark.json") == item.comparison and
                    item.comparison["content_sha256"] == expected["benchmark"], "BENCHMARK_MISMATCH")
            withdrawal = reader.local(cohort.output.parent / "withdrawn.json")
            require(digest(withdrawal) == item.comparison["withdrawal_shortlist"]["source"], "WITHDRAWAL_BINDING")
        for attempt, proof in zip(item.attempts, item.proofs, strict=True):
            source = attempt["feedback"]["source"]
            key = source["instrument"] + "-" + source["timeframe"]
            require(reader.local(root / f"attempt{index}-{key}.json") == attempt, "ATTEMPT_MISMATCH")
            originals = dict(handoff=proof["handoff"].model_dump(mode="json"),
                             mapping=proof["result"]["prepared"],
                             population=proof["result"]["fixture_observation"]["population"])
            for name, original in originals.items():
                require(reader.local(root / key / (name + ".json"), 4_000_000) == original, "EXPORT_MISMATCH")
            require(reader.local(root / f"claim{index}-{key}.json") ==
                    dict(round=index, cell=[source["instrument"], source["timeframe"]],
                         candidate=attempt["feedback"]["candidate"],
                         request=reader.local(root / f"request{index}.json")["content_sha256"]),
                    "ATTEMPT_CLAIM")
        verified = quantitative.load_verified(**cohort.original())
        check_time(deadline)
        proposal = reader.plan(cohort, verified, manifest["source"], previous)
        require(proposal == reader.local(root / f"request{index}.json"), "REQUEST_MISMATCH")
        if previous:
            reader.retrieve(root / "memory1.json", previous, proposal["cutoff"])
            require(reader.plan(cohort, verified, manifest["source"], previous, baseline=True)
                    == reader.local(root / "baseline.json"), "BASELINE_MISMATCH")
        check_time(deadline)
        _, record = reader.evaluate(cohort, proposal, item.proofs, previous, attempts=item.attempts, verified=verified,
                                    expected=reader.local(root / f"aggregate{index}.json"))
        require(record == reader.local(root / f"memory{index}.json"), "MEMORY_MISMATCH")
        records.append(record)
    queue = reader.observe(records, cutoff, rounds[0].comparison)
    check_time(deadline)
    require(queue == expected == reader.local(root / "queue.json"), "QUEUE_MISMATCH")
    return queue
