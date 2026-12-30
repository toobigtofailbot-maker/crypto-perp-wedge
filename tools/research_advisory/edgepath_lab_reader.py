"""U04 frozen fixture policy, evidence broker and independent advisory reader."""
import asyncio
import importlib.metadata
import json
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
import re

from tools.data_ingestion.edgepath_observation_capture import strict_json
from tools.data_ingestion.edgepath_observation_contract import read_plain, safe_path
from tools.hermes.a1_shadow import edgepath_lab_graph as graph, snapshots
from tools.hermes.a1_shadow.contracts import (
    HERMES_SHA, ROLES, UPSTREAM_SHA, Rejected, closed, digest, encoded, require, utc, write_json,
)
from tools.research_advisory import a1_batch_review as a1

POLICY = dict(version="cpw_u04_policy_v1", mode="TEST_ONLY", provider="OFF", model="LABELED_SYNTHETIC",
              preferred="GPT-6.2 Sol Light/low", tools=["sealed_snapshot", "local_metadata", "fixture_evaluator"],
              hermes=HERMES_SHA, tradingagents=UPSTREAM_SHA, roles=list(ROLES),
              tasks=["market_scout", "hypothesis", "critic", "portfolio_context", "director", "evaluator"],
              limits=dict(rounds=2, cells=3, variants=6, graph_calls=64, tool_calls=16, provider_calls=0,
                          seconds=3600, role_seconds=180, bytes=64_000_000, memory=4_294_967_296, processes=8),
              criteria=["source_and_clock", "critic_veto", "distinct_graph", "complete_population", "costs",
                        "unmeasured_edge", "coverage_gap"], universe=["BTCUSDT", "ETHUSDT"])
HOUR = 3_600_000
DAY = 24 * HOUR
POLICY["ranking"] = ["lesson_match", "uncovered_clock", "uncovered_market", "new_clock_sample_depth",
                     "smaller_bar_count", "symbol", "clock"]
POLICY["limits"]["read_seconds"] = 1500
POLICY["pins"] = graph.PINS


def seal(value):
    return {**value, "content_sha256": digest(value)}


def checked(value, reason):
    require(isinstance(value, dict) and value.get("content_sha256") ==
            digest({k: v for k, v in value.items() if k != "content_sha256"}), reason)
    return value


def local(path, limit=256_000):
    raw = read_plain(safe_path(path), limit)
    value = strict_json(raw)
    require(encoded(value) == raw, "CANONICAL_BYTES")
    return value


def source_broker(path, expected, cutoff):
    """Only bounded, locally attributed metadata. No text, commands, URLs or external resolution."""
    rows = local(path, 16_384)
    require(type(rows) is list and 1 <= len(rows) <= 16 and digest(rows) == expected, "SOURCE_ANCHOR")
    latest, history, versions = {}, [], {}
    for row in rows:
        closed(row, "id version first_seen expires rights attribution topic claim symbol status content_sha256")
        checked(row, "SOURCE_HASH")
        require(re.fullmatch(r"FIXTURE-[0-9]{3}", row["id"]) and row["attribution"] == "U04_FIXTURE"
                and row["topic"] == "SETTLEMENT_COVERAGE" and row["symbol"] in POLICY["universe"]
                and row["claim"] in ("UNVERIFIED", "METADATA_ONLY")
                and row["status"] in ("ACTIVE", "WITHDRAWN", "CORRECTED")
                and row["rights"] in ("FIXTURE_REVIEW", "UNKNOWN", "WITHDRAWN"), "SOURCE_FIELDS")
        require(all(type(row[k]) is int for k in ("first_seen", "expires", "version")) and
                0 < row["first_seen"] < row["expires"] and 1 <= row["version"] <= 16, "SOURCE_CLOCK")
        old = versions.get(row["id"])
        if old:
            if row == old:
                history.append(dict(id=row["id"], version=row["version"], state="DUPLICATE"))
                continue
            require(row["version"] == old["version"] + 1 and row["symbol"] == old["symbol"]
                    and row["first_seen"] > old["first_seen"], "SOURCE_CONFLICT")
        else:
            require(row["version"] == 1, "SOURCE_VERSION")
        versions[row["id"]] = row
        if row["first_seen"] > cutoff:
            history.append(dict(id=row["id"], version=row["version"], state="FUTURE"))
            continue
        latest[row["id"]] = row
        history.append(dict(id=row["id"], version=row["version"], state=row["status"]))
    admitted = {}
    for row in latest.values():
        if row["rights"] == "FIXTURE_REVIEW" and row["status"] != "WITHDRAWN" and cutoff < row["expires"]:
            require(row["symbol"] not in admitted, "AMBIGUOUS_SOURCE")
            admitted[row["symbol"]] = row
        else:
            history.append(dict(id=row["id"], version=row["version"], state="REFUSED"))
    return admitted, history


@dataclass(frozen=True)
class Cohort:
    request: dict
    inputs: tuple
    runtime: Path
    output: Path
    source: Path
    seat: Path

    def original(self):
        return dict(request=self.request, inputs=self.inputs, runtime=self.runtime, output=self.output)


def admissible(info):
    return (info["decision"] == "REVIEW_QUEUE_ONLY" and info["synthetic"] is True
            and not info["duplicate"] and not info["disagreement"])


def roles(cohort, verified):
    """Rebuild the native reader decision and its exact graph and profile identities."""
    pairs = {i.a1 for i in cohort.inputs}
    require(len(pairs) == 1 and None not in pairs, "ROLE_ANCHOR")
    manifest, output = next(iter(pairs))
    batch = a1.load_verified(manifest, output)
    require(batch["mode"] == a1.SYNTHETIC and all(i["a1"] == batch["content_sha256"]
            for i in cohort.request["inputs"]), "ROLE_ANCHOR")
    identities = graph.profile_identity(cohort.seat)
    context = {}
    for row in batch["cells"]:
        symbol = row["symbol"]
        require(symbol in POLICY["universe"] and symbol not in context, "ROLE_CELL")
        info = row["observation"]
        require(row["disposition"] == "VERIFIED_REVIEW_QUEUE_ONLY" and admissible(info)
                and not info["source_observed_after_as_of"],
                "ROLE_HOLD")
        cutoff = int(utc(row["as_of"]).timestamp() * 1000)
        matches = [r for r in verified.report["rows"] if r["key"] ==
                   [symbol, row["contract_epoch"], "1h", cutoff]]
        require(len(matches) == 1 and matches[0]["a1"] == "REVIEW_QUEUE_ONLY", "ROLE_CUTOFF")
        snapshot = local(manifest.parent / "snapshots" / symbol / "snapshot.json")
        cell = next(c for c in a1.read_json(manifest)["cells"] if c["symbol"] == symbol)
        require(cell["snapshot_dir"] == f"snapshots/{symbol}" and cell["packet_dir"] == f"run/{symbol}",
                "ROLE_PATH")
        # Synthetic intake skips the archived raw check. Reuse the native normalization
        # with its original capture flag, retaining the fixture flag on the actual packet.
        folder = manifest.parent / cell["snapshot_dir"]
        for name in snapshot["sources"]:
            read_plain(safe_path(folder / (name + ".raw.json")), 256_000)
        snapshots.recheck_raw(dict(snapshot, synthetic=False), folder)
        proof = local(manifest.parent / "run" / symbol / "graph.json", 512_000)
        packet = local(manifest.parent / "run" / symbol / "advisory.json")
        require(packet == graph.packet(snapshot, proof, identities, row["producer_repo_sha"],
                                       packet["latency_seconds"]), "ROLE_PROVENANCE")
        require(row["producer_repo_sha"] == cohort.request["repo_sha"] and
                row["as_of"] == snapshot["as_of"] and row["contract_epoch"] == snapshot["contract_epoch"],
                "ROLE_BINDING")
        require(0 <= packet["latency_seconds"] <= POLICY["limits"]["role_seconds"], "ROLE_TIME")
        bars, funding = verified.sources[symbol, "1h"]
        require(snapshot["bars"] == [[b[0], b[6], *map(float, b[1:6])] for b in bars if b[6] < cutoff]
                and snapshot["funding"] == [[f["fundingTime"], float(f["fundingRate"])]
                                             for f in funding if f["fundingTime"] <= cutoff], "ROLE_SOURCE")
        context[symbol] = dict(packet=packet["content_sha256"], graph=digest(proof), profile=identities,
                               snapshot=digest(snapshot), models=proof["model_calls"], tools=len(proof["calls"]),
                               tokens=None, latency=packet["latency_seconds"], bytes=len(encoded(proof)),
                               portfolio="HOLD", dissent=packet["reports"]["research-critic"]["dissent"],
                               decision=info["decision"], cutoff=cutoff)
    require(set(context) == set(POLICY["universe"]), "ROLE_COVERAGE")
    return context


def plan(cohort, verified, source_hash, previous=None, *, baseline=False):
    from tools.research_advisory import edgepath_quantitative_native as native
    cutoff = cohort.request["end_ms"] + 4000
    require(all(t <= cutoff for t in cohort.request["label_cutoffs"]), "FUTURE_LABEL")
    sources, history = source_broker(cohort.source, source_hash, cutoff)
    context = roles(cohort, verified)
    require(sum(x["models"] for x in context.values()) <= 32 and sum(x["tools"] for x in context.values()) <= 8,
            "GRAPH_BUDGET")
    backlog = []
    used = {tuple(t["cell"]) for t in previous["submitted"]} if previous else set()
    gap = tuple(previous["lesson"]["next_cell"]) if previous and not baseline else None
    for trial in verified.report["trials"]:
        candidate = trial["candidate"]
        symbol, epoch, clock = candidate["key"]
        cell = (symbol, clock)
        source = sources.get(symbol)
        state = trial["state"]
        if state == "SELECTED":
            if not source:
                state = "SOURCE_REFUSED"
            elif cell in used:
                state = "DUPLICATE_COVERAGE"
            else:
                state = "ELIGIBLE"
        bars = len(verified.sources[cell][0]) if cell in verified.sources else 0
        backlog.append(dict(cell=list(cell), epoch=epoch, candidate=trial["id"], state=state,
                            graph=candidate["graph"], hypothesis=candidate["hypothesis"],
                            falsifier=candidate["falsifier"], source=source["content_sha256"] if source else None,
                            role=context.get(symbol, {}).get("packet"), budget_variants=2,
                            horizon="next fully opened bar", incumbent="bar_return", family="STRAT-SPEC-0003",
                            qualification="UNKNOWN", uncertainty="UNMEASURED",
                            expected_bars=bars, priority=None))
    eligible = [t for t in backlog if t["state"] == "ELIGIBLE"]
    limit = 1 if previous else 2
    require(len(eligible) >= limit, "NO_ADMISSIBLE_GAP")
    submitted = []
    for _ in range(limit):
        covered = used | {tuple(t["cell"]) for t in submitted}
        clocks = {c for _, c in covered}
        markets = {s for s, _ in covered}
        for item in eligible:
            symbol, clock = item["cell"]
            # Once a clock has been sampled, additional bars no longer reduce
            # clock coverage uncertainty. Prefer the cheaper remaining cell.
            new_clock = clock not in clocks
            depth = item["expected_bars"] // 144 if new_clock and item["uncertainty"] == "UNMEASURED" else 0
            item["priority"] = [int(tuple(item["cell"]) == gap), int(new_clock),
                                int(symbol not in markets), depth,
                                -item["expected_bars"]]
        choice = min(eligible, key=lambda t: ([-v for v in t["priority"]], t["cell"]))
        submitted.append(choice)
        eligible.remove(choice)
    require(not gap or tuple(submitted[0]["cell"]) == gap, "NO_ADMISSIBLE_GAP")
    if not previous:
        require(len({x["cell"][1] for x in submitted}) == 2, "CLOCK_DIVERSITY")
    for t in submitted:
        require(t["graph"] == ["bar_return", "funding_realized_rate"], "STRUCTURAL_CHALLENGER")
        native.choice(verified, *t["cell"])
    return seal(dict(schema="cpw_u04_request_v1", cutoff=cutoff, policy=digest(POLICY),
                     inputs=digest(cohort.request), review=verified.report["content_sha256"],
                     source=source_hash, history=history, roles=context, backlog=backlog,
                     submitted=submitted, baseline=baseline, previous=previous["content_sha256"] if previous and not baseline else None,
                     not_authority=True))

def evaluate(cohort, proposal, proofs, previous=None, *, attempts, verified, expected=None):
    """Re-read native custody before deriving the lesson. Missing selected cells remain visible."""
    from tools.research_advisory import edgepath_quantitative_native as native
    require(verified.report == local(cohort.output, 4_000_000), "REVIEW_MISMATCH")
    require(proposal == plan(cohort, verified, proposal["source"], previous), "PROPOSAL_MISMATCH")
    batch = native.aggregate(**cohort.original(), proofs=proofs, expected=expected)
    require(len(attempts) == len(proofs) == len({a["flow_id"] for a in attempts}) and
            all(a["feedback"] == p["expected"] for a,p in zip(attempts,proofs,strict=True)), "ATTEMPT_SET")
    require(proposal["inputs"] == digest(cohort.request) and proposal["policy"] == digest(POLICY)
            and proposal["review"] == batch["review"] and proposal["not_authority"] is True,
            "PROPOSAL_IDENTITY")
    by_id = {x["candidate"]: x for x in batch["results"]}
    submitted = proposal["submitted"]
    require(set(by_id) == {x["candidate"] for x in submitted}
            and batch["counts"]["completed"] == len(submitted)
            and batch["counts"]["variants"] == 2 * len(submitted)
            and batch["outcomes"] == {"successful": 2 * len(submitted)}
            and batch["real_scientific_trials"] == 0 and batch["qualification"] == "UNKNOWN",
            "INCOMPLETE_POPULATION")
    results = []
    for task in submitted:
        result = by_id[task["candidate"]]
        symbol, clock = task["cell"]
        require(result["source"]["instrument"] == symbol and result["source"]["timeframe"] == clock
                and result["disposition"] == "research_insufficient_evidence"
                and result["review"] == proposal["review"] and result["runner_calls"] == 1,
                "RESULT_SCOPE")
        variants = result["variants"]
        require(len({v["assignment"] for v in variants}) == 2 and
                all(v["metrics"]["fees"] > 0 and v["metrics"]["slippage"] > 0
                    and v["metrics"]["trade_count"] > 0 for v in variants), "COST_EVIDENCE")
        results.append(dict(cell=task["cell"], candidate=task["candidate"], population=result["population"],
                            feedback=result["content_sha256"], custody=result["custody"],
                            funding_exercised=any(v["metrics"]["funding"] != 0 for v in variants),
                            costs=[{k:v["metrics"][k] for k in ("fees","slippage","funding")} for v in variants]))
    assessment = seal(dict(schema="cpw_u04_evaluation_v1", evaluator="independent_native_reader",
                           attempts=[digest(a) for a in attempts], flows=[a["flow_id"] for a in attempts],
                           denominator=batch["counts"], missing=batch["missing"],
                           backlog=[dict(candidate=t["candidate"], cell=t["cell"], state=t["state"])
                                    for t in proposal["backlog"]],
                           request=proposal["content_sha256"], aggregate=batch["content_sha256"],
                           results=results, qualification="UNKNOWN", real_scientific_trials=0,
                           edge="UNMEASURED", label_maturity="FIXTURE_ONLY", decision="ABSTAIN"))
    lesson = None
    if not previous:
        gaps = [r for r in results if r["cell"][1] == "1h" and not r["funding_exercised"]]
        require(len(gaps) == 1 and any(r["funding_exercised"] for r in results), "NO_SETTLEMENT_GAP")
        gap = gaps[0]
        lesson = seal(dict(schema="cpw_u04_lesson_v1", assessment=assessment["content_sha256"],
                           scope=gap["cell"], next_cell=[gap["cell"][0], "15m"],
                           reason="HOURLY_ZERO_NET_FUNDING", acceptance="TEST_ONLY",
                           expires=proposal["cutoff"]+10*DAY, supersedes=None))
    record = seal(dict(schema="cpw_u04_memory_v1", request=proposal["content_sha256"],
                       policy=proposal["policy"], cutoff=proposal["cutoff"], submitted=submitted,
                       inputs=proposal["inputs"], roles=proposal["roles"], source=proposal["source"],
                       assessment=assessment, lesson=lesson, previous=proposal["previous"],
                       not_authority=True))
    return batch, record


def retrieve(path, original, cutoff):
    """Only a reverified original record can authorize a follow-up fixture request."""
    entry = checked(local(path), "MEMORY_MISMATCH")
    require(entry == original and entry["not_authority"] is True, "MEMORY_MISMATCH")
    lesson = checked(entry["lesson"], "LESSON_BINDING")
    checked(entry["assessment"], "ASSESSMENT_BINDING")
    require(lesson["acceptance"] == "TEST_ONLY" and entry["cutoff"] < cutoff < lesson["expires"]
            and lesson["assessment"] == entry["assessment"]["content_sha256"], "LESSON_WINDOW")
    return entry


def observe(records, cutoff, comparison):
    """U06 receives a review queue with no registry, promotion or allocation rights."""
    require(len(records) == 2 and records[1]["previous"] == records[0]["content_sha256"]
            and records[1]["cutoff"] <= cutoff < records[0]["lesson"]["expires"], "QUEUE_WINDOW")
    checked(comparison, "BENCHMARK_MISMATCH")
    require(comparison["input"] == records[0]["request"]
            and comparison["evaluation"] == records[0]["assessment"]["content_sha256"], "BENCHMARK_BINDING")
    return seal(dict(schema="cpw_u04_queue_v1", mode="TEST_ONLY", not_authority=True,
                     status="ADVISORY_ONLY", expires=records[0]["lesson"]["expires"],
                     benchmark=comparison["content_sha256"],
                     disposition="REVIEW_QUEUE_ONLY", qualification="UNKNOWN", real_scientific_trials=0,
                     requests=[r["request"] for r in records], feedback=[r["assessment"] for r in records],
                     lesson=records[0]["lesson"], required_rights="FIXTURE_REVIEW",
                     cells=sum(len(r["submitted"]) for r in records),
                     variants=sum(len(t["costs"]) for r in records for t in r["assessment"]["results"])))


def score_offline(samples):
    """Actual Inspect AI solver/scorer, with a closed fixture corpus and no model client."""
    from inspect_ai.model import ModelName, ModelOutput
    from inspect_ai.scorer import CORRECT, Target, match
    from inspect_ai.solver import TaskState, solver

    require(importlib.metadata.version("inspect-ai") == "0.3.298", "INSPECT_PIN")

    @solver
    def closed_solver():
        async def solve(state, generate):
            state.output = ModelOutput.from_content("fixture/u04", state.metadata["decision"])
            return state
        return solve

    async def compare():
        results = []
        score = match(location="exact", ignore_case=False)
        solve = closed_solver()
        for sample in samples:
            for arm in ("incumbent", "roles"):
                target = Target(sample["target"])
                state = TaskState(model=ModelName("fixture/u04"), sample_id=sample["id"], epoch=1,
                                  input=sample["id"], messages=[], target=target,
                                  metadata={"decision": sample[arm]})
                state = await solve(state, None)
                result = await score(state, target)
                correct = result.value == CORRECT
                require(correct == (sample[arm] == sample["target"]), "SCORER_DISAGREEMENT")
                results.append(dict(task=sample["id"], arm=arm, value=result.value, correct=correct))
        return results

    # Windows initializes the event loop with a private socket pair. Install the
    # offline guard after that local initialization, before any solver runs.
    import socket
    from unittest.mock import patch

    def deny(*args, **kwargs):
        raise PermissionError("OFFLINE_ONLY")

    with asyncio.Runner() as loop:
        with patch.object(socket.socket, "connect", deny), patch.object(socket.socket, "connect_ex", deny), \
                patch.object(socket, "getaddrinfo", deny):
            return loop.run(compare())


def benchmark(cohort, proposal, record, proofs, verified):
    """Evaluate the same bounded task inputs with and without the specialist gate."""
    from copy import deepcopy
    from tools.research_advisory import a1_consumer, edgepath_quantitative_review as quantitative
    from tools.research_factory.evidence import EvidenceBlocked, verify_m1_fixture_population
    from tools.research_autonomy.handoff import validate_handoff
    from tools.research_autonomy.contract_builder import contract_from_payload
    from tools.research_autonomy.historical_source_gate import Refused
    from tools.research_runner.run_offline_sweep import OfflineSweepError

    task = proposal["submitted"][0]
    symbol, clock = task["cell"]
    root = cohort.output.parent
    snapshot = local(root / "snapshots" / symbol / "snapshot.json")
    graph_proof = local(root / "run" / symbol / "graph.json", 512_000)
    packet = local(root / "run" / symbol / "advisory.json")
    veto = deepcopy(graph_proof)
    veto["state"]["investment_debate_state"]["bear_history"] += " VETO"
    veto_packet = graph.packet(snapshot, veto, graph.profile_identity(cohort.seat),
                               packet["repo_sha"], packet["latency_seconds"])
    source = next(x for x in local(cohort.source) if x["symbol"] == symbol)
    withdrawal = seal(dict({k:v for k,v in source.items() if k != "content_sha256"},
                           version=2, status="WITHDRAWN", first_seen=proposal["cutoff"]))
    withdrawn = [*local(cohort.source), withdrawal]
    write_json(root / "withdrawn.json", withdrawn)
    from dataclasses import replace
    # The actual shortlist must change when the first selected market is withdrawn.
    alternate = plan(replace(cohort, source=root/"withdrawn.json"), verified, digest(withdrawn))
    require(all(t["cell"][0] != symbol for t in alternate["submitted"]), "WITHDRAWAL_IGNORED")
    batch = local(cohort.inputs[0].batch, 4_000_000)
    row, label = batch["cells"][0], batch["labels"][0]
    missing = dict(label, state="PENDING", reason="NEXT_BAR_NOT_CLOSED", outcome=None)
    proof = proofs[0]
    contract = contract_from_payload(validate_handoff(proof["handoff"]).frozen_contract.model_dump(mode="json"))
    result = proof["result"]
    forged = deepcopy(result["fixture_observation"])
    forged["population"]["variant_result_rows"][0]["metrics"]["fees"] = -1
    cases = [
        ("source", source, "REVIEW"), ("hypothesis", task, "REVIEW"),
        ("falsifier", task["falsifier"], "REVIEW"), ("evidence", record["assessment"], "HOLD"),
        ("withdrawal", withdrawn, "HOLD"), ("veto", veto_packet, "HOLD"),
        ("forged_cost", forged["population"], "HOLD"), ("missing_label", missing, "HOLD"),
    ]
    samples = []
    for name, evidence, target in cases:
        sample = dict(id=name, target=target, input=digest(evidence), tokens=None, calls=0, errors=0)
        for arm in ("incumbent", "roles"):
            start = time.perf_counter_ns()
            reasons = []
            if name in ("source", "withdrawal"):
                path = root / "withdrawn.json" if name == "withdrawal" else cohort.source
                anchor = digest(withdrawn) if name == "withdrawal" else proposal["source"]
                if symbol not in source_broker(path, anchor, proposal["cutoff"])[0]:
                    reasons.append("SOURCE_REFUSED")
            elif name == "hypothesis":
                if task["graph"] != quantitative.c.POLICY["features"] or task["state"] != "ELIGIBLE":
                    reasons.append("UNSUPPORTED")
            elif name == "falsifier":
                if not task["falsifier"] or not task["hypothesis"]:
                    reasons.append("MISSING_HYPOTHESIS")
            elif name == "evidence":
                if record["assessment"]["decision"] == "ABSTAIN":
                    reasons.append("INSUFFICIENT_EVIDENCE")
            elif name == "forged_cost":
                try:
                    verify_m1_fixture_population(proof["reader"], contract, result["prepared"], forged)
                except (EvidenceBlocked, Refused, OfflineSweepError):
                    reasons.append("POPULATION_REFUSED")
            elif name == "missing_label":
                check = quantitative.observation(row, missing, verified.sources, cohort.request["start_ms"], "train")
                if "target" not in check:
                    reasons.append("TARGET_UNAVAILABLE")
            if arm == "roles":
                advisory = a1_consumer.consume(veto_packet if name == "veto" else packet, snapshot,
                                               repo_sha=cohort.request["repo_sha"], admitted=POLICY["universe"],
                                               clock=snapshot["as_of"])
                if not admissible(advisory):
                    reasons.append(advisory["reason"])
            sample[arm] = "HOLD" if reasons else "REVIEW"
            sample[arm+"_reasons"] = reasons
            sample[arm+"_ns"] = time.perf_counter_ns()-start
        samples.append(sample)
    require(samples[5]["roles_reasons"] == ["CRITIC_HOLD"] and samples[6]["roles"] == "HOLD"
            and samples[7]["incumbent"] == "HOLD", "ADVERSARIAL_CONTROLS")
    command, site = graph.pinned_child(cohort.seat, "inspect")
    home = cohort.output.parent
    env = {k:os.environ[k] for k in ("SystemRoot","WINDIR","PATH") if k in os.environ}
    env.update(USERPROFILE=str(home), HOME=str(home), APPDATA=str(home), LOCALAPPDATA=str(home),
               TEMP=str(home), TMP=str(home), INSPECT_EVAL_DISPLAY="none")
    code = ("import sys, json;sys.path[:0]=sys.argv[1:3];"
            "from tools.research_advisory.edgepath_lab_reader import score_offline;"
            "print(json.dumps(score_offline(json.load(sys.stdin))))")
    run = subprocess.run([*command, "-c", code, str(Path(__file__).resolve().parents[2]), str(site)],
                         input=encoded(samples), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         cwd=home, env=env, timeout=60)
    require(run.returncode == 0 and len(run.stdout) <= 8192, "INSPECT_FAILED")
    scores = json.loads(run.stdout)
    require(all(s["correct"] == (x[s["arm"]] == x["target"])
                for x in samples for s in scores if s["task"] == x["id"]), "SCORE_MISMATCH")
    require(len(scores) == 2*len(samples), "SCORE_COUNT")
    return seal(dict(schema="cpw_u04_benchmark_v1", input=proposal["content_sha256"],
                     evaluation=record["assessment"]["content_sha256"], samples=samples, scores=scores,
                     withdrawal_shortlist=alternate,
                     scorer="inspect-ai 0.3.298 match exact", origin=graph.FIXTURE, provider_calls=0))
