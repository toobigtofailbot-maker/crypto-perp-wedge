"""Manually invoked, bounded U04 research lab. The only downstream path is a fixture lease."""
from dataclasses import dataclass
import time
import os
import stat

from tools.data_ingestion.edgepath_observation_contract import new_output, safe_path
from tools.hermes.a1_shadow.contracts import digest, require, write_json
from tools.research_advisory import edgepath_lab_reader as reader
from tools.research_advisory import edgepath_quantitative_review as quantitative
from tools.research_advisory import edgepath_quantitative_native as native


@dataclass(frozen=True)
class Round:
    cohort: reader.Cohort
    proofs: tuple


def freeze(cohort, source_hash, previous):
    """Pin exact original inputs and the permitted policy before running the worker."""
    return reader.seal(dict(schema="cpw_u04_manifest_v1", mode="TEST_ONLY", policy=reader.POLICY,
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


def run(*, root, first, manifest, second, dispatch, human_invocation=False):
    """The fixture harness supplies a fresh lease per admitted task and nothing else."""
    require(human_invocation is True, "DEFAULT_OFF")
    root = safe_path(root)
    require(reader.a1.lookup(root) is not None and root.is_dir(), "LAB_ROOT")
    deadline = time.monotonic() + reader.POLICY["limits"]["seconds"]
    validate(manifest, first, manifest["source"], None)
    write_json(new_output(root / "started.json"), manifest)
    rounds, records = [], []
    cohort = first
    try:
        for index in (1, 2):
            check_time(deadline)
            check_space(root)
            previous = records[-1] if records else None
            if previous:
                cohort, source_hash = second(previous)
                previous = reader.retrieve(root / "memory1.json", previous, cohort.request["end_ms"] + 4000)
                manifest = freeze(cohort, source_hash, previous)
                validate(manifest, cohort, source_hash, previous)
                write_json(new_output(root / "manifest2.json"), manifest)
            verified = quantitative.review(cohort.request, cohort.inputs, cohort.runtime)
            check_time(deadline)
            write_json(new_output(cohort.output), verified.report)
            proposal = reader.plan(cohort, verified, manifest["source"], previous)
            write_json(new_output(root / f"request{index}.json"), proposal)
            if previous:
                baseline = reader.plan(cohort, verified, manifest["source"], previous, baseline=True)
                require(baseline["submitted"][0]["cell"] != proposal["submitted"][0]["cell"],
                        "NO_DECISION_CHANGE")
                write_json(new_output(root / "baseline.json"), baseline)
            proofs = []
            for task in proposal["submitted"]:
                check_time(deadline)
                check_space(root)
                cell = task["cell"]
                candidate, center = native.choice(verified, *cell)
                require(candidate == task["candidate"], "CANDIDATE")
                proof, flow_id = dispatch(cohort, verified, cell, center)
                check_time(deadline)
                require(proof["expected"]["candidate"] == candidate, "DISPATCH_BINDING")
                write_json(new_output(root / f"attempt{index}-{cell[0]}-{cell[1]}.json"),
                           dict(flow_id=str(flow_id), feedback=proof["expected"]))
                native.verify_feedback(**cohort.original(), **proof)
                proofs.append(proof)
            batch, record = reader.evaluate(cohort, proposal, proofs, previous)
            check_time(deadline)
            write_json(new_output(root / f"aggregate{index}.json"), batch)
            write_json(new_output(root / f"memory{index}.json"), record)
            if index == 1:
                comparison = reader.benchmark(cohort, proposal, record)
                check_time(deadline)
                write_json(new_output(root / "benchmark.json"), comparison)
            rounds.append(Round(cohort, tuple(proofs)))
            records.append(record)
        queue = reader.observe(records, records[-1]["cutoff"])
        check_time(deadline)
        check_space(root)
        write_json(new_output(root / "queue.json"), queue)
        return tuple(rounds), queue
    except Exception as exc:
        write_json(new_output(root / "hold.json"), dict(state="HOLD", reason=type(exc).__name__,
                                                         completed_rounds=len(rounds), not_authority=True))
        raise


def read(*, root, rounds, expected, cutoff):
    """Reconcile original inputs and durable observations, never acquire a new lease."""
    root = safe_path(root)
    require(len(rounds) == 2 and not (root / "hold.json").exists(), "INCOMPLETE_RUN")
    records = []
    for index, item in enumerate(rounds, 1):
        cohort = item.cohort
        manifest = reader.local(root / ("started.json" if index == 1 else "manifest2.json"))
        previous = records[-1] if records else None
        validate(manifest, cohort, manifest["source"], previous)
        verified = quantitative.load_verified(**cohort.original())
        proposal = reader.plan(cohort, verified, manifest["source"], previous)
        require(proposal == reader.local(root / f"request{index}.json"), "REQUEST_MISMATCH")
        if previous:
            reader.retrieve(root / "memory1.json", previous, proposal["cutoff"])
            require(reader.plan(cohort, verified, manifest["source"], previous, baseline=True)
                    == reader.local(root / "baseline.json"), "BASELINE_MISMATCH")
        _, record = reader.evaluate(cohort, proposal, item.proofs, previous,
                                    expected=reader.local(root / f"aggregate{index}.json"))
        require(record == reader.local(root / f"memory{index}.json"), "MEMORY_MISMATCH")
        records.append(record)
    queue = reader.observe(records, cutoff)
    require(queue == expected == reader.local(root / "queue.json"), "QUEUE_MISMATCH")
    return queue
