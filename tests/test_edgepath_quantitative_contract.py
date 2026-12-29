"""Generated U02 wire facts only. Never use an existing research source."""
import pytest

from tests.test_edgepath_observation_capture import Tape, listed, bars, T, H8, HOUR
from tests.test_market_observation_review import cell
from tools.hermes.a1_shadow.contracts import encoded, Rejected
from tools.research_advisory import edgepath_quantitative_contract as c
from tools.research_advisory import edgepath_quantitative_review as review

START = T
END = START + 6 * 24 * HOUR
SYMBOLS = ("BTCUSDT", "ETHUSDT")


def generated(root, *, late=False, start=START, advisory=None):
    end = start + 6 * 24 * HOUR
    tape = Tape(start, end + 10_000)
    markets = [listed(s) for s in (*SYMBOLS, "SOLUSDT")]
    markets += [listed("XRPUSDT", status="TRADING_HALT"), listed("BTCUSDC", quoteAsset="USDC", marginAsset="USDC")]
    for day in range(7):
        tape.listing(markets, start + day*24*HOUR + 10)
    hourly = {}
    for j, symbol in enumerate(SYMBOLS):
        events = [{"symbol": symbol, "fundingTime": ts, "fundingRate": str((1+j+i%5)/10000),
                   "markPrice": "101.50"} for i,ts in enumerate(range(start, end, H8))]
        for event in events:
            ts = event["fundingTime"]
            tape.add("funding", [event], ts+20, symbol, interval="8h", window=(ts,ts+H8-1),
                     limit=1000, send=ts+20)
        tape.add("funding", events, end+2000, symbol, interval="8h", window=(start,end-1),
                 limit=1000, send=end+2000)
        for clock, step in c.CLOCKS.items():
            rows = bars(step, start, end, base=100+10*j)
            for i, row in enumerate(rows):
                low = 100 + 10*j + (i*3 + i//8 + j*i) % 17
                row[1:5] = [str(low+1), str(low+3), str(low), str(low+2)]
                if late and i == 8:
                    continue
                tape.klines(symbol, clock, row[0], row[0]+step, row[0]+step+1100, rows=[row])
            tape.klines(symbol, clock, start, end, end+2000, rows=rows)
            if clock == "1h":
                hourly[symbol] = (rows[:24], events[:4])
    tape.frames.sort(key=lambda x:x[0]["receive_ms"])
    capture = tape.seal(root/"capture")
    a1 = advisory(root, start + 24*HOUR + 2000, hourly, markets) if advisory else None
    anchor = c.read(a1[1])["content_sha256"] if a1 else None
    batches, inputs = [], []
    from tools.research_advisory import market_observation_review as obs

    def add(cells, label, coverage=()):
        n = len(inputs)
        request, batch = root/f"req{n}.json", root/f"batch{n}.json"
        request.write_bytes(encoded(dict(schema=obs.REQUEST, request_id=f"r{n}", cells=cells,
            capture_sha256=capture["content_sha256"], a1_observations_sha256=anchor, label_as_of_ms=label,
            coverage=list(coverage))))
        result = obs.observe(request, root/"capture", a1)
        batch.write_bytes(encoded(result))
        inputs.append(c.Inputs(request, root/"capture", batch, a1))
        batches.append(result)

    for clock, step in c.CLOCKS.items():
        for a,b in ((0,32),(32,52),(52,64)):
            delay = 2000 if advisory else 1200
            add([cell(s, clock, start+(i+2)*step+delay) for s in SYMBOLS for i in range(a,b)],
                start+(b+3)*step+delay)
    add([cell(s, "1h", end+3000) for s in ("SOLUSDT","XRPUSDT","BTCUSDC","MISSINGUSDT")],
        end+4000, [dict(symbol=s,start_ms=start,end_ms=end) for s in SYMBOLS])
    return c.request_for(batches, start, end), inputs


def test_replay(tmp_path):
    request, inputs = generated(tmp_path)
    ledger, packets, targets, sources = review.assemble(request, inputs)
    assert len(ledger) == 260 and len(sources) == 4 and len(targets) == 64
    assert set(packets) == set(c.CLOCKS)
    for packet in packets.values():
        c.check_packet(packet)
        assert all(("target" in row) == (row["fold"] == "train") for row in packet["rows"])
    assert all(x["trade"] == "NOT_GRANTED" for x in ledger)
    assert all(x["source_rights"] == "NOT_GRANTED" for x in ledger)
    assert all(x["label_cutoff"] < x["key"][-1]+70*HOUR for x in ledger)
    assert len({row["id"] for p in packets.values() for row in p["rows"]}) == 224
    from tools.research_advisory import edgepath_quantitative_native as native
    from tools.research_runner import run_offline_sweep as runner
    from tools.research_autonomy.m1_source import M1Source
    from tools.research_factory.mapper import file_hash
    import test_m1_native_fixture as fixture
    for (symbol,clock), data in sources.items():
        root = tmp_path / (symbol+clock)
        fixture._metadata(root, symbol, clock)
        objects = fixture._objects(root, symbol, clock, fixture_rows=data)
        hashes = native.source_hashes(review.Review({},sources), symbol, clock)
        assert hashes == tuple(x["sha256"] for x in objects)
        window = dict(start_ms=START,end_ms=END)
        source = M1Source.model_validate(dict(schema_version=c.POLICY["native"], classification="TEST_ONLY",
            instrument=symbol,timeframe=clock,venue="Binance USDT-M",market_type="perpetual",
            quote_and_margin_asset="USDT",epoch_id="TEST-EPOCH-"+symbol,epoch_window=window,effective_window=window,
            ohlcv_sha256=hashes[0], funding_sha256=hashes[1], funding_source="TEST_ONLY_SYNTHETIC_8H",
            variant_manifest_sha256=file_hash(root / fixture.VM),
            sweep_plan_id=(root / fixture.SWEEP).name.split(".")[0],sweep_plan_sha256=file_hash(root / fixture.SWEEP),
            costs=dict(qualification="TEST_ONLY",fee_bps_taker=5.0,fee_bps_maker=2.0,
                       slippage_bps=3.0,funding_notional="entry_price")))
        decoded = runner._m1_fixture_execution_input(source,[(root/x["repo_path"]).read_bytes() for x in objects])
        assert len(decoded.ohlcv) == len(data[0])
        assert len(decoded.funding) == len(data[1])
    assert next(x for x in ledger if x["key"][0]=="SOLUSDT")["reason"] == "NO_EXACT_NATIVE_COVERAGE"
    from copy import deepcopy
    batches = [c.read(x.batch) for x in inputs]
    repeated = deepcopy(batches[0]["cells"][0])
    repeated["contract_epoch"] += 1
    batches[0]["cells"].append(repeated)
    with pytest.raises(Rejected, match="OVERLAPPING_GRID"):
        c.validate_request(c.request_for(batches, START, END), batches)
    row, label = batches[0]["cells"][0], batches[0]["labels"][0]
    for field, value, reason in (("timeframe", "4h", "UNSUPPORTED_NATIVE_CLOCK"),
                                 ("native_m1_schedule", "UNSUPPORTED", "FEATURE_OR_SETTLEMENT_UNAVAILABLE")):
        assert review.observation(dict(row, **{field: value}), label, sources, START, "train")["reason"] == reason
    future = deepcopy(row)
    future["features"]["bar_return"]["received_ms"] = row["as_of_ms"] + 1
    with pytest.raises(Rejected, match="FUTURE_FEATURE"):
        review.observation(future, label, sources, START, "train")
    future = deepcopy(label)
    future["outcome"]["received_ms"] = label["as_of_ms"] + 1
    with pytest.raises(Rejected, match="LABEL_MISMATCH"):
        review.observation(row, future, sources, START, "train")
    assert "target" not in review.observation(row, future, sources, START, "infer")
    request["grid"][0][1] += 1
    with pytest.raises(Rejected, match="REQUEST_BINDING"):
        c.validate_request(request, [c.read(x.batch) for x in inputs])


def test_tamper(tmp_path):
    tape = Tape().listing([listed("BTCUSDT")], T-1000)
    from tests.test_market_observation_review import Case
    case = Case(tmp_path, tape, [cell()], label=T+HOUR)
    batch = tmp_path / "batch.json"
    batch.write_bytes(encoded(case.run())+b" ")
    inputs = [c.Inputs(tmp_path/"request.json", tmp_path/"capture", batch)]
    with pytest.raises(Rejected, match="BATCH_MISMATCH"):
        review.assemble({}, inputs)


def test_worker_failure_keeps_all_attempts(tmp_path, monkeypatch):
    from copy import deepcopy
    from tools.hermes.a1_shadow.contracts import digest
    request, inputs = generated(tmp_path)
    def fail(*args):
        raise Rejected("WORKER_DISABLED")
    monkeypatch.setattr(review, "run_worker", fail)
    result = review.review(request, inputs, tmp_path).report
    assert result["counts"]["states"]["Rejected"] == 8
    assert result["counts"]["native_pending"] == 0 and len(result["trials"]) == 16
    changed = deepcopy(result)
    changed["trials"][0]["state"] = "SELECTED"
    changed.pop("content_sha256")
    changed["content_sha256"] = digest(changed)
    output = tmp_path / "forged.json"
    output.write_bytes(encoded(changed))
    with pytest.raises(Rejected, match="REVIEW_MISMATCH"):
        review.load_verified(request, inputs, tmp_path, output)
