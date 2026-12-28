"""Seal a finite tape of already received public USD-M messages and replay it. Offline; no transport exists here."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from decimal import localcontext

from tools.data_ingestion import m1_public_source_probe as m1
from tools.data_ingestion.ccxt_public_funding_adapter import FundingIngestError, normalize_raw_row
from tools.data_ingestion.edgepath_observation_contract import (
    BAD_INPUT, CAPTURE, CLOCK_SKEW_MS, ENVELOPE, FUNDING_STEPS, KLINES, MATH, MAX_FRAME_BYTES, MAX_FRAMES,
    MAX_LISTED, MAX_TOTAL_BYTES, NOT_AUTHORIZED, SEGMENT, SEGMENT_BYTES, SEGMENT_FRAMES, SEGMENT_MS, STEPS, TAPE,
    code_identity, file_size, millisecond, new_output, number, plain, positive, read_plain, rights_state,
    safe_path, verify_envelope,
    verify_header,
)
from tools.data_ingestion.perp_public_data_adapter import PerpPublicDataError, normalize_for_instrument
from tools.hermes.a1_shadow.contracts import Rejected, closed, digest, encoded, require
from tools.research_advisory import a1_batch_review as u01

ACCEPTED, DUPLICATE = "ACCEPTED", "DUPLICATE"
MAX_LEVELS = 5_000
MAX_BUFFER = 1_000
HEADER = ("capture_id", "mode", "rights_claim", "start_ms", "end_ms")
NATIVE = {"mark_klines": "mark_price_klines_preserved", "index_klines": "index_price_klines_preserved",
          "premium_klines": "premium_index_klines_preserved"}


# Wire messages

def strict_json(raw):
    def pairs(items):
        result = dict(items)
        require(len(result) == len(items), "DUPLICATE_KEY")
        return result

    def nonfinite(_):
        raise Rejected("NONFINITE")
    try:
        return json.loads(raw, object_pairs_hook=pairs, parse_constant=nonfinite)
    except Rejected:
        raise
    except (ValueError, RecursionError):
        raise Rejected("INVALID_JSON") from None


def not_future(event_ms, e):
    """An event cannot be later than its receipt. Without a receipt time the frame is never point-in-time."""
    millisecond(event_ms, "EVENT_TIME")
    require(e["receive_ms"] is None or event_ms <= e["receive_ms"] + CLOCK_SKEW_MS, "FUTURE_EVENT")
    return event_ms


def parse_klines(e, payload):
    step = STEPS[e["interval"]]
    require(isinstance(payload, list) and payload, "EMPTY_RESPONSE")
    require(len(payload) <= e["limit"], "RESPONSE_EXCEEDS_LIMIT")
    bars, expected = [], None
    for row in payload:
        require(isinstance(row, list) and len(row) == 12, "BAR_SHAPE")
        for value in row[1:6]:
            number(value)
        opened = not_future(row[0], e)
        require(opened % step == 0 and e["start_ms"] <= opened <= e["end_ms"], "BAR_OUTSIDE_REQUEST")
        require(expected in (None, opened), "BAR_GAP_OR_ORDER")
        expected = opened + step
        if e["channel"] == "premium_klines":  # A premium may be zero or negative, so the price check does not apply.
            require(row[6] == opened + step - 1, "BAR_TIME")
            opening, high, low, close = (number(v) for v in row[1:5])
            require(low <= min(opening, close) <= max(opening, close) <= high, "BAR_OHLC")
        else:
            m1._check_bar(row, opened=opened, step=step, clock=e["interval"])
        opening, high, low, close, volume = (plain(number(v)) for v in row[1:6])
        bars.append({"open_ms": opened, "close_ms": row[6], "open": opening, "high": high, "low": low, "close": close,
                     "volume": volume if e["channel"] == "klines" else None})
    if e["channel"] in NATIVE:
        records = normalize_for_instrument(NATIVE[e["channel"]], payload, symbol=e["symbol"])
        require([r["event_time_ms"] for r in records] == [b["open_ms"] for b in bars], "NATIVE_DISAGREES")
    return bars


def parse_funding(e, payload):
    """Exact settlement events. Only a declared 8h schedule goes through the native 8h grid."""
    require(isinstance(payload, list) and payload, "EMPTY_RESPONSE")
    require(len(payload) <= e["limit"], "RESPONSE_EXCEEDS_LIMIT")
    events, last = [], 0
    step = FUNDING_STEPS.get(e["interval"])
    for i, row in enumerate(payload):
        require(isinstance(row, dict), "FUNDING_SHAPE")
        settled = not_future(row.get("fundingTime"), e)
        require(e["start_ms"] <= settled <= e["end_ms"], "FUNDING_OUTSIDE_REQUEST")
        require(settled > last, "FUNDING_ORDER_OR_DUPLICATE")
        last = settled
        require(abs(number(row.get("fundingRate"))) <= 1, "FUNDING_RATE")
        mark = row.get("markPrice")
        mark = None if mark in (None, "") else mark
        require(mark is None or positive(mark), "SETTLEMENT_MARK")
        if step is not None:
            require(abs(settled - round(settled / step) * step) <= CLOCK_SKEW_MS, "FUNDING_SCHEDULE_MISMATCH")
        native = None
        if e["interval"] == "8h":
            native = normalize_raw_row(row, page_index=0, row_index=i, expected_symbol=e["symbol"])
            require(native["exchange_funding_time_ms"] == settled, "NATIVE_DISAGREES")
        events.append({"settled_ms": settled, "rate": plain(number(row["fundingRate"])),
                       "mark": mark and plain(number(mark)), "schedule": e["interval"], "native_grid": native is not None})
    normalize_for_instrument("funding_history_preserved", payload, symbol=e["symbol"])
    return events


def parse_levels(rows):
    require(isinstance(rows, list) and len(rows) <= MAX_LEVELS, "BOOK_LEVELS")
    levels = {}
    for row in rows:
        require(isinstance(row, list) and len(row) == 2, "BOOK_LEVELS")
        price, quantity = positive(row[0]), number(row[1])
        require(quantity >= 0, "NEGATIVE_QUANTITY")
        require(price not in levels, "DUPLICATE_LEVEL")
        levels[price] = quantity
    return levels


def update_id(value):
    require(type(value) is int and value >= 0, "UPDATE_ID")
    return value


def stream_event(e, payload, kind):
    require(isinstance(payload, dict) and payload.get("e") == kind, "EVENT_TYPE")
    require(payload.get("s") == e["symbol"], "SYMBOL_MISMATCH")
    return not_future(payload.get("E"), e)


def parse_message(e, raw):
    channel = e["channel"]
    if channel == "disconnect":
        require(raw == b"", "DISCONNECT_HAS_NO_BYTES")
        return {}
    payload = strict_json(raw)
    if channel == "exchange_info":
        require(isinstance(payload, dict) and isinstance(payload.get("symbols"), list)
                and 0 < len(payload["symbols"]) <= MAX_LISTED, "LISTING_SHAPE")
        not_future(payload.get("serverTime"), e)
        return payload
    if channel in KLINES:
        return parse_klines(e, payload)
    if channel == "funding":
        return parse_funding(e, payload)
    if channel == "premium_index":
        require(isinstance(payload, dict), "PREMIUM_SHAPE")
        event, following = not_future(payload.get("time"), e), payload.get("nextFundingTime")
        require(millisecond(following, "NEXT_FUNDING") > event, "NEXT_FUNDING")
        for key in ("markPrice", "indexPrice"):
            positive(payload.get(key))
        number(payload.get("lastFundingRate"))
        normalize_for_instrument("mark_price_snapshot", payload, symbol=e["symbol"])
        return {"event_ms": event, "mark": payload["markPrice"], "index": payload["indexPrice"],
                "indicated_rate": payload["lastFundingRate"], "next_funding_ms": following}
    if channel == "book_ticker":
        event = stream_event(e, payload, "bookTicker")
        bid, bid_size, ask, ask_size = (positive(payload.get(k)) for k in ("b", "B", "a", "A"))
        require(bid < ask, "CROSSED_QUOTE")
        return {"event_ms": event, "update_id": update_id(payload.get("u")),
                "bid": bid, "ask": ask, "bid_size": bid_size, "ask_size": ask_size}
    if channel == "depth_snapshot":
        require(isinstance(payload, dict), "BOOK_SHAPE")
        bids, asks = parse_levels(payload.get("bids")), parse_levels(payload.get("asks"))
        limit = e["limit"]
        require(limit is None or max(len(bids), len(asks)) <= limit, "RESPONSE_EXCEEDS_LIMIT")
        return {"event_ms": not_future(payload.get("E"), e), "last": update_id(payload.get("lastUpdateId")),
                "bids": bids, "asks": asks,
                # Prices beyond a full page were never shown, so nothing is known there. A short page is complete.
                "bid_edge": min(bids) if bids and (limit is None or len(bids) == limit) else None,
                "ask_edge": max(asks) if asks and (limit is None or len(asks) == limit) else None}
    event = stream_event(e, payload, "depthUpdate")
    first, final, previous = (update_id(payload.get(k)) for k in ("U", "u", "pu"))
    require(first <= final and previous <= final, "UPDATE_ID")
    return {"event_ms": event, "first": first, "last": final, "previous": previous,
            "bids": parse_levels(payload.get("b")), "asks": parse_levels(payload.get("a"))}


def parse_frame(e, raw):
    """Parsed message and None, or None and a stable refusal reason. A bad message never stops the tape."""
    try:
        with localcontext(MATH):
            return parse_message(e, raw), None
    except Rejected as exc:
        return None, str(exc)
    except (FundingIngestError, PerpPublicDataError):
        return None, "NATIVE_REFUSED"
    except BAD_INPUT:
        return None, "MALFORMED_MESSAGE"


# Order book

class Book:
    """USD-M book kept only while every update provably follows the last one. Any doubt empties it."""

    def __init__(self, retired=None):
        self.session, self.retired = None, set() if retired is None else retired
        # Never forgotten: a contradiction outlives the book it emptied.
        self.versions, self.contested, self.page = {}, -1, None
        self.clear("NO_USABLE_SNAPSHOT")

    def clear(self, reason):
        self.state, self.reason = "EMPTY", reason
        self.last, self.event_ms, self.received_ms, self.lineage = None, None, None, []
        self.base, self.bid_edge, self.ask_edge, self.updates, self.chain = None, None, None, 0, None
        self.bids, self.asks, self.buffer, self.applied, self.frames = {}, {}, [], set(), []

    def contest(self, update_id, reason):
        """Two versions of one update. Nothing up to it is used again; only a newer snapshot can restart the book."""
        self.contested = max(self.contested, update_id)
        self.clear(reason)

    def enter(self, session):
        """A new session never continues an old one, and an old one never comes back."""
        require(session not in self.retired, "RETIRED_SESSION")
        if session != self.session:
            if self.session is not None:
                self.retired.add(self.session)
                self.clear("NEW_SESSION")
            self.session = session

    def disconnect(self, session):
        self.retired.add(session)
        if session == self.session:  # Another connection of the same market is not affected.
            self.session = None
            self.clear("DISCONNECTED")

    def snapshot(self, m, session, received_ms, sha256, frame=0):
        self.enter(session)
        if m["last"] <= self.contested:
            return
        held = {"last": self.last, "bids": self.bids, "asks": self.asks, "bid_edge": self.bid_edge, "ask_edge": self.ask_edge}
        if any(x and x["last"] == m["last"] and not self.agree(x, m) for x in (self.page, held)):
            return self.contest(m["last"], "CONFLICTING_SNAPSHOT")
        if self.state != "EMPTY" and m["last"] <= self.last:
            return  # Not newer than the book already held.
        waiting, self.page = self.buffer, m
        self.clear("AWAITING_BRIDGE")
        self.state, self.last, self.event_ms, self.received_ms = "AWAITING_BRIDGE", m["last"], m["event_ms"], received_ms
        self.bids = {p: q for p, q in m["bids"].items() if q}
        self.asks = {p: q for p, q in m["asks"].items() if q}
        self.base, self.bid_edge, self.ask_edge = m["last"], m["bid_edge"], m["ask_edge"]
        self.lineage, self.chain, self.frames = [sha256], sha256, [frame, frame]
        self.check()
        for item in waiting:
            if self.state == "EMPTY":
                break
            self.follow(*item)
        if self.state == "EMPTY" and self.reason == "BRIDGE_GAP":
            self.buffer = waiting  # A newer snapshot may still reach these updates.

    @staticmethod
    def agree(a, b):
        """Same levels wherever both books can see."""
        for side, edge, sign in (("bids", "bid_edge", 1), ("asks", "ask_edge", -1)):
            limits = [sign * x[edge] for x in (a, b) if x[edge] is not None]
            seen = [{p: q for p, q in x[side].items() if q and all(sign * p >= y for y in limits)} for x in (a, b)]
            if seen[0] != seen[1]:
                return False
        return True

    def delta(self, m, session, received_ms, sha256, frame=0):
        self.enter(session)
        # Another connection may group updates differently, so across sessions only equal ranges must match.
        keys = ((session, m["last"]), (m["first"], m["last"], m["previous"]))
        if any([self.versions.setdefault(key, sha256) != sha256 for key in keys]):
            self.contest(m["last"], "CONFLICTING_DUPLICATE")
        if m["last"] <= self.contested:
            return
        if self.state != "EMPTY":
            self.follow(m, received_ms, sha256, frame)
            if self.state != "EMPTY":
                return
        if any(item[2] == sha256 for item in self.buffer):
            return
        if self.buffer and m["previous"] != self.buffer[-1][0]["last"]:
            self.buffer = []
        self.buffer.append((m, received_ms, sha256, frame))
        if len(self.buffer) > MAX_BUFFER:
            self.clear("BUFFER_BOUND")

    def follow(self, m, received_ms, sha256, frame):
        if sha256 in self.applied:
            return None
        if self.state == "AWAITING_BRIDGE":
            if m["last"] < self.last:
                return None  # Already contained in the snapshot.
            if not m["first"] <= self.last <= m["last"]:
                return self.clear("BRIDGE_GAP")
        elif m["last"] <= self.base:
            return None  # An older replay, already contained in the snapshot.
        elif m["previous"] != self.last:
            return self.clear("SEQUENCE_GAP" if m["last"] > self.last else "OUT_OF_ORDER")
        for side, changes in ((self.bids, m["bids"]), (self.asks, m["asks"])):
            for price, quantity in changes.items():
                if quantity:
                    side[price] = quantity
                else:
                    side.pop(price, None)
        self.applied.add(sha256)
        self.frames = [min(self.frames[0], frame), max(self.frames[1], frame)]
        self.state, self.reason, self.last = "SYNCED", None, m["last"]
        self.event_ms = m["event_ms"]
        self.received_ms = max(self.received_ms, received_ms)  # A buffered update means nothing before its snapshot.
        self.lineage = [self.lineage[0], sha256]
        self.updates, self.chain = self.updates + 1, digest([self.chain, sha256])
        self.check()

    def check(self):
        if len(self.bids) > MAX_LEVELS or len(self.asks) > MAX_LEVELS:
            self.clear("BOOK_LEVEL_CAP")
        elif not self.bids or not self.asks:
            self.clear("ONE_SIDED_BOOK")
        elif max(self.bids) >= min(self.asks):
            self.clear("CROSSED_BOOK")

    def top(self, depth):
        """Best levels per side, without any that lie beyond what the snapshot showed."""
        bids, asks = sorted(self.bids.items(), reverse=True)[:depth], sorted(self.asks.items())[:depth]
        return ([x for x in bids if self.bid_edge is None or x[0] >= self.bid_edge],
                [x for x in asks if self.ask_edge is None or x[0] <= self.ask_edge])


# Sealing and replay

def read_tape(path):
    """Header and frames of an external tape: tape.json with its frames.bin beside it."""
    path = safe_path(path)
    tape = strict_json(read_plain(path, MAX_FRAME_BYTES))
    closed(tape, "schema frames " + " ".join(HEADER))
    require(tape["schema"] == TAPE, "TAPE_VERSION")
    rows = tape["frames"]
    require(isinstance(rows, list) and 0 < len(rows) <= MAX_FRAMES, "FRAME_COUNT")
    for row in rows:
        closed(row, "envelope size sha256")
        require(type(row["size"]) is int and 0 <= row["size"] <= MAX_FRAME_BYTES, "FRAME_SIZE")
        u01.text(row["sha256"], u01.SHA256, "FRAME_HASH")
    data = path.with_name("frames.bin")
    total = sum(row["size"] for row in rows)
    require(total <= MAX_TOTAL_BYTES, "TOTAL_BYTES")
    require(file_size(data, MAX_TOTAL_BYTES) == total, "TAPE_SIZE_MISMATCH")

    def frames():
        with open(data, "rb") as handle:
            for row in rows:
                raw = handle.read(row["size"])
                require(hashlib.sha256(raw).hexdigest() == row["sha256"], "FRAME_HASH")
                yield row["envelope"], raw
    return {k: tape[k] for k in HEADER}, frames()


def write_new(path, *chunks):
    with open(path, "xb") as handle:
        for chunk in chunks:
            handle.write(chunk)
        handle.flush()
        os.fsync(handle.fileno())


class Admission:
    """Rules shared by sealing and replay, so a replay reaches the same verdicts or refuses."""

    def __init__(self, header):
        self.header, self.count, self.bytes, self.last_ms, self.seen = header, 0, 0, None, set()
        self.used = set()

    def verdict(self, e, raw, sha256):
        verify_envelope(e)
        require(isinstance(raw, bytes) and len(raw) <= MAX_FRAME_BYTES, "FRAME_SIZE")
        self.count, self.bytes = self.count + 1, self.bytes + len(raw)
        require(self.count <= MAX_FRAMES, "FRAME_COUNT")
        require(self.bytes <= MAX_TOTAL_BYTES, "TOTAL_BYTES")
        clock = e["receive_ms"]
        if clock is not None:
            require(self.header["start_ms"] <= clock <= self.header["end_ms"], "FRAME_OUTSIDE_WINDOW")
            require(self.last_ms is None or clock >= self.last_ms, "CLOCK_REGRESSION")
            self.last_ms = clock
        identity = digest([e, sha256])
        if identity in self.seen:
            return None, DUPLICATE
        self.seen.add(identity)
        self.used.add((e["channel"], e["symbol"]))
        message, refusal = parse_frame(e, raw)
        return message, refusal or ACCEPTED


def producer():
    return code_identity(__file__)


def seal(output, name, body, previous):
    manifest = {"schema": SEGMENT, "previous_sha256": previous, **body}
    manifest["content_sha256"] = digest(manifest)
    write_new(output / f"{name}.json", encoded(manifest))
    return manifest["content_sha256"]


def capture(header, frames, output):
    """Seal (envelope, original bytes) pairs from any finite source. Nothing appears at output until all is sealed."""
    safe_path(output)
    verify_header(header)
    output = new_output(output)
    partial = output.with_name(output.name + ".partial")
    require(u01.lookup(partial) is None, "UNSEALED_PARTIAL_EXISTS")
    partial.mkdir()  # Fails if another writer got here first.
    admission, segments, tally = Admission(header), [], {}
    rows, chunks, size, first_ms = [], [], 0, None

    def flush():
        nonlocal rows, chunks, size, first_ms
        name = f"segment-{len(segments):04d}"
        write_new(partial / f"{name}.bin", *chunks)
        sealed = seal(partial, name, {"capture_id": header["capture_id"], "index": len(segments), "bytes": size,
                                      "raw_sha256": hashlib.sha256(b"".join(chunks)).hexdigest(), "frames": rows},
                      segments[-1]["content_sha256"] if segments else None)
        segments.append({"name": name, "frames": len(rows), "bytes": size, "content_sha256": sealed})
        rows, chunks, size, first_ms = [], [], 0, None

    for e, raw in frames:
        require(isinstance(raw, bytes), "FRAME_SIZE")
        sha256 = hashlib.sha256(raw).hexdigest()
        _, verdict = admission.verdict(e, raw, sha256)
        clock = e["receive_ms"]
        if rows and (len(rows) == SEGMENT_FRAMES or size + len(raw) > SEGMENT_BYTES
                     or None not in (first_ms, clock) and clock - first_ms > SEGMENT_MS):
            flush()
        first_ms = clock if first_ms is None else first_ms
        rows.append({"envelope": dict(e), "size": len(raw), "sha256": sha256, "verdict": verdict})
        chunks.append(raw)
        size += len(raw)
        tally[verdict] = tally.get(verdict, 0) + 1
    require(admission.count > 0, "FRAME_COUNT")
    flush()
    claim = header["rights_claim"]
    state = rights_state(claim, header, admission.used)
    if state == "MALFORMED":  # Never copy unchecked outside text into evidence.
        header = {**header, "rights_claim": {"malformed": True}}
    result = {"schema": CAPTURE, "not_authority": True, "real_capture": NOT_AUTHORIZED, **header,
              "rights_state": state, "producer": producer(),
              "frames": admission.count, "bytes": admission.bytes, "verdicts": tally, "segments": segments}
    result["content_sha256"] = digest(result)
    write_new(partial / "capture.json", encoded(result))
    partial.rename(output)
    return result


def open_capture(path, expected_sha256):
    """The sealed manifest, bound to the hash the caller already holds, with no unlisted file beside it."""
    root = safe_path(path)
    u01.text(expected_sha256, u01.SHA256, "CAPTURE_ANCHOR_REQUIRED")
    require(not root.name.endswith(".partial"), "UNSEALED_PARTIAL")
    c = strict_json(read_plain(root / "capture.json", MAX_FRAME_BYTES))
    closed(c, "schema not_authority real_capture rights_state producer frames bytes verdicts segments content_sha256 "
              + " ".join(HEADER))
    require(c["schema"] == CAPTURE and c["not_authority"] is True and c["real_capture"] == NOT_AUTHORIZED,
            "CAPTURE_VERSION")
    require(digest({k: v for k, v in c.items() if k != "content_sha256"}) == c["content_sha256"], "CAPTURE_HASH")
    require(c["content_sha256"] == expected_sha256, "CAPTURE_ANCHOR_MISMATCH")
    verify_header({k: c[k] for k in HEADER})
    # The commit may move on; the parsing code may not, or old verdicts would be silently reinterpreted.
    require(c["producer"]["code_sha256"] == producer()["code_sha256"], "PRODUCER_CHANGED")
    require(isinstance(c["segments"], list) and 0 < len(c["segments"]) <= MAX_FRAMES, "SEGMENT_COUNT")
    names = {"capture.json"}
    for i, s in enumerate(c["segments"]):
        closed(s, "name frames bytes content_sha256")
        require(s["name"] == f"segment-{i:04d}", "SEGMENT_ORDER")
        names |= {s["name"] + ".json", s["name"] + ".bin"}
    with os.scandir(root) as entries:
        for n, entry in enumerate(entries):
            require(n < len(names) and entry.name in names, "UNEXPECTED_FILE")
    return c, root


def replay(c, root):
    """Yield (index, envelope, message, verdict, sha256, raw) in order, recomputing every hash and verdict.

    Totals are only proven when the last frame has been read, so use nothing before the generator ends.
    """
    admission, previous, tally, index = Admission({k: c[k] for k in HEADER}), None, {}, 0
    for i, listed in enumerate(c["segments"]):
        s = strict_json(read_plain(root / f"{listed['name']}.json", MAX_FRAME_BYTES))
        closed(s, "schema previous_sha256 capture_id index bytes raw_sha256 frames content_sha256")
        require(digest({k: v for k, v in s.items() if k != "content_sha256"}) == s["content_sha256"]
                == listed["content_sha256"], "SEGMENT_HASH")
        require(s["schema"] == SEGMENT and s["capture_id"] == c["capture_id"] and s["index"] == i
                and s["previous_sha256"] == previous, "SEGMENT_CHAIN")
        previous = s["content_sha256"]
        raw = read_plain(root / f"{listed['name']}.bin", SEGMENT_BYTES)
        require(hashlib.sha256(raw).hexdigest() == s["raw_sha256"], "SEGMENT_BYTES")
        require(len(raw) == s["bytes"] == listed["bytes"] and isinstance(s["frames"], list)
                and len(s["frames"]) == listed["frames"] <= SEGMENT_FRAMES, "SEGMENT_COUNT")
        offset = 0
        for row in s["frames"]:
            closed(row, "envelope size sha256 verdict")
            closed(row["envelope"], ENVELOPE)
            require(type(row["size"]) is int and row["size"] >= 0, "FRAME_SIZE")
            part = raw[offset:offset + row["size"]]
            offset += row["size"]
            require(hashlib.sha256(part).hexdigest() == row["sha256"], "FRAME_HASH")
            message, verdict = admission.verdict(row["envelope"], part, row["sha256"])
            require(verdict == row["verdict"], "VERDICT_MISMATCH")
            tally[verdict] = tally.get(verdict, 0) + 1
            yield index, row["envelope"], message, verdict, row["sha256"], part
            index += 1
        require(offset == len(raw), "SEGMENT_BYTES")
    require((index, admission.bytes, tally) == (c["frames"], c["bytes"], c["verdicts"]), "CAPTURE_COUNTS")
    require(c["rights_state"] == rights_state(c["rights_claim"], admission.header, admission.used), "RIGHTS_STATE")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--tape", required=True, help="external tape.json; frames.bin must be beside it")
    p.add_argument("--output", required=True, help="new external folder")
    args = p.parse_args(argv)
    try:
        # Judge both paths by form before the first one is looked up.
        output, tape = safe_path(args.output), safe_path(args.tape)
        header, frames = read_tape(tape)
        result = capture(header, frames, output)
        for _ in replay(*open_capture(output, result["content_sha256"])):
            pass
    except (Rejected, *BAD_INPUT) as exc:
        reason = str(exc) if isinstance(exc, Rejected) else "MALFORMED_OR_UNAVAILABLE_INPUT"
        print(json.dumps({"state": "HOLD", "reason": reason, "not_authority": True}))
        return 2
    clean = set(result["verdicts"]) <= {ACCEPTED, DUPLICATE}
    print(json.dumps({"state": "SEALED" if clean else "SEALED_WITH_REFUSALS", "real_capture": NOT_AUTHORIZED,
                      "content_sha256": result["content_sha256"], "frames": result["frames"],
                      "verdicts": result["verdicts"], "not_authority": True}))
    return 0 if clean else 3


if __name__ == "__main__":
    raise SystemExit(main())
