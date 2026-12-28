"""Wire parsing, order book continuity, sealing and replay. Every message is generated here; nothing is real."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import random
import shutil
import socket
from decimal import Decimal
from pathlib import Path

import pytest

from tools.data_ingestion import edgepath_observation_capture as cap
from tools.data_ingestion import edgepath_observation_contract as contract
from tools.data_ingestion import perp_public_data_adapter as adapter
from tools.hermes.a1_shadow.contracts import Rejected, digest, encoded
from tools.research_advisory import a1_batch_review as u01

pytestmark = pytest.mark.skipif(os.name != "nt", reason="only Windows fixed volumes are supported")

REPO = Path(__file__).parents[1]
M15, HOUR, H8, DAY = 900_000, 3_600_000, 28_800_000, 86_400_000
T = 1_794_787_200_000  # 2026-11-16T00:00:00Z
START = T - 2 * H8
EPOCH = 1_569_398_400_000
SOURCE = json.loads((REPO / "tests/fixtures/nautilus_native_portfolio/source.json").read_bytes())


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    attempts = []

    def denied(*args, **_kwargs):
        attempts.append(args)
        raise OSError("NETWORK_DENIED")

    for name in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, name, denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)
    yield attempts
    assert attempts == []


def listed(symbol, **changes):
    """One exchangeInfo row in the real response format, cloned from the repository's native fixture."""
    row = copy.deepcopy(next((r for r in SOURCE["symbols"] if r["symbol"] == symbol), SOURCE["symbols"][0]))
    row.update(symbol=symbol, pair=symbol, baseAsset=symbol[:-4], onboardDate=EPOCH)
    row.update(changes)
    return row


def bars(step, start, end, base=100, volume="10"):
    rows = []
    for i, opened in enumerate(range(start, end, step)):
        low = base + (opened // step) % 7
        rows.append([opened, f"{low}.5", f"{low + 2}.0", f"{low}.0", f"{low + 1}.0", volume, opened + step - 1,
                     "1000", 5, "5", "500", "0"])
    return rows


def rules_of(row):
    return {f["filterType"]: f for f in row["filters"]}


class Tape:
    """Ordered envelopes and original bytes, as an outside recorder would hand them over."""

    def __init__(self, start=START, end=T + 8 * HOUR):
        self.header = {"capture_id": "fixture", "mode": contract.FIXTURE, "rights_claim": None, "start_ms": start, "end_ms": end}
        self.frames, self.update = [], 100

    def add(self, channel, payload, at, symbol="BTCUSDT", *, interval=None, window=None, limit=None, session=None, send=None):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        start, end = window or (None, None)
        self.frames.append(({"channel": channel, "symbol": symbol, "interval": interval, "start_ms": start, "end_ms": end,
                             "limit": limit, "send_ms": send, "receive_ms": at, "session": session}, raw))
        return self

    def listing(self, rows, at):
        return self.add("exchange_info", {"timezone": "UTC", "serverTime": at - 5, "symbols": rows}, at, None)

    def klines(self, symbol, interval, start, end, at, channel="klines", rows=None, send=None):
        step = contract.STEPS[interval]
        rows = bars(step, start, end) if rows is None else rows
        return self.add(channel, rows, at, symbol, interval=interval, window=(start, end - 1), limit=(end - start) // step,
                        send=at if send is None else send)

    def funding(self, symbol, start, end, at, step=H8, schedule="8h", **changes):
        rows = [{"symbol": symbol, "fundingTime": t + 3, "fundingRate": "0.00010000", "markPrice": "101.50", **changes}
                for t in range(start, end, step)]
        return self.add("funding", rows, at, symbol, interval=schedule, window=(start, end - 1), limit=1000, send=at)

    def premium(self, symbol, at, mark="101.00", index="100.00", rate="0.00020000", **changes):
        return self.add("premium_index", {"symbol": symbol, "markPrice": mark, "indexPrice": index, "lastFundingRate": rate,
                                          "nextFundingTime": (at // H8 + 1) * H8, "interestRate": "0.0001",
                                          "estimatedSettlePrice": index, "time": at - 10, **changes}, at, symbol)

    def quote(self, symbol, at, bid="100.0", ask="100.1", session="s1", **changes):
        self.update += 1
        return self.add("book_ticker", {"e": "bookTicker", "u": self.update, "s": symbol, "b": bid, "B": "2", "a": ask, "A": "3",
                                        "T": at - 20, "E": at - 20, **changes}, at, symbol, session=session)

    def snapshot(self, symbol, at, last, bids=None, asks=None, session="s1", limit=1000, **changes):
        bids = [[f"{100 - i}.0", "1"] for i in range(6)] if bids is None else bids
        asks = [[f"{101 + i}.0", "2"] for i in range(6)] if asks is None else asks
        return self.add("depth_snapshot", {"lastUpdateId": last, "E": at - 20, "T": at - 21, "bids": bids, "asks": asks, **changes},
                        at, symbol, session=session, limit=limit)

    def delta(self, symbol, at, first, last, previous, bids=(), asks=(), session="s1", **changes):
        return self.add("depth_delta", {"e": "depthUpdate", "E": at - 20, "T": at - 21, "s": symbol, "U": first, "u": last,
                                        "pu": previous, "b": list(bids), "a": list(asks), **changes}, at, symbol, session=session)

    def complete(self, symbol, at, interval_start=START, only=("15m", "1h")):
        """Every supported feed for one market, all received by `at`."""
        for interval in only:
            end = at // contract.STEPS[interval] * contract.STEPS[interval]
            for channel in contract.KLINES:
                self.klines(symbol, interval, interval_start, end, at, channel)
        self.funding(symbol, interval_start, at // H8 * H8, at)
        self.premium(symbol, at).quote(symbol, at)
        return self.snapshot(symbol, at, 1000).delta(symbol, at, 995, 1005, 990, bids=[["100.0", "4"]])

    def write(self, folder):
        folder.mkdir(parents=True, exist_ok=True)
        rows = [{"envelope": e, "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()} for e, raw in self.frames]
        (folder / "frames.bin").write_bytes(b"".join(raw for _, raw in self.frames))
        (folder / "tape.json").write_bytes(encoded({"schema": contract.TAPE, **self.header, "frames": rows}))
        return folder / "tape.json"

    def seal(self, output):
        return cap.capture(self.header, iter(self.frames), output)


def replayed(path, sha256):
    return list(cap.replay(*cap.open_capture(path, sha256)))


def one(channel, payload, at=T, **kw):
    """Verdict and message for one frame."""
    t = Tape().add(channel, payload, at, **kw)
    e, raw = t.frames[0]
    contract.verify_envelope(e)
    return cap.parse_frame(e, raw)


# F01: native normalizers with an explicit instrument

SAMPLES = REPO / "tests/fixtures/data_ingestion/perp_public_data"


@pytest.mark.parametrize("key", sorted(adapter.INSTRUMENT_ENDPOINTS))
def test_instrument_binding_keeps_the_default_result_and_never_relabels(key):
    payload = adapter._load_sample(SAMPLES, key)
    default = adapter.normalize_sample(key, payload)
    assert adapter.normalize_for_instrument(key, payload, symbol="BTCUSDT") == default
    assert {r["symbol"] for r in default} == {"BTCUSDT"}
    if "klines" in key:  # Arrays carry no symbol, so the request's symbol is the only label.
        other = adapter.normalize_for_instrument(key, payload, symbol="ETHUSDT")
        assert {r["symbol"] for r in other} == {"ETHUSDT"} and all("ethusdt" in r["lineage_key"] for r in other)
    else:
        with pytest.raises(adapter.PerpPublicDataError):
            adapter.normalize_for_instrument(key, payload, symbol="ETHUSDT")
    assert adapter.normalize_sample(key, payload) == default


@pytest.mark.parametrize("key,symbol", [("current_open_interest", "BTCUSDT"), ("mark_price_snapshot", ""),
                                        ("mark_price_snapshot", None), ("mark_price_snapshot", "BTCUSD_PERP")])
def test_instrument_binding_refuses_unbound_use(key, symbol):
    with pytest.raises(adapter.PerpPublicDataError):
        adapter.normalize_for_instrument(key, {}, symbol=symbol)


def kline_case(change):
    rows = bars(M15, T - HOUR, T)
    result = change(rows)
    return rows if result is None else result


@pytest.mark.parametrize("change,reason", [
    (lambda r: [], "EMPTY_RESPONSE"),
    (lambda r: r.pop(1) and None, "BAR_GAP_OR_ORDER"),
    (lambda r: r.insert(1, list(r[1])), "RESPONSE_EXCEEDS_LIMIT"),
    (lambda r: r.reverse(), "BAR_GAP_OR_ORDER"),
    (lambda r: r[0].pop() and None, "BAR_SHAPE"),
    (lambda r: r[0].__setitem__(4, "NaN"), "NUMBER_FORM"),
    (lambda r: r[0].__setitem__(4, "1e2"), "NUMBER_FORM"),
    (lambda r: r[0].__setitem__(4, 101.0), "NUMBER_FORM"),
    (lambda r: r[0].__setitem__(2, "1"), "NATIVE_REFUSED"),
    (lambda r: r[0].__setitem__(5, "-1"), "NATIVE_REFUSED"),
    (lambda r: r[0].__setitem__(6, r[0][6] + 1), "NATIVE_REFUSED"),
    (lambda r: r[0].__setitem__(0, r[0][0] + 1), "BAR_OUTSIDE_REQUEST"),
    (lambda r: bars(M15, T - 2 * HOUR, T - HOUR), "BAR_OUTSIDE_REQUEST"),
    (lambda r: bars(M15, T + 2 * HOUR, T + 3 * HOUR), "FUTURE_EVENT"),
    (lambda r: {"code": -1121, "msg": "Invalid symbol."}, "EMPTY_RESPONSE"),
])
def test_bad_kline_response_is_refused_by_name(change, reason):
    message, refusal = one("klines", kline_case(change), interval="15m", window=(T - HOUR, T - 1), limit=4)
    assert (message, refusal) == (None, reason)


@pytest.mark.parametrize("interval", list(contract.STEPS))
def test_every_supported_clock_parses(interval):
    step = contract.STEPS[interval]
    message, refusal = one("klines", bars(step, T - 2 * step, T), interval=interval, window=(T - 2 * step, T - 1), limit=2)
    assert refusal is None and [b["open_ms"] for b in message] == [T - 2 * step, T - step]


def test_native_calls_are_real(monkeypatch):
    """Replacing a native reader changes the verdict, so none of them is decoration."""
    good = dict(interval="15m", window=(T - HOUR, T - 1), limit=4)
    fund = dict(interval="8h", window=(START, T), limit=10)
    rows = [{"symbol": "BTCUSDT", "fundingTime": START, "fundingRate": "0.0001"}]

    def boom(*_a, **_k):
        raise adapter.PerpPublicDataError("replaced")

    assert one("mark_klines", bars(M15, T - HOUR, T), **good)[1] is None and one("funding", rows, **fund)[1] is None
    monkeypatch.setattr(cap, "normalize_for_instrument", boom)
    assert one("mark_klines", bars(M15, T - HOUR, T), **good)[1] == "NATIVE_REFUSED"
    monkeypatch.undo()
    monkeypatch.setattr(cap, "normalize_raw_row", boom)
    assert one("funding", rows, **fund)[1] == "NATIVE_REFUSED"
    monkeypatch.undo()
    monkeypatch.setattr(cap.m1, "_check_bar", boom)
    assert one("klines", bars(M15, T - HOUR, T), **good)[1] == "NATIVE_REFUSED"


@pytest.mark.parametrize("change,schedule,reason", [
    ({}, "8h", None), ({}, "4h", None), ({}, None, None),
    ({"fundingTime": START + 4 * HOUR}, "8h", "FUNDING_SCHEDULE_MISMATCH"),
    ({"fundingTime": START + 1001}, "8h", "FUNDING_SCHEDULE_MISMATCH"),
    ({"symbol": "ETHUSDT"}, "8h", "NATIVE_REFUSED"), ({"symbol": "ETHUSDT"}, "4h", "NATIVE_REFUSED"),
    ({"fundingRate": "2"}, "8h", "FUNDING_RATE"), ({"fundingRate": None}, "8h", "NUMBER_FORM"),
    ({"markPrice": "0"}, "8h", "NUMBER_FORM"), ({"markPrice": ""}, "8h", None),
    ({"fundingTime": T + DAY}, None, "FUTURE_EVENT"), ({"fundingTime": START - 1}, None, "FUNDING_OUTSIDE_REQUEST"),
    ({"fundingTime": str(START)}, None, "EVENT_TIME"),
])
def test_funding_schedule_and_values(change, schedule, reason):
    row = {"symbol": "BTCUSDT", "fundingTime": START, "fundingRate": "-0.0001", "markPrice": "100", **change}
    message, refusal = one("funding", [row], interval=schedule, window=(START, T + 2 * DAY), limit=10)
    assert refusal == reason
    if reason is None:
        assert message[0]["settled_ms"] == START and message[0]["native_grid"] is (schedule == "8h")
        assert message[0]["mark"] == (change.get("markPrice", "100") or None)


# F04: quotes and books

@pytest.mark.parametrize("change,reason", [
    ({}, None), ({"b": "100.1"}, "CROSSED_QUOTE"), ({"b": "100.2"}, "CROSSED_QUOTE"), ({"B": "0"}, "NUMBER_FORM"),
    ({"B": "-1"}, "NUMBER_FORM"), ({"s": "ETHUSDT"}, "SYMBOL_MISMATCH"), ({"e": "trade"}, "EVENT_TYPE"),
    ({"E": T + 1001}, "FUTURE_EVENT"), ({"E": None}, "EVENT_TIME"), ({"u": "7"}, "UPDATE_ID"), ({"a": None}, "NUMBER_FORM"),
])
def test_quote_refusals(change, reason):
    e, raw = Tape().quote("BTCUSDT", T, **change).frames[0]
    assert cap.parse_frame(e, raw)[1] == reason


@pytest.mark.parametrize("raw,reason", [
    (b"\xff", "INVALID_JSON"), (b"{", "INVALID_JSON"), (b'{"e":1,"e":2}', "DUPLICATE_KEY"), (b"[NaN]", "NONFINITE"),
    (b"[" * 100_000, "INVALID_JSON"), (b"[]", "EVENT_TYPE"), (b"9" * 5000, "INVALID_JSON")],
    ids=["not_text", "truncated", "repeated_key", "nan", "deep", "wrong_shape", "huge_number"])
def test_hostile_bytes_become_a_named_refusal(raw, reason):
    assert one("book_ticker", raw, session="s")[1] == reason


WHOLE = {"bid_edge": None, "ask_edge": None}
LEVELS = {"bids": {Decimal(99): Decimal(1), Decimal(98): Decimal(1)}, "asks": {Decimal(101): Decimal(1), Decimal(102): Decimal(1)}}


def update(first, last, previous, bids=None, asks=None):
    return {"event_ms": T, "first": first, "last": last, "previous": previous, "bids": bids or {}, "asks": asks or {}}


def synced():
    book = cap.Book()
    book.snapshot({"event_ms": T, "last": 100, **WHOLE, **copy.deepcopy(LEVELS)}, "s", T, "snap")
    assert book.state == "AWAITING_BRIDGE"
    book.delta(update(90, 99, 89), "s", T, "old")  # Entirely inside the snapshot.
    assert book.state == "AWAITING_BRIDGE"
    book.delta(update(98, 105, 97, {Decimal(99): Decimal(7)}), "s", T, "bridge")
    assert (book.state, book.last, book.bids[Decimal(99)]) == ("SYNCED", 105, 7)
    return book


def test_book_applies_absolute_quantities_and_deletes_zero():
    book = synced()
    book.delta(update(106, 110, 105, {Decimal(99): Decimal(0)}, {Decimal(100): Decimal(3)}), "s", T, "x")
    assert book.top(5) == ([(98, 1)], [(100, 3), (101, 1), (102, 1)])
    book.delta(update(106, 110, 105, {Decimal(99): Decimal(0)}, {Decimal(100): Decimal(3)}), "s", T, "x")
    assert book.state == "SYNCED" and book.last == 110  # An exact repeat changes nothing.


@pytest.mark.parametrize("message,sha,reason", [
    (update(108, 110, 107), "x", "SEQUENCE_GAP"),
    (update(98, 105, 97, {Decimal(99): Decimal(8)}), "other", "CONFLICTING_DUPLICATE"),
    (update(101, 103, 100), "x", "OUT_OF_ORDER"),  # After the snapshot, yet never seen: this chain missed something.
    (update(106, 110, 105, {Decimal(101): Decimal(1)}), "x", "CROSSED_BOOK"),
    (update(106, 110, 105, {Decimal(99): Decimal(0), Decimal(98): Decimal(0)}), "x", "ONE_SIDED_BOOK"),
])
def test_any_doubt_empties_the_book_until_a_new_snapshot_and_bridge(message, sha, reason):
    book = synced()
    book.delta(message, "s", T, sha)
    assert (book.state, book.reason, book.bids, book.asks) == ("EMPTY", reason, {}, {})
    book.delta(update(300, 305, 299), "s", T, "later")
    assert book.state == "EMPTY"
    book.snapshot({"event_ms": T, "last": 302, **WHOLE, **copy.deepcopy(LEVELS)}, "s", T, "snap2")
    assert (book.state, book.last) == ("SYNCED", 305)  # The buffered update bridged the new snapshot.


def test_replay_from_before_the_snapshot_is_dropped():
    book = synced()
    book.delta(update(80, 100, 79, {Decimal(99): Decimal(5)}), "s", T, "older")
    assert (book.state, book.last, book.bids[Decimal(99)]) == ("SYNCED", 105, 7)


@pytest.mark.parametrize("change,state", [({}, "SYNCED"), ({"bids": {Decimal(99): Decimal(8)}}, "EMPTY")])
def test_snapshot_with_the_same_id_must_agree(change, state):
    book = synced()
    same = {"bids": {Decimal(99): Decimal(7), Decimal(98): Decimal(1)}, "asks": LEVELS["asks"], **WHOLE, **change}
    book.snapshot({"event_ms": T, "last": 105, **same}, "s", T, "again")
    assert book.state == state and book.reason == (None if state == "SYNCED" else "CONFLICTING_SNAPSHOT")


def test_levels_beyond_a_full_page_are_never_shown_as_best():
    """A page of five bids says nothing about the sixth, even after the first five are gone."""
    t = Tape().snapshot("BTCUSDT", T, 100, bids=[[f"{100 - i}.0", "1"] for i in range(5)], limit=5)
    assert cap.parse_frame(*t.frames[0])[1] == "RESPONSE_EXCEEDS_LIMIT"  # Six asks for a request of five.
    e, raw = Tape().snapshot("BTCUSDT", T, 100, bids=[[f"{100 - i}.0", "1"] for i in range(5)], limit=10).frames[0]
    assert cap.parse_frame(e, raw)[0]["bid_edge"] is None  # Fewer than requested: the side is complete.
    for limit in (None, 5):
        e, raw = Tape().snapshot("BTCUSDT", T, 100, bids=[[f"{100 - i}.0", "1"] for i in range(5)],
                                 asks=[[f"{101 + i}.0", "1"] for i in range(5)], limit=limit).frames[0]
        book = cap.Book()
        book.snapshot(cap.parse_frame(e, raw)[0], "s", T, "x")
        book.delta(update(100, 101, 99, {Decimal(100): Decimal(0), Decimal(50): Decimal(9)}), "s", T, "y")
        assert [p for p, _ in book.top(5)[0]] == [99, 98, 97, 96]
        book.delta(update(102, 103, 101, {Decimal(p): Decimal(0) for p in range(96, 100)}), "s", T, "z")
        assert book.state == "SYNCED" and book.top(5)[0] == [] and len(book.top(5)[1]) == 5


CHANGED = update(98, 105, 97, {Decimal(99): Decimal(77)})
BRIDGE = update(98, 105, 97, {Decimal(99): Decimal(7)})


@pytest.mark.parametrize("first", ["after_sync", "in_buffer", "snapshots"])
def test_contradicted_updates_are_not_used_again(first):
    """Redelivering either version settles nothing. Only a snapshot newer than the contradiction does."""
    book, page = cap.Book(), {"event_ms": T, "last": 100, **WHOLE, **LEVELS}
    if first == "after_sync":
        book.snapshot(copy.deepcopy(page), "s", T, "snap")
    if first == "snapshots":
        book.snapshot(copy.deepcopy(page), "s", T, "snap")
        book.snapshot({**copy.deepcopy(page), "asks": {Decimal(130): Decimal(1)}}, "s", T, "other")
    else:
        book.delta(BRIDGE, "s", T, "a")
        book.delta(CHANGED, "s", T, "b")
    for _ in range(2):
        for message, sha in ((CHANGED, "b"), (BRIDGE, "a")):
            book.snapshot(copy.deepcopy(page), "s", T, "snap")
            book.delta(message, "s", T, sha)
        if first != "snapshots":
            assert (book.state, book.reason) == ("EMPTY", "CONFLICTING_DUPLICATE")
        else:
            assert book.state == "EMPTY"
    book.snapshot({**copy.deepcopy(page), "last": 107}, "s", T, "new")
    book.delta(update(106, 109, 105), "s", T, "c")
    assert (book.state, book.last) == ("SYNCED", 109)


def test_snapshot_that_contradicts_the_books_origin_empties_it():
    page = {"event_ms": T, "last": 100, **WHOLE, **LEVELS}
    book = cap.Book()
    book.snapshot(copy.deepcopy(page), "s", T, "snap")
    book.delta(BRIDGE, "s", T, "a")
    book.snapshot({**copy.deepcopy(page), "event_ms": T + 1}, "s", T, "same levels")
    assert (book.state, book.last) == ("SYNCED", 105)
    book.snapshot({**copy.deepcopy(page), "asks": {Decimal(130): Decimal(1)}}, "s", T, "other levels")
    assert (book.state, book.reason) == ("EMPTY", "CONFLICTING_SNAPSHOT")


def test_new_connection_may_group_updates_differently():
    book = synced()
    book.snapshot({"event_ms": T, "last": 110, **WHOLE, **copy.deepcopy(LEVELS)}, "s2", T, "snap2")
    book.delta(update(103, 105, 102), "s2", T, "finer")
    book.delta(update(109, 111, 108), "s2", T, "bridge")
    assert (book.state, book.last) == ("SYNCED", 111)


def test_buffered_book_is_known_only_from_its_snapshot_on():
    book = cap.Book()
    book.delta(BRIDGE, "s", T - 100, "a", 1)
    book.snapshot({"event_ms": T, "last": 100, **WHOLE, **copy.deepcopy(LEVELS)}, "s", T - 50, "snap", 2)
    book.snapshot({"event_ms": T, "last": 90, **WHOLE, **copy.deepcopy(LEVELS)}, "s", T, "older", 3)
    assert (book.state, book.received_ms, book.frames) == ("SYNCED", T - 50, [1, 2])


def test_snapshot_too_old_for_the_buffer_waits_for_a_newer_one():
    book = cap.Book()
    book.delta(update(300, 305, 299), "s", T, "a")
    book.delta(update(306, 309, 305), "s", T, "b")
    book.snapshot({"event_ms": T, "last": 200, **WHOLE, **copy.deepcopy(LEVELS)}, "s", T, "old")
    assert (book.state, book.reason) == ("EMPTY", "BRIDGE_GAP")
    book.snapshot({"event_ms": T, "last": 303, **WHOLE, **copy.deepcopy(LEVELS)}, "s", T, "new")
    assert (book.state, book.last) == ("SYNCED", 309)


def test_sessions_never_mix():
    book = synced()
    book.disconnect("another-connection")
    assert book.state == "SYNCED"
    book.disconnect("s")
    assert (book.state, book.reason) == ("EMPTY", "DISCONNECTED")
    with pytest.raises(Rejected, match="RETIRED_SESSION"):
        book.delta(update(106, 110, 105), "s", T, "late")
    book.delta(update(106, 110, 105), "s2", T, "x")
    assert book.state == "EMPTY"


def test_level_cap_refuses_instead_of_truncating(monkeypatch):
    monkeypatch.setattr(cap, "MAX_LEVELS", 2)
    book = synced()
    book.delta(update(106, 110, 105, {Decimal(97): Decimal(1)}), "s", T, "x")
    assert (book.state, book.reason) == ("EMPTY", "BOOK_LEVEL_CAP")


@pytest.mark.parametrize("seed", range(40))
def test_a_synced_book_always_equals_the_true_book(seed):
    """Random drops, repeats, swaps and snapshots: the engine may give up, but may never be wrong."""
    rng = random.Random(seed)
    truth, last, history = copy.deepcopy(LEVELS), 100, {100: copy.deepcopy(LEVELS)}
    events = []
    for n in range(120):
        bids, asks = {}, {}
        for side, changes, prices in ((truth["bids"], bids, range(90, 100)), (truth["asks"], asks, range(101, 111))):
            price, quantity = Decimal(rng.choice(prices)), Decimal(rng.randrange(4))
            if quantity or len(side) > 1:
                changes[price] = quantity
                side.pop(price, None)
                if quantity:
                    side[price] = quantity
        final = last + rng.randrange(1, 4)
        events.append((update(last + 1, final, last, bids, asks), f"d{n}"))
        last = final
        history[last] = copy.deepcopy(truth)
    book, matched, i, delivered = cap.Book(), 0, 0, []
    while i < len(events):
        action = rng.random()
        if action < .08:
            i += 1  # Lost message.
            continue
        if action < .16 and i:
            m, sha = events[rng.randrange(i)]
            book.delta(m, "s", T, sha)  # Replay of an older one.
        elif action < .18 and delivered:
            m, sha = rng.choice(delivered)  # The same update with other contents.
            book.delta({**m, "bids": {Decimal(95): Decimal(99)}}, "s", T, sha + "-changed")
        elif action < .32:
            at = rng.choice([k for k in history if k <= events[i][0]["last"]][-4:])
            page = copy.deepcopy(history[at])
            if rng.random() < .5:  # A page cut off after three levels.
                bids = dict(sorted(page["bids"].items(), reverse=True)[:3])
                asks = dict(sorted(page["asks"].items())[:3])
                page = {"bids": bids, "asks": asks, "bid_edge": min(bids), "ask_edge": max(asks)}
            book.snapshot({"event_ms": T, "last": at, **WHOLE, **page}, "s", T, f"s{at}-{len(page)}")
        else:
            m, sha = events[i]
            book.delta(m, "s", T, sha)
            delivered.append(events[i])
            i += 1
        if book.state == "SYNCED":
            matched += 1
            true, shown = history[book.last], book.top(5)
            best = sorted(true["bids"].items(), reverse=True), sorted(true["asks"].items())
            assert all(side == real[:len(side)] for side, real in zip(shown, best, strict=True))
            if book.bid_edge is None:
                assert {"bids": book.bids, "asks": book.asks} == true
    assert matched > 2  # Otherwise the check above proved nothing.


# F03: sealing and replay

@pytest.fixture
def tape():
    return Tape().listing([listed("BTCUSDT"), listed("ETHUSDT")], START + 10).complete("BTCUSDT", T).complete("ETHUSDT", T)


def test_file_and_injected_sources_share_one_path(tape, tmp_path):
    injected = tape.seal(tmp_path / "a")
    header, frames = cap.read_tape(tape.write(tmp_path / "tape"))
    from_file = cap.capture(header, frames, tmp_path / "b")
    assert injected == from_file and injected["verdicts"] == {"ACCEPTED": len(tape.frames)}
    first, second = (replayed(tmp_path / x, injected["content_sha256"]) for x in "ab")
    assert first == second and [r[5] for r in first] == [raw for _, raw in tape.frames]
    assert injected["real_capture"] == "REAL_PASSIVE_CAPTURE_NOT_AUTHORIZED"
    assert not list(tmp_path.glob("*.partial"))


def test_segments_are_chained_and_a_repeat_is_not_counted_twice(tape, tmp_path, monkeypatch):
    monkeypatch.setattr(cap, "SEGMENT_FRAMES", 7)
    tape.frames.append(tape.frames[-1])
    done = tape.seal(tmp_path / "a")
    assert done["verdicts"] == {"ACCEPTED": len(tape.frames) - 1, "DUPLICATE": 1} and len(done["segments"]) > 3
    second = json.loads((tmp_path / "a/segment-0001.json").read_bytes())
    assert second["previous_sha256"] == done["segments"][0]["content_sha256"]
    rows = replayed(tmp_path / "a", done["content_sha256"])
    assert [r[3] for r in rows].count("DUPLICATE") == 1 and rows[-1][2] is None


def test_bad_message_is_kept_counted_and_does_not_stop_the_tape(tape, tmp_path):
    tape.add("premium_index", b"{broken", T, "BTCUSDT")
    done = tape.seal(tmp_path / "a")
    assert done["verdicts"] == {"ACCEPTED": len(tape.frames) - 1, "INVALID_JSON": 1}
    assert replayed(tmp_path / "a", done["content_sha256"])[-1][5] == b"{broken"


def reseal(folder, edit):
    """A forger who fixes every inner hash. Only the hash the caller already holds can catch this."""
    c = json.loads((folder / "capture.json").read_bytes())
    s = json.loads((folder / "segment-0000.json").read_bytes())
    raw = bytearray((folder / "segment-0000.bin").read_bytes())
    edit(c, s, raw)
    s["raw_sha256"] = hashlib.sha256(raw).hexdigest()
    s["content_sha256"] = digest({k: v for k, v in s.items() if k != "content_sha256"})
    c["segments"][0]["content_sha256"] = s["content_sha256"]
    c["content_sha256"] = digest({k: v for k, v in c.items() if k != "content_sha256"})
    for name, value in (("segment-0000.json", encoded(s)), ("segment-0000.bin", bytes(raw)), ("capture.json", encoded(c))):
        (folder / name).write_bytes(value)
    return c["content_sha256"]


def flip(folder, name):
    raw = bytearray((folder / name).read_bytes())
    raw[len(raw) // 2] ^= 1
    (folder / name).write_bytes(raw)


@pytest.mark.parametrize("damage", ["raw", "segment", "capture", "extra", "missing", "swap", "truncate", "append", "hardlink"])
def test_damaged_capture_is_refused(tape, tmp_path, monkeypatch, damage):
    monkeypatch.setattr(cap, "SEGMENT_FRAMES", 9)
    folder = tmp_path / "a"
    sha = tape.seal(folder)["content_sha256"]
    first, second = folder / "segment-0000.bin", folder / "segment-0001.bin"
    if damage in ("raw", "segment", "capture"):
        flip(folder, {"raw": first.name, "segment": "segment-0000.json", "capture": "capture.json"}[damage])
    elif damage == "extra":
        (folder / "note.txt").write_text("x")
    elif damage == "missing":
        second.unlink()
    elif damage == "swap":
        for suffix in ("bin", "json"):
            a, b = folder / f"segment-0000.{suffix}", folder / f"segment-0001.{suffix}"
            a.rename(tmp_path / "t")
            b.rename(a)
            (tmp_path / "t").rename(b)
    elif damage == "truncate":
        first.write_bytes(first.read_bytes()[:-1])
    elif damage == "append":
        first.write_bytes(first.read_bytes() + b"x")
    else:
        os.link(first, tmp_path / "second-name.bin")
    with pytest.raises(Rejected):
        replayed(folder, sha)


@pytest.mark.parametrize("edit,reason", [
    (lambda c, s, raw: raw.__setitem__(raw.index(b"timezone"), ord("x")), "FRAME_HASH"),
    (lambda c, s, raw: s["frames"].reverse(), "FRAME_HASH|FRAME_SIZE"),
    (lambda c, s, raw: s["frames"][1].update(verdict="INVALID_JSON"), "VERDICT_MISMATCH"),
    (lambda c, s, raw: s["frames"][3]["envelope"].update(symbol="ETHUSDT"), None),
    (lambda c, s, raw: c.update(frames=c["frames"] + 1), "CAPTURE_COUNTS"),
    (lambda c, s, raw: s.update(previous_sha256="0" * 64), "SEGMENT_CHAIN"),
    (lambda c, s, raw: c.update(real_capture="AUTHORIZED"), "CAPTURE_VERSION"),
    (lambda c, s, raw: c.update(rights_state="VERIFIED"), "RIGHTS_STATE"),
    (lambda c, s, raw: c["producer"]["code_sha256"].update({"edgepath_observation_capture.py": "0" * 64}), "PRODUCER_CHANGED"),
    (lambda c, s, raw: c.update(note="x"), "CLOSED_FIELDS"),
])
def test_resealed_forgery_is_refused(tape, tmp_path, monkeypatch, edit, reason):
    monkeypatch.setattr(cap, "SEGMENT_MS", DAY)  # One segment holds every frame.
    folder = tmp_path / "a"
    original = tape.seal(folder)["content_sha256"]
    forged = reseal(folder, edit)
    with pytest.raises(Rejected):
        replayed(folder, original)
    if reason:  # Even a caller tricked into the forged hash gets a refusal from the bytes themselves.
        with pytest.raises(Rejected, match=reason):
            replayed(folder, forged)


def test_interrupted_capture_leaves_nothing_usable_and_a_restart_is_identical(tape, tmp_path, monkeypatch):
    monkeypatch.setattr(cap, "SEGMENT_FRAMES", 5)

    def dies():
        yield from tape.frames[:12]
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        cap.capture(tape.header, dies(), tmp_path / "a")
    assert not (tmp_path / "a").exists() and (tmp_path / "a.partial").is_dir()
    with pytest.raises(Rejected, match="UNSEALED_PARTIAL"):
        cap.open_capture(tmp_path / "a.partial", "0" * 64)
    with pytest.raises(Rejected, match="UNSEALED_PARTIAL_EXISTS"):
        tape.seal(tmp_path / "a")
    shutil.move(tmp_path / "a.partial", tmp_path / "quarantine")
    assert tape.seal(tmp_path / "a") == tape.seal(tmp_path / "b")
    with pytest.raises(Rejected, match="OUTPUT_EXISTS"):
        tape.seal(tmp_path / "a")


@pytest.mark.parametrize("name,value,reason", [
    ("MAX_FRAMES", 5, "FRAME_COUNT"), ("MAX_TOTAL_BYTES", 5000, "TOTAL_BYTES"), ("MAX_FRAME_BYTES", 300, "FRAME_SIZE")])
def test_overflow_is_refused_not_dropped(tape, tmp_path, monkeypatch, name, value, reason):
    monkeypatch.setattr(cap, name, value)
    with pytest.raises(Rejected, match=reason):
        tape.seal(tmp_path / "a")
    assert not (tmp_path / "a").exists()


@pytest.mark.parametrize("change,reason", [
    ({"mode": "EXTERNAL_ARCHIVE"}, "REAL_PASSIVE_CAPTURE_NOT_AUTHORIZED"), ({"mode": "LIVE"}, "MODE"),
    ({"end_ms": START}, "CAPTURE_WINDOW"), ({"end_ms": START + 8 * DAY}, "CAPTURE_WINDOW"),
    ({"start_ms": 4_000_000_000_000, "end_ms": 4_000_000_000_001}, "FUTURE_CLOCK"), ({"capture_id": "../x"}, "CAPTURE_ID")])
def test_header_refusals_write_nothing(tape, tmp_path, change, reason):
    tape.header.update(change)
    with pytest.raises(Rejected, match=reason):
        tape.seal(tmp_path / "a")
    assert list(tmp_path.iterdir()) == []


CLAIM = {"grant_id": "g1", "issuer": "someone", "host": "fapi.binance.com", "channels": list(contract.CHANNELS),
         "symbols": ["BTCUSDT", "ETHUSDT"],
         "start_ms": START - 1, "end_ms": T + DAY, "purpose": "research", "retention_until_ms": T + 400 * DAY,
         "expires_ms": T + 400 * DAY, "revoked": False}


@pytest.mark.parametrize("change,state", [
    (None, "ABSENT"), ({}, "UNVERIFIED"), ({"revoked": True}, "REVOKED"), ({"expires_ms": START}, "EXPIRED"),
    ({"retention_until_ms": START}, "EXPIRED"), ({"end_ms": START + 5}, "OUT_OF_SCOPE"), ({"revoked": "no"}, "MALFORMED"),
    ({"approved": True}, "MALFORMED"), ({"purpose": "https://x/?apiKey=SECRET"}, "MALFORMED"),
    ({"purpose": "x" * 5_000_000}, "MALFORMED"), ({"purpose": {1, 2}}, "MALFORMED"), ({"host": "elsewhere"}, "OUT_OF_SCOPE"),
    ({"channels": ["klines"]}, "OUT_OF_SCOPE"), ({"symbols": ["BTCUSDT"]}, "OUT_OF_SCOPE")])
def test_a_rights_claim_never_authorizes_anything(tape, tmp_path, change, state):
    tape.header["rights_claim"] = None if change is None else {**CLAIM, **change}
    done = tape.seal(tmp_path / "a")
    assert (done["rights_state"], done["real_capture"]) == (state, "REAL_PASSIVE_CAPTURE_NOT_AUTHORIZED")
    assert replayed(tmp_path / "a", done["content_sha256"])
    if state == "MALFORMED":
        assert done["rights_claim"] == {"malformed": True}  # Unchecked outside text is not copied into evidence.
    tape.header["mode"] = contract.EXTERNAL
    with pytest.raises(Rejected, match="NOT_AUTHORIZED"):
        tape.seal(tmp_path / "b")


@pytest.mark.parametrize("change,reason", [
    ({"receive_ms": START - 1}, "FRAME_OUTSIDE_WINDOW"), ({"receive_ms": START + 5}, "CLOCK_REGRESSION"),
    ({"receive_ms": 1.5}, "CLOCK"), ({"send_ms": T + 1}, "CLOCK_ORDER"), ({"symbol": None}, "REQUEST_BINDING"),
    ({"symbol": "btcusdt"}, "REQUEST_BINDING"), ({"channel": "account"}, "CHANNEL"), ({"channel": ["klines"]}, "CHANNEL"),
    ({"session": "s"}, "SESSION"), ({"interval": "1h"}, "INTERVAL"), ({"limit": 5}, "REQUEST_LIMIT"), ({"start_ms": 5}, "REQUEST_WINDOW"), ({"url": "x"}, "CLOSED_FIELDS")])
def test_a_bad_envelope_refuses_the_whole_tape(tape, tmp_path, change, reason):
    tape.premium("BTCUSDT", T)
    tape.frames[-1][0].update(change)
    with pytest.raises(Rejected, match=reason):
        tape.seal(tmp_path / "a")


def test_tape_file_must_match_its_own_index(tape, tmp_path):
    path = tape.write(tmp_path / "tape")
    data = path.with_name("frames.bin")
    raw = data.read_bytes()
    data.write_bytes(raw + b"x")
    with pytest.raises(Rejected, match="TAPE_SIZE_MISMATCH"):
        cap.read_tape(path)
    data.write_bytes(raw[:-1] + b"x")
    header, frames = cap.read_tape(path)
    with pytest.raises(Rejected, match="FRAME_HASH"):
        cap.capture(header, frames, tmp_path / "a")


# F03: locations

FORMS = {
    "unc": ("\\\\blocked.invalid\\share\\x", "NETWORK_PATH"), "device": ("\\\\.\\pipe\\blocked.invalid", "NETWORK_PATH"),
    "traversal": ("{root}/a/../blocked.invalid/x", "PATH_TRAVERSAL"), "hidden": ("{root}/.blocked.invalid/x", "EXTERNAL_ONLY"),
    "stream": ("{root}/blocked.invalid:x", "PATH_FORM"), "empty": ("", "PATH_FORM"),
}


@pytest.fixture
def forbid_file_access(monkeypatch):
    def fail(path, *_a, **_k):
        raise AssertionError(f"touched {path}")

    def arm():
        for name in ("lstat", "stat", "scandir", "open", "mkdir"):
            monkeypatch.setattr(os, name, fail)
        monkeypatch.setattr("builtins.open", fail)
    return arm


@pytest.mark.parametrize("form", sorted(FORMS))
@pytest.mark.parametrize("role", ["tape", "output", "open"])
def test_bad_path_form_is_refused_before_any_file_operation(tape, tmp_path, forbid_file_access, role, form):
    text, reason = FORMS[form]
    text = text.format(root=tmp_path.as_posix())
    forbid_file_access()
    with pytest.raises(Rejected, match=reason):
        {"tape": lambda: cap.read_tape(text), "output": lambda: cap.capture(tape.header, iter(tape.frames), text),
         "open": lambda: cap.open_capture(text, "0" * 64)}[role]()


@pytest.mark.parametrize("kind,ok", [(3, True), (4, False), (2, False), (5, False), (0, False)])
def test_only_fixed_volumes_are_accepted(tmp_path, monkeypatch, kind, ok):
    import ctypes
    monkeypatch.setattr(ctypes.windll.kernel32, "GetDriveTypeW", lambda _: kind)
    if ok:
        assert contract.safe_path(tmp_path) == tmp_path
    else:
        with pytest.raises(Rejected, match="NOT_A_FIXED_VOLUME"):
            contract.safe_path(tmp_path)


def test_other_platforms_are_refused_not_guessed(tmp_path, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(contract, "os", SimpleNamespace(name="posix"))
    with pytest.raises(Rejected, match="PLATFORM_NOT_VERIFIED"):
        contract.safe_path(tmp_path)


def test_links_and_repositories_are_never_followed(tape, tmp_path):
    import _winapi
    sha = tape.seal(tmp_path / "real")["content_sha256"]
    _winapi.CreateJunction(str(tmp_path / "real"), str(tmp_path / "link"))
    with pytest.raises(Rejected, match="PATH_INDIRECTION"):
        cap.open_capture(tmp_path / "link", sha)
    with pytest.raises(Rejected, match="PATH_INDIRECTION"):
        tape.seal(tmp_path / "link" / "x")
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    with pytest.raises(Rejected, match="EXTERNAL_ONLY"):
        tape.seal(tmp_path / "repo" / "x")
    assert sorted(p.name for p in (tmp_path / "repo").iterdir()) == [".git"]


def test_output_cannot_look_like_an_interrupted_capture(tape, tmp_path):
    with pytest.raises(Rejected, match="OUTPUT_NAME"):
        tape.seal(tmp_path / "x.partial")
    assert list(tmp_path.iterdir()) == []


def test_command_line_seals_and_reports(tape, tmp_path, capsys):
    path = tape.write(tmp_path / "tape")
    assert cap.main(["--tape", str(path), "--output", str(tmp_path / "a")]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "SEALED"
    assert cap.main(["--tape", str(path), "--output", str(tmp_path / "a")]) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "OUTPUT_EXISTS"
    tape.add("premium_index", b"{", T)
    assert cap.main(["--tape", str(tape.write(tmp_path / "t2")), "--output", str(tmp_path / "b")]) == 3
    assert cap.main(["--tape", "https://fapi.binance.com/fapi/v1/klines", "--output", str(tmp_path / "c")]) == 2
    assert u01.lookup(tmp_path / "c") is None
