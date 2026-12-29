"""Manual read-only U03 review of original controlled U02 captures."""
import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal, localcontext
import hashlib
import statistics
import math
import os
from pathlib import Path
import subprocess

from tools.data_ingestion import edgepath_observation_capture as sealed
from tools.data_ingestion.edgepath_observation_contract import safe_path, new_output, MATH
from tools.hermes.a1_shadow.contracts import closed, digest, encoded, require, write_json
from . import market_observation_review as obs
from . import edgepath_quantitative_contract as c


@dataclass(frozen=True)
class Review:
    report: dict
    sources: dict


def originals(inputs, batches, request):
    """Compare complete native windows and every overlapping causal bar against raw replay."""
    capture, root = sealed.open_capture(inputs[0].capture, batches[0]["capture"]["content_sha256"])
    require(capture["bytes"] <= 16_000_000 and capture["frames"] <= 4000, "CAPTURE_BUDGET")
    exchange = obs.SealedExchange()
    for _, env, message, verdict, sha, raw in sealed.replay(capture, root):
        if verdict == sealed.ACCEPTED and env["channel"] in ("klines", "funding"):
            exchange.add(env, message, raw, sha)
    start, end = request["start_ms"], request["end_ms"]
    out = {}
    for batch in batches:
        for item in batch["native_m1_coverage"]:
            symbol = item["symbol"]
            require((item["start_ms"], item["end_ms"]) == (start, end), "COVERAGE_WINDOW")
            if item["state"] != "COVERED":
                continue
            query = dict(symbol=symbol, startTime=start, endTime=end - 1)
            exchange.used = []
            funding = exchange.fapiPublicGetFundingRate(dict(query, limit=1000))
            if any(x["fundingTime"] != ts or not x.get("markPrice")
                   for x, ts in zip(funding, range(start, end, c.H8), strict=True)):
                continue
            for clock, step in c.CLOCKS.items():
                bars = exchange.fapiPublicGetKlines(dict(query, interval=clock, limit=(end-start)//step))
                out[symbol, clock] = (bars, funding)
            require(sorted(set(exchange.used)) == item["source_sha256"], "COVERAGE_SOURCES")
    return out


def observation(row, label, sources, start, fold):
    symbol, epoch, clock, cutoff = c.key(row)
    result = dict(key=c.key(row), observation=row["observation_id"], label=digest(label),
                  label_state=label["state"], label_cutoff=label["as_of_ms"],
                  availability=row["disposition"], schedule=row["native_m1_schedule"],
                  source_rights="NOT_GRANTED", coverage="COVERED" if (symbol,clock) in sources else "UNAVAILABLE",
                  listing=row["listing_sha256"], contract=row["contract"], a1=row["a1"]["decision"],
                  rights=row["rights_state"], admission="UNKNOWN", trade="NOT_GRANTED",
                  fold=fold, reason=row["reason"], feature_version=row["feature_version"])
    if not row["features"]:
        return result
    if clock not in c.CLOCKS:
        return dict(result, reason="UNSUPPORTED_NATIVE_CLOCK")
    if (symbol, clock) not in sources:
        return dict(result, reason="NO_EXACT_NATIVE_COVERAGE")
    features = row["features"]
    names = (*c.POLICY["features"], "funding_settlement_mark")
    result["features"] = {name: features[name] for name in names}
    if row["native_m1_schedule"] != "SUPPORTED" or any(features[n]["state"] != "KNOWN" for n in names):
        return dict(result, reason="FEATURE_OR_SETTLEMENT_UNAVAILABLE")
    if label["state"] != "KNOWN" and fold in ("train", "valid"):
        return dict(result, reason=label["reason"])
    step = c.CLOCKS[clock]
    bars, events = sources[symbol, clock]
    index = (cutoff - start) // step - 1
    if not 1 <= index < len(bars):
        return dict(result, reason="LOOKBACK_OUTSIDE_WINDOW")
    ret, rate, mark = (features[n] for n in names)
    require(all(x["event_ms"] <= x["received_ms"] <= cutoff for x in (ret, rate, mark)), "FUTURE_FEATURE")
    require([x["unit"] for x in (ret, rate, mark)] ==
            ["FRACTION_CLOSE_TO_CLOSE", "FRACTION_PER_SETTLEMENT", "USDT"], "FEATURE_UNIT")
    event = events[(cutoff-start)//c.H8]
    require(rate["event_ms"] == event["fundingTime"] and Decimal(rate["value"]) == Decimal(event["fundingRate"])
            and Decimal(mark["value"]) == Decimal(event["markPrice"]), "FUNDING_MISMATCH")
    with localcontext(MATH):
        last, previous = (Decimal(bars[i][4]) for i in (index, index-1))
        require(ret["event_ms"] == bars[index][6] and last > 0 and previous > 0
                and obs.ratio(last-previous, previous) == ret["value"], "BAR_MISMATCH")
        if fold in ("train", "valid"):
            fact = label["outcome"]
            nxt = (cutoff-start+step-1)//step
            require(nxt < len(bars) and fact["open_ms"] == bars[nxt][0]
                    and Decimal(fact["close"]) == Decimal(bars[nxt][4])
                    and bars[nxt][6] < fact["received_ms"] <= label["as_of_ms"], "LABEL_MISMATCH")
            result.update(target=c.finite(float(Decimal(fact["close"])/last-1)), mature=label["as_of_ms"])
    return dict(result, reason=None, values=[float(ret["value"]), float(rate["value"])])


def assemble(request, inputs):
    require(1 <= len(inputs) <= 32, "BATCH_COUNT")
    for item in inputs:
        for path in (item.request, item.capture, item.batch, *(item.a1 or ())):
            safe_path(path)
    batches = [obs.load_verified(i.request, i.capture, i.batch, i.a1) for i in inputs]
    c.validate_request(request, batches)
    sources = originals(inputs, batches, request)
    start, end = request["start_ms"], request["end_ms"]
    groups = defaultdict(list)
    for batch in batches:
        for row, label in zip(batch["cells"], batch["labels"], strict=True):
            require(label["observation_id"] == row["observation_id"], "LABEL_ID")
            groups[tuple(c.key(row)[:3])].append((row, label))
    ledger, numeric, targets = [], defaultdict(list), {}
    for (symbol, epoch, clock), pairs in sorted(groups.items()):
        pairs.sort(key=lambda x: x[0]["as_of_ms"])
        times = [r["as_of_ms"] for r, _ in pairs]
        valid = (clock in c.CLOCKS and len(pairs) == 64 and start <= times[0] and times[-1] < end
                 and all(b-a == c.CLOCKS[clock] for a,b in zip(times,times[1:])))
        folds = ["train"]*32 + ["purge"]*4 + ["valid"]*16 + ["embargo"]*4 + ["infer"]*8
        rows = [observation(r, l, sources, start, folds[i] if valid else "refused")
                for i, (r, l) in enumerate(pairs)]
        ledger.extend(rows)
        reason = next((x["reason"] for x in rows if x["reason"]), None)
        if not valid or reason:
            for x in rows:
                x["blocked"] = reason or "GRID_OR_CLOCK"
            continue
        listing = obs.eligibility(inputs[0].capture, batches[0]["capture"]["content_sha256"], times[0])
        require(listing["content_sha256"] == rows[0]["listing"] and any(
            e["symbol"] == symbol and e["contract_epoch"] == epoch and e["state"] == obs.ELIGIBLE
            for e in listing["entries"]), "LISTING_BINDING")
        coverage = next(item for batch in batches for item in batch["native_m1_coverage"]
                        if item["symbol"] == symbol and item["state"] == "COVERED")
        latest = obs.eligibility(inputs[0].capture, batches[0]["capture"]["content_sha256"], coverage["as_of_ms"])
        entry = next(e for e in latest["entries"] if e["symbol"] == symbol)
        require(entry["state"] == obs.ELIGIBLE and entry["contract_epoch"] == epoch and
                all(x["contract"]["first_seen_ms"] <= times[0] and
                    x["contract"]["since_frame"] == entry["since_frame"] and
                    x["contract"]["contract_identity"] == entry["contract_identity"] for x in rows),
                "CONTRACT_CHANGED")
        for i, x in enumerate(rows):
            if x["fold"] in ("purge", "embargo"):
                continue
            if x["fold"] in ("train", "valid"):
                require(x["mature"] < times[36 if i < 32 else 56], "LABEL_LEAKAGE")
            feature = dict(market=digest([symbol, epoch, entry["contract_identity"]]), time=times[i],
                           fold=x["fold"], features=x["values"])
            feature["id"] = digest(feature)
            if x["fold"] == "train":
                feature["target"] = x["target"]
            elif x["fold"] == "valid":
                targets[feature["id"]] = x["target"]
            x["id"] = feature["id"]
            numeric[clock].append(feature)
    packets = {clock: dict(schema="cpw_u03_numeric_v1", clock=clock,
                           rows=sorted(rows, key=lambda r: (r["time"], r["market"])))
               for clock, rows in numeric.items()}
    return ledger, packets, targets, sources


def score(packet, result, targets):
    identity = c.check_packet(packet)
    closed(result, "schema packet ic ids models")
    predicted = [r for r in packet["rows"] if r["fold"] != "train"]
    require(result["schema"] == "cpw_u03_worker_result_v1" and result["packet"] == identity
            and result["ids"] == [r["id"] for r in predicted], "RESULT_BINDING")
    train = [r["features"] for r in packet["rows"] if r["fold"] == "train"]
    x, y = zip(*train)
    require(abs(c.finite(result["ic"]) - statistics.correlation(x,y)) < 1e-10, "IC_MISMATCH")
    require(len(result["models"]) == 2, "MODEL_COUNT")
    errors = []
    for n, model in enumerate(result["models"], 1):
        closed(model, "coefficients intercept predictions")
        coef = model["coefficients"]
        require(len(coef) == n and len(model["predictions"]) == len(predicted), "MODEL_SHAPE")
        require(c.finite(model["intercept"]) == 0, "INTERCEPT")
        # Check ridge normal equations independently on training rows.
        training = [r for r in packet["rows"] if r["fold"] == "train"]
        for j, value in enumerate(coef):
            gradient = math.fsum(r["features"][j] * (sum(k*v for k,v in zip(coef,r["features"]))
                              - r["target"]) for r in training) + .01 * value
            require(abs(gradient) < 1e-10, "COEFFICIENT_MISMATCH")
        loss = []
        for row, value in zip(predicted, model["predictions"], strict=True):
            expected = c.finite(model["intercept"]) + sum(c.finite(k)*v for k,v in zip(coef,row["features"]))
            require(abs(c.finite(value) - expected) < 1e-10, "PREDICTION_MISMATCH")
            if row["fold"] == "valid":
                loss.append((targets[row["id"]] - value)**2)
        errors.append(math.fsum(loss)/len(loss))
    winner = int(abs(result["ic"]) < .99 and errors[1] < errors[0])
    return dict(mse=errors, selected=winner, redundant=abs(result["ic"]) >= .99)


def run_worker(packet, runtime):
    """One disposable child. A Windows job bounds commitment, CPU and process count."""
    import ctypes as ct
    from ctypes import wintypes as wt
    from . import edgepath_quantitative_worker as worker

    c.check_packet(packet)
    root = safe_path(runtime)
    script = root / Path(worker.__file__).name
    import sys
    exe = safe_path(sys._base_executable)
    for path in (script, exe, root / c.LOCK.name):
        obs.u01.require_plain(obs.u01.lookup(path), "WORKER_PATH")
    require(script.read_bytes() == Path(worker.__file__).read_bytes() and
            (root / c.LOCK.name).read_bytes() == c.LOCK.read_bytes(), "WORKER_CODE")
    require(os.name == "nt" and ct.sizeof(ct.c_void_p) == 8, "PLATFORM")
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = wt.HANDLE
    job = kernel.CreateJobObjectW(None, None)
    require(job, "JOB_CREATION")
    # JOBOBJECT_EXTENDED_LIMIT_INFORMATION, Windows x64 ABI.
    limits = ct.create_string_buffer(144)
    import struct
    struct.pack_into("<q", limits, 0, 90 * 10_000_000)
    struct.pack_into("<I", limits, 16, 0x2000 | 0x100 | 0x8 | 0x2)
    struct.pack_into("<I", limits, 40, 1)
    struct.pack_into("<Q", limits, 112, c.POLICY["budget"]["memory_bytes"])
    env = dict(SystemRoot=os.environ["SystemRoot"], PATH=str(exe.parent), TEMP=str(root), TMP=str(root),
               USERPROFILE=str(root), APPDATA=str(root), LOCALAPPDATA=str(root),
               OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="1", OMP_NUM_THREADS="1",
               SETUPTOOLS_SCM_PRETEND_VERSION="0.9.7")
    try:
        require(kernel.SetInformationJobObject(wt.HANDLE(job), 9, limits, len(limits)), "JOB_LIMITS")
        cache = root / "unused-bytecode"
        require(not os.path.lexists(cache), "WORKER_CACHE")
        with subprocess.Popen([str(exe), "-I", "-S", "-B", "-X", f"pycache_prefix={cache}", str(script)],
                              cwd=root, env=env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
            try:
                require(kernel.AssignProcessToJobObject(wt.HANDLE(job), wt.HANDLE(int(child._handle))),
                        "JOB_ASSIGNMENT")
                raw, _ = child.communicate(encoded(packet), timeout=c.POLICY["budget"]["seconds"])
                require(child.returncode == 0 and len(raw) <= worker.CAP, "WORKER_REFUSED")
            except BaseException:
                child.kill()
                child.wait()
                raise
    finally:
        kernel.CloseHandle(wt.HANDLE(job))
    return sealed.strict_json(raw)


def review(request, inputs, runtime):
    ledger, packets, targets, sources = assemble(request, inputs)
    outcomes, trials = {}, []
    keys = sorted({tuple(row["key"][:3]) for row in ledger})
    for clock, packet in packets.items():
        try:
            result = run_worker(packet, runtime)
            decision = score(packet, result, targets)
            outcomes[clock] = dict(packet=digest(packet), result=result, decision=decision)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            outcomes[clock] = dict(packet=digest(packet), failure=type(exc).__name__)
    for key in keys:
        rows = [x for x in ledger if tuple(x["key"][:3]) == key]
        clock = key[2]
        outcome = outcomes.get(clock, {})
        for n, features in enumerate((["bar_return"], c.POLICY["features"])):
            candidate = dict(key=list(key), graph=features, parent="STRAT-SPEC-0003", lookback=2,
                             hypothesis="lagged return" if not n else "lagged return with realized funding",
                             falsifier="validation loss fails to improve", policy=c.POLICY,
                             source=digest(request), lineage=digest(rows), packet=outcome.get("packet"),
                             worker=digest(outcome) if outcome else None)
            reason = rows[0].get("blocked") or outcome.get("failure")
            if not reason and len(sources[key[0], clock][0]) < c.POLICY["mapping"]["minimum_bars"]:
                reason = "INSUFFICIENT_NATIVE_WARMUP"
            if not reason:
                decision = outcome["decision"]
                reason = ("REDUNDANT" if n and decision["redundant"] else
                          "SELECTED" if n == decision["selected"] else "NOT_SELECTED")
            attempted = bool(outcome and not rows[0].get("blocked"))
            disposition = (outcome.get("failure", "COMPUTED") if attempted else "BLOCKED")
            folds = {fold: dict(rows=sum(r["fold"] == fold for r in rows), attempted=attempted,
                                state=disposition) for fold in ("train", "valid", "infer")}
            trials.append(dict(id=digest(candidate), candidate=candidate, state=reason, center=(50,100)[n],
                               folds=folds, attempted=attempted,
                               native_state="PENDING_FIXTURE" if reason == "SELECTED" else "BLOCKED"))
    report = dict(schema="cpw_u03_quantitative_review_v1", request=digest(request), rows=ledger,
                  outcomes=outcomes, trials=trials, counts=dict(cells=len(ledger), candidates=len(trials),
                  states=dict(Counter(t["state"] for t in trials)), worker_batches=len(outcomes),
                  native_accepted=0, native_pending=sum(t["state"] == "SELECTED" for t in trials),
                  native_blocked=sum(t["state"] != "SELECTED" for t in trials)),
                  real_scientific_trials=0, qualification="UNKNOWN", not_authority=True)
    report["content_sha256"] = digest(report)
    return Review(report, sources)


def load_verified(request, inputs, runtime, output):
    claimed = c.read(output)
    require(isinstance(claimed, dict) and claimed.get("request") == digest(request)
            and claimed.get("content_sha256") == digest({k:v for k,v in claimed.items() if k != "content_sha256"}),
            "REVIEW_MISMATCH")
    rebuilt = review(request, inputs, runtime)
    require(encoded(claimed) == encoded(rebuilt.report), "REVIEW_MISMATCH")
    return rebuilt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", required=True)
    parser.add_argument("--input", nargs=3, action="append", required=True)
    parser.add_argument("--runtime", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    output = safe_path(args.output)
    inputs = [c.Inputs(*map(safe_path, group)) for group in args.input]
    request = c.read(args.request)
    if args.verify:
        result = load_verified(request, inputs, args.runtime, output)
    else:
        new_output(output)
        result = review(request, inputs, args.runtime)
        write_json(output, result.report)
    print(result.report["content_sha256"])
    return 2 if any("failure" in x for x in result.report["outcomes"].values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
