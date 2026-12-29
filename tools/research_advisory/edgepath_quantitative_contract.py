"""Closed U03 fixture contracts. All clocks are UTC milliseconds."""
from dataclasses import dataclass
from hashlib import sha256
import math
from pathlib import Path
import re

from tools.hermes.a1_shadow.contracts import closed, digest, encoded, require
from tools.data_ingestion.edgepath_observation_contract import safe_path, read_plain
from tools.data_ingestion.edgepath_observation_capture import strict_json

LOCK = Path(__file__).with_name("edgepath_quantitative_worker.lock.json")
CLOCKS = {"15m": 900_000, "1h": 3_600_000}
H8 = 28_800_000
POLICY = {
    "seed": 17, "fold": "32 train, 4 purge, 16 validation, 4 embargo, 8 inference",
    "features": ["bar_return", "funding_realized_rate"],
    "target": "next fully opened bar close / last known close - 1",
    "model": "ridge alpha=0.01", "selection": "lower validation MSE, baseline on tie, reject abs IC >= .99",
    "budget": {"attempts": 2, "native_variants": 2, "seconds": 90, "memory_bytes": 1_610_612_736},
    "native": "cpw_m1_fixture_source_v1", "mode": "TEST_ONLY",
    "mapping": {"center": [50, 100], "trend": 100, "volatility": [30, 50], "minimum_bars": 120},
}


@dataclass(frozen=True)
class Inputs:
    request: Path
    capture: Path
    batch: Path
    a1: tuple[Path, Path] | None = None


def read(path):
    raw = read_plain(safe_path(path), 4_000_000)
    value = strict_json(raw)
    require(encoded(value) == raw, "NONCANONICAL_JSON")
    return value


def anchor(batch):
    return dict(request=batch["request_sha256"], capture=batch["capture"]["content_sha256"],
                batch=batch["content_sha256"], a1=batch["a1"]["observations_sha256"])


def key(cell):
    return [cell[k] for k in ("symbol", "contract_epoch", "timeframe", "as_of_ms")]


def request_for(batches, start, end):
    """Freeze the explicit grid and original anchors before evaluating anything."""
    code = {name: sha256(Path(__file__).with_name("edgepath_quantitative_" + name + ".py").read_bytes()).hexdigest()
            for name in ("contract", "review", "worker", "native")}
    consumer = Path(__file__).parents[1] / "prefect_integration/edgepath_quantitative_consumer.py"
    code["consumer"] = sha256(consumer.read_bytes()).hexdigest()
    return dict(schema="cpw_u03_quantitative_request_v1", repo_sha=batches[0]["validator"]["repo_sha"], code=code,
                lock=sha256(LOCK.read_bytes()).hexdigest(), policy=POLICY, start_ms=start, end_ms=end,
                inputs=[anchor(b) for b in batches], grid=sorted(key(c) for b in batches for c in b["cells"]),
                label_cutoffs=[b["labels"][0]["as_of_ms"] for b in batches])


def validate_request(request, batches):
    closed(request, "schema repo_sha code lock policy start_ms end_ms inputs grid label_cutoffs")
    start, end = request["start_ms"], request["end_ms"]
    require(type(start) is type(end) is int and 0 < start < end and start % H8 == end % H8 == 0
            and end - start <= 6 * 86_400_000, "WINDOW")
    require(1 <= len(batches) <= 32, "BATCH_COUNT")
    require(encoded(request) == encoded(request_for(batches, start, end)), "REQUEST_BINDING")
    require(len({(s, clock, cutoff) for s, _, clock, cutoff in request["grid"]}) ==
            len(request["grid"]), "OVERLAPPING_GRID")
    require(all(b["validator"]["repo_sha"] == request["repo_sha"] == b["capture_producer"]["repo_sha"] and
                b["capture"]["mode"] == "CONTROLLED_FIXTURE" and
                b["capture"]["content_sha256"] == batches[0]["capture"]["content_sha256"]
                for b in batches), "SOURCE_OR_MODE")


def finite(value):
    require(type(value) in (int, float) and math.isfinite(value) and abs(value) <= 1e6, "BAD_NUMERIC")
    return value


def check_packet(packet):
    closed(packet, "schema clock rows")
    require(packet["schema"] == "cpw_u03_numeric_v1" and packet["clock"] in CLOCKS, "PACKET")
    rows = packet["rows"]
    require(isinstance(rows, list) and 112 <= len(rows) <= 448 and len(rows) % 56 == 0, "SAMPLE_COUNT")
    ids, series = set(), {}
    for row in rows:
        closed(row, "id market time fold features" + (" target" if row.get("fold") == "train" else ""))
        require(re.fullmatch("[a-f0-9]{64}", row["id"]) and row["id"] not in ids, "ROW_ID")
        ids.add(row["id"])
        require(re.fullmatch("[a-f0-9]{64}", row["market"]) and type(row["time"]) is int, "ROW_KEY")
        require(type(row["features"]) is list and len(row["features"]) == 2, "FEATURE_SHAPE")
        for value in row["features"]:
            finite(value)
        require(row["id"] == digest({k:v for k,v in row.items() if k not in ("id","target")}), "ROW_BINDING")
        if "target" in row:
            finite(row["target"])
        series.setdefault(row["market"], []).append(row)
    require(rows == sorted(rows, key=lambda r: (r["time"], r["market"])), "ROW_ORDER")
    require(len(series) >= 2, "CROSS_SECTION")
    step = CLOCKS[packet["clock"]]
    times = None
    for group in series.values():
        require([r["fold"] for r in group] == ["train"] * 32 + ["valid"] * 16 + ["infer"] * 8, "FOLDS")
        clocks = [r["time"] for r in group]
        require(times is None or clocks == times, "CROSS_SECTION")
        times = clocks
        require(all(b - a == step * (5 if i in (32, 48) else 1)
                    for i, (a, b) in enumerate(zip(times, times[1:]), 1)), "PURGE_OR_CADENCE")
    return digest(packet)
