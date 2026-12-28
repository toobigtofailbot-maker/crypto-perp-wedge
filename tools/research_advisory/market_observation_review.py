"""Turn a sealed public capture into one row per requested market, contract, clock and cutoff.

Manual, offline and noncanonical. Rows are evidence for review: never a score, an eligibility grant or a trade.
"""
from __future__ import annotations

import argparse
import json
from decimal import Decimal, localcontext

from tools.data_ingestion import edgepath_observation_capture as sealed
from tools.data_ingestion import m1_public_source_probe as m1
from tools.data_ingestion.ccxt_public_funding_adapter import FUNDING_INTERVAL_MS, FundingIngestError
from tools.data_ingestion.edgepath_observation_contract import (
    BAD_INPUT, CLOCK_SKEW_MS, ELIGIBLE, FUNDING_STEPS, KLINES, MATH, MAX_FRAME_BYTES, NOT_AUTHORIZED, STEPS,
    IDENTIFIER, Universe, code_identity, millisecond, new_output, number, plain, proven_after, read_plain, safe_path,
)
from tools.hermes.a1_shadow.contracts import Rejected, closed, digest, encoded, require, safe_text, utc, write_json

from . import a1_batch_review as u01

REQUEST = "cpw_u02_observation_request_v1"
BATCH = "cpw_u02_market_observation_batch_v1"
RECEIPT = "cpw_u02_observation_verification_v1"
FEATURES = "u02-features-v1"
FRESH_MS = {"quote": 10_000, "book": 10_000, "premium_index": 60_000}
DEPTH_LEVELS = 5
DISPOSITIONS = ("OBSERVED", "PARTIAL", "UNAVAILABLE", "REFUSED", "MISSING")
LABELS = ("KNOWN", "PENDING", "UNOBSERVED", "CENSORED", "INVALID")
A1_CLASSES = {"CONTROLLED_FIXTURE": ("CONTROLLED_FIXTURE", "SYNTHETIC_FIXTURE")}
NEVER_KNOWN = {name: {"state": "UNKNOWN", "reason": "NOT_IN_PUBLIC_MARKET_DATA", "value": None}
               for name in ("fee_rate", "slippage", "fill_quality")}


def verify_request(r):
    closed(r, "schema request_id capture_sha256 a1_observations_sha256 label_as_of_ms cells coverage")
    require(r["schema"] == REQUEST, "REQUEST_VERSION")
    u01.text(r["request_id"], IDENTIFIER, "REQUEST_ID")
    u01.text(r["capture_sha256"], u01.SHA256, "CAPTURE_ANCHOR_REQUIRED")
    if r["a1_observations_sha256"] is not None:
        u01.text(r["a1_observations_sha256"], u01.SHA256, "A1_ANCHOR")
    require(isinstance(r["cells"], list) and 1 <= len(r["cells"]) <= u01.MAX_CELLS, "CELL_COUNT")
    seen = set()
    for c in r["cells"]:
        closed(c, "symbol contract_epoch timeframe as_of_ms")
        u01.text(c["symbol"], r"[A-Z0-9_]{1,40}", "CELL_SYMBOL")
        u01.text(c["timeframe"], r"[0-9]{1,3}[mhdwM]", "CELL_TIMEFRAME")
        millisecond(c["contract_epoch"], "CONTRACT_EPOCH")
        require(millisecond(c["as_of_ms"], "CELL_CUTOFF") <= millisecond(r["label_as_of_ms"], "LABEL_CLOCK"),
                "LABEL_BEFORE_CUTOFF")
        # One contract per symbol, clock and cutoff: two epochs would be rival answers to the same question.
        seen.add((c["symbol"], c["timeframe"], c["as_of_ms"]))
    require(len(seen) == len(r["cells"]), "DUPLICATE_CELL")
    require(isinstance(r["coverage"], list) and len(r["coverage"]) <= u01.MAX_CELLS, "COVERAGE_COUNT")
    for w in r["coverage"]:
        closed(w, "symbol start_ms end_ms")
        u01.text(w["symbol"], r"[A-Z0-9]{1,20}USDT", "COVERAGE_SYMBOL")
        require(millisecond(w["start_ms"], "COVERAGE_WINDOW") < millisecond(w["end_ms"], "COVERAGE_WINDOW"),
                "COVERAGE_WINDOW")
    require(len({digest(w) for w in r["coverage"]}) == len(r["coverage"]), "DUPLICATE_COVERAGE")
    return r


# State known at a moment

def keep(store, key, value, received_ms, sha256):
    """Keep the first receipt of a fact. A later different version makes the fact unusable."""
    fact = {"value": value, "received_ms": received_ms, "sha256": sha256, "conflict": False}
    old = store.setdefault(key, fact)
    if old["value"].get("schedule", "") is None and value["schedule"] is not None \
            and {**old["value"], "schedule": 0, "native_grid": 0} == {**value, "schedule": 0, "native_grid": 0}:
        store[key] = {**fact, "conflict": old["conflict"]}  # Same settlement, now with its schedule known.
    elif value.get("schedule", "") is None:
        old["conflict"] |= (old["value"]["rate"], old["value"]["mark"]) != (value["rate"], value["mark"])
    elif old["value"] != value:
        old["conflict"] = True


def closed_bars(e, bars):
    """Bars proven closed: a later one follows, or the request left after the close. The exchange also returns the bar
    that is still forming."""
    return [bar for i, bar in enumerate(bars) if i + 1 < len(bars) or proven_after(e, bar["close_ms"])]


class Market:
    """Everything received so far for one contract identity. A changed identity starts an empty one."""

    def __init__(self, epoch, rules, floor, retired):
        """Live messages must be newer than `floor`: the contract start, or the listing that changed its rules."""
        self.epoch, self.floor, self.contested = epoch, floor, {}
        self.rules = {k: Decimal(v) for k, v in rules.items() if k in ("tick_size", "step_size")}
        self.bars, self.funding, self.latest, self.bad = {}, {}, {}, {}
        self.book = sealed.Book(retired)

    def grid(self, levels):
        for price, quantity in levels:
            require(price % self.rules["tick_size"] == 0 and quantity % self.rules["step_size"] == 0, "OFF_GRID_VALUE")

    def apply(self, index, e, message, sha256):
        """Take in one message. False when it was fine but added nothing usable."""
        channel, received = e["channel"], e["receive_ms"]
        require(channel == "disconnect" or e["session"] not in self.book.retired, "RETIRED_SESSION")
        if "event_ms" in message:
            require(message["event_ms"] >= self.floor, "BEFORE_CURRENT_CONTRACT")
        if channel in KLINES:
            require(all(b["open_ms"] >= self.epoch for b in message), "BEFORE_CONTRACT_EPOCH")
            store = self.bars.setdefault((channel, e["interval"]), {})
            done = closed_bars(e, message)
            for bar in done:
                keep(store, bar["open_ms"], bar, received, sha256)
            return bool(done)
        elif channel == "funding":
            require(all(x["settled_ms"] >= self.epoch for x in message), "BEFORE_CONTRACT_EPOCH")
            for event in message:
                keep(self.funding, event["settled_ms"], event, received, sha256)
        elif channel in ("premium_index", "book_ticker"):
            if channel == "book_ticker":
                self.grid([(message["bid"], message["bid_size"]), (message["ask"], message["ask_size"])])
            old = self.latest.get(channel)
            order = (message["event_ms"], message.get("update_id", 0))
            last = old and (old["value"]["event_ms"], old["value"].get("update_id", 0))
            if old and order < last:
                return False  # A late replay of an older state.
            # After a contradiction neither version is used again; only a newer event is.
            require(order > self.contested.get(channel, (0, 0)), "CONFLICTING_DUPLICATE")
            if old and order == last:
                if message != old["value"]:
                    self.contested[channel] = order
                    raise Rejected("CONFLICTING_DUPLICATE")
                old["session"] = e["session"]
                return False  # The same state again: the first receipt counts.
            self.latest[channel] = {"value": message, "received_ms": received, "sha256": sha256, "session": e["session"]}
        elif channel == "disconnect":
            if self.latest.get("book_ticker", {}).get("session") == e["session"]:
                del self.latest["book_ticker"]
            self.book.disconnect(e["session"])
        else:
            self.grid([*message["bids"].items(), *message["asks"].items()])
            take = self.book.snapshot if channel == "depth_snapshot" else self.book.delta
            take(message, e["session"], received, sha256, index)
        return True

    def refuse(self, e, reason):
        """A bad message makes its feed unusable until the next good one. A book needs a new snapshot."""
        if e["session"] in self.book.retired:
            return  # A straggler from a closed connection says nothing about the current one.
        if e["channel"] in ("depth_snapshot", "depth_delta", "disconnect"):
            self.book.clear(reason)
        else:
            self.bad[feed(e)] = reason


def feed(e):
    return (e["channel"], e["interval"]) if e["channel"] in KLINES else e["channel"]


class Timeline:
    """Apply frames in receipt order. A question about time T is asked before any frame received after T."""

    def __init__(self):
        self.universe, self.markets, self.listing_error = Universe(), {}, "NO_LISTING"
        self.tally = {"applied": 0, "refused": 0, "duplicate": 0, "no_receipt_time": 0, "not_bound": 0, "not_usable": 0}
        self.contested_ms, self.retired = 0, {}

    def step(self, index, e, message, verdict, sha256):
        if verdict == sealed.DUPLICATE:
            self.tally["duplicate"] += 1
            return
        listing, market = e["channel"] == "exchange_info", self.markets.get(e["symbol"])
        reason = None if verdict == sealed.ACCEPTED else verdict
        if e["receive_ms"] is None:  # It cannot be placed in time, so it may neither add nor remove anything.
            self.tally["no_receipt_time"] += 1
            return
        if reason is not None:
            self.tally["refused"] += 1
        elif listing:
            try:
                self.listing(index, e, message, sha256)
                self.tally["applied"] += 1
                return
            except Rejected as exc:
                reason = str(exc)
                self.tally["refused"] += 1
        elif market is None:
            self.tally["not_bound"] += 1  # No eligible contract to attach it to at that moment.
            if e["channel"] == "disconnect":
                self.retired.setdefault(e["symbol"], set()).add(e["session"])
            return
        else:
            try:
                usable = market.apply(index, e, message, sha256)
                if usable:
                    market.bad.pop(feed(e), None)
                self.tally["applied" if usable else "not_usable"] += 1
                return
            except Rejected as exc:
                reason = str(exc)
                self.tally["refused"] += 1
        if listing:
            self.listing_error = reason
        elif market is not None:
            market.refuse(e, reason)

    def listing(self, index, e, message, sha256):
        old, stated = self.universe.snapshot, message["serverTime"]
        require(stated > self.contested_ms, "CONFLICTING_LISTING")
        if old and stated == old["source_server_ms"] and sha256 != old["source_sha256"]:
            self.contested_ms = stated
            raise Rejected("CONFLICTING_LISTING")
        require(old is None or stated >= old["source_server_ms"], "LISTING_REGRESSED")
        before = set(self.universe.entries)
        for name in self.universe.update(message, index, sha256, e["receive_ms"]):
            self.markets.pop(name, None)
            entry = self.universe.entries[name]
            if entry["state"] == ELIGIBLE:
                self.markets[name] = Market(entry["contract_epoch"], entry["rules"],
                                            max(entry["contract_epoch"], stated if name in before else 0),
                                            self.retired.setdefault(name, set()))
        self.listing_error = None

    def contract(self, symbol, epoch, clock):
        """Disposition and reason when the requested contract cannot be observed, else its market."""
        if self.listing_error:
            return None, "UNAVAILABLE", self.listing_error, None
        entry = self.universe.entries.get(symbol)
        if clock > self.universe.valid_until:
            return entry, "UNAVAILABLE", "LISTING_STALE", None
        if entry is None:
            return None, "MISSING", "NOT_LISTED", None
        if entry["state"] != ELIGIBLE:
            return entry, "REFUSED", entry["reason"], None
        if self.universe.raw[symbol]["deliveryDate"] <= clock:
            return entry, "REFUSED", "DELIVERY_DATE_PASSED", None
        if entry["contract_epoch"] != epoch:
            return entry, "REFUSED", "CONTRACT_EPOCH_MISMATCH", None
        return entry, None, None, self.markets[symbol]


# Features

def missing(state, reason):
    return {"state": state, "reason": reason, "value": None, "unit": None, "event_ms": None, "received_ms": None,
            "source_sha256": []}


def known(value, unit, event_ms, *sources):
    return {"state": "KNOWN", "reason": None, "value": value, "unit": unit, "event_ms": event_ms,
            "received_ms": max(s["received_ms"] for s in sources), "source_sha256": sorted({s["sha256"] for s in sources})}


def ratio(change, base, scale=1):
    return plain((change / base * scale).quantize(Decimal("1e-12")))


def closed_bar(market, channel, timeframe, cutoff, back=0):
    """The last bar that had closed by the cutoff, or the reason it is not usable."""
    step = STEPS[timeframe]
    if (channel, timeframe) in market.bad:
        return None, missing("INVALID", market.bad[channel, timeframe])
    store = market.bars.get((channel, timeframe), {})
    fact = store.get(cutoff // step * step - step * (1 + back))
    if fact is None:
        return None, missing("STALE", "LAST_CLOSED_BAR_MISSING") if store else missing("UNKNOWN", "NO_USABLE_MESSAGE")
    if fact["conflict"]:
        return None, missing("INVALID", "CONFLICTING_BAR")
    return fact, None


def bar_features(market, timeframe, cutoff):
    last, problem = closed_bar(market, "klines", timeframe, cutoff)
    before, no_before = closed_bar(market, "klines", timeframe, cutoff, back=1)
    result = {"bar_return": problem or no_before, "bar_volume": problem}
    if last:
        close = last["value"]["close_ms"]
        result["bar_volume"] = known(plain(number(last["value"]["volume"])), "BASE_ASSET", close, last)
        if before:
            new, old = (number(x["value"]["close"]) for x in (last, before))
            result["bar_return"] = known(ratio(new - old, old), "FRACTION_CLOSE_TO_CLOSE", close, last, before)
    facts = {}
    for name, channel in (("mark", "mark_klines"), ("index", "index_klines"), ("premium", "premium_klines")):
        facts[name], problem = closed_bar(market, channel, timeframe, cutoff)
        fact = facts[name]
        result[f"{name}_bar_close"] = problem or known(
            plain(number(fact["value"]["close"])), "FRACTION" if name == "premium" else "USDT",
            fact["value"]["close_ms"], fact)
    mark, index = facts["mark"], facts["index"]
    if mark and index:
        price, base = (number(x["value"]["close"]) for x in (mark, index))
        result["mark_index_bar_basis"] = known(
            ratio(price - base, base, 10_000), "BPS", mark["value"]["close_ms"], mark, index)
    else:
        result["mark_index_bar_basis"] = result["index_bar_close" if mark else "mark_bar_close"]
    return result


def recent(market, channel, limit, cutoff):
    """The latest message of a feed when it is usable at the cutoff, else why not."""
    if channel in market.bad:
        return None, missing("INVALID", market.bad[channel])
    fact = market.latest.get(channel)
    if fact is None:
        return None, missing("UNKNOWN", "NO_USABLE_MESSAGE")
    if fact["value"]["event_ms"] > cutoff:
        return None, missing("UNKNOWN", "EVENT_AFTER_CUTOFF")
    if cutoff - fact["value"]["event_ms"] > limit:
        return None, missing("STALE", "OLDER_THAN_LIMIT")
    return fact, None


def quote_features(market, cutoff):
    fact, problem = recent(market, "book_ticker", FRESH_MS["quote"], cutoff)
    result = dict.fromkeys(("quote_spread", "quote_bid", "quote_ask", "quote_bid_size", "quote_ask_size",
                            "quote_receipt_delay"), problem)
    if fact:
        q = fact["value"]
        at = q["event_ms"]
        middle = (q["bid"] + q["ask"]) / 2
        delay = fact["received_ms"] - at
        result = {"quote_spread": known(ratio(q["ask"] - q["bid"], middle, 10_000), "BPS_OF_MID", at, fact),
                  "quote_bid": known(plain(q["bid"]), "USDT", at, fact),
                  "quote_ask": known(plain(q["ask"]), "USDT", at, fact),
                  "quote_bid_size": known(plain(q["bid_size"]), "BASE_ASSET", at, fact),
                  "quote_ask_size": known(plain(q["ask_size"]), "BASE_ASSET", at, fact),
                  # Exchange event to local receipt. The two clocks are not synchronized, so this is not latency.
                  "quote_receipt_delay": known(delay, "MS_UNSYNCHRONIZED_CLOCKS", at, fact) if delay >= 0
                  else missing("UNKNOWN", "CLOCK_SKEW")}
    return result


def book_features(market, cutoff):
    book, names = market.book, ("book_spread", f"book_bid_depth_{DEPTH_LEVELS}", f"book_ask_depth_{DEPTH_LEVELS}")
    if book.state != "SYNCED":
        unseen = book.reason in ("NO_USABLE_SNAPSHOT", "AWAITING_BRIDGE")
        return dict.fromkeys(names, missing("UNKNOWN" if unseen else "INVALID", book.reason))
    if book.event_ms > cutoff:
        return dict.fromkeys(names, missing("UNKNOWN", "EVENT_AFTER_CUTOFF"))
    if cutoff - book.event_ms > FRESH_MS["book"]:
        return dict.fromkeys(names, missing("STALE", "OLDER_THAN_LIMIT"))
    bids, asks = book.top(DEPTH_LEVELS)
    if not bids or not asks:  # The best price moved past the snapshot's edge.
        return dict.fromkeys(names, missing("UNKNOWN", "BEYOND_SNAPSHOT_RANGE"))
    sources = [{"received_ms": book.received_ms, "sha256": x} for x in book.lineage]
    middle = (bids[0][0] + asks[0][0]) / 2
    spread = known(ratio(asks[0][0] - bids[0][0], middle, 10_000), "BPS_OF_MID", book.event_ms, *sources)
    depth = [known(plain(sum(q for _, q in side)), "BASE_ASSET_DISPLAYED", book.event_ms, *sources)
             if len(side) == DEPTH_LEVELS else missing("UNKNOWN", "FEWER_LEVELS_SEEN_THAN_REQUESTED")
             for side in (bids, asks)]
    return dict(zip(names, (spread, *depth), strict=True))


def funding_features(market, cutoff):
    names = ("funding_realized_rate", "funding_settlement_mark")
    past = [t for t in market.funding if t <= cutoff]
    problem, event = None, None
    if "funding" in market.bad:
        problem = missing("INVALID", market.bad["funding"])
    elif not past:
        problem = missing("UNKNOWN", "NO_USABLE_MESSAGE")
    else:
        fact = market.funding[max(past)]
        event = fact["value"]
        if fact["conflict"]:
            problem = missing("INVALID", "CONFLICTING_SETTLEMENT")
        elif event["schedule"] is None:
            problem = missing("UNKNOWN", "SCHEDULE_UNKNOWN")  # It may not be the latest settlement.
        elif cutoff - event["settled_ms"] > FUNDING_STEPS[event["schedule"]] + CLOCK_SKEW_MS:
            problem = missing("STALE", "SETTLEMENT_MISSING")
    if problem:
        return {**dict.fromkeys(names, problem), "funding_schedule": event and event["schedule"],
                "native_m1_schedule": "UNKNOWN"}
    return {names[0]: known(plain(number(event["rate"])), "FRACTION_PER_SETTLEMENT", event["settled_ms"], fact),
            names[1]: known(plain(number(event["mark"])), "USDT", event["settled_ms"], fact) if event["mark"]
            else missing("UNKNOWN", "NOT_PROVIDED_BY_SOURCE"),
            "funding_schedule": event["schedule"],
            "native_m1_schedule": "SUPPORTED" if event["native_grid"] else "UNSUPPORTED"}


def premium_features(market, cutoff):
    fact, problem = recent(market, "premium_index", FRESH_MS["premium_index"], cutoff)
    names = ("mark_price", "index_price", "mark_index_basis", "funding_indicated_rate", "funding_next_settlement_ms")
    if problem:
        return dict.fromkeys(names, problem)
    p, at = fact["value"], fact["value"]["event_ms"]
    mark, index = number(p["mark"]), number(p["index"])
    indicated = p["next_funding_ms"] > cutoff
    return {"mark_price": known(plain(mark), "USDT", at, fact),
            "index_price": known(plain(index), "USDT", at, fact),
            "mark_index_basis": known(ratio(mark - index, index, 10_000), "BPS", at, fact),
            # Indicated by the exchange at that moment. Not a settlement and not a forecast made here.
            "funding_indicated_rate": known(plain(number(p["indicated_rate"])), "FRACTION_INDICATED_NOT_REALIZED", at, fact)
            if indicated else missing("STALE", "SETTLEMENT_PASSED"),
            "funding_next_settlement_ms": known(p["next_funding_ms"], "UTC_MS_SCHEDULED", at, fact)
            if indicated else missing("STALE", "SETTLEMENT_PASSED")}


def features(market, timeframe, cutoff):
    schedule = funding_features(market, cutoff)
    context = {k: schedule.pop(k) for k in ("funding_schedule", "native_m1_schedule")}
    values = {**bar_features(market, timeframe, cutoff), **quote_features(market, cutoff), **book_features(market, cutoff),
              **premium_features(market, cutoff), **schedule}
    return values, context


# Independent advisory

def load_a1(request, paths):
    """Rows recomputed by the merged U01 reader, or the reason no advisory can be trusted."""
    if request["a1_observations_sha256"] is None:
        require(paths is None, "A1_ANCHOR")
        return {}, "NOT_REQUESTED"
    require(paths is not None, "A1_PATHS_REQUIRED")
    try:
        batch = u01.load_verified(*paths)
        require(batch["content_sha256"] == request["a1_observations_sha256"], "A1_ANCHOR_MISMATCH")
    except Rejected as exc:
        return {}, str(exc)
    except BAD_INPUT:
        return {}, "A1_UNREADABLE"
    return {(c["symbol"], int(utc(c["as_of"]).timestamp() * 1000)): c for c in batch["cells"]}, None


def join_a1(cell, rows, problem, evidence_class):
    """Show the critic's own decision beside the exact matching hourly row. Market data never changes it."""
    base = {"state": "UNAVAILABLE", "reason": problem, "decision": None, "point_in_time": None, "row": None}
    if problem == "NOT_REQUESTED":
        return base
    if cell["timeframe"] != "1h":
        return {**base, "state": "NOT_APPLICABLE", "reason": "NONHOURLY_CLOCK"}
    if problem:
        return {**base, "state": "INVALID"}
    row = rows.get((cell["symbol"], cell["as_of_ms"]))
    if row is None:
        return {**base, "reason": "NO_EXACT_MATCH"}
    if row["contract_epoch"] != cell["contract_epoch"]:
        return {**base, "state": "INVALID", "reason": "CONTRACT_EPOCH_MISMATCH"}
    if row["evidence_class"] not in A1_CLASSES[evidence_class]:
        return {**base, "state": "INVALID", "reason": "EVIDENCE_CLASS_MISMATCH"}
    if row["observation"] is None:
        return {**base, "state": row["disposition"], "reason": row["reason"], "row": row}
    seen = row["observation"]
    return {"state": "JOINED", "reason": row["reason"], "decision": seen["decision"], "row": row,
            "point_in_time": row["evaluation_utc"] == row["as_of"] and not seen["source_observed_after_as_of"]}


# Rows and later labels

def observe_cell(cell, timeline):
    cutoff = cell["as_of_ms"]
    entry, disposition, reason, market = timeline.contract(cell["symbol"], cell["contract_epoch"], cutoff)
    if market and cell["timeframe"] not in STEPS:
        disposition, reason, market = "REFUSED", "UNSUPPORTED_TIMEFRAME", None
    values, context = features(market, cell["timeframe"], cutoff) if market else ({}, {})
    if market:
        ready = sum(v["state"] == "KNOWN" for v in values.values())
        disposition = "OBSERVED" if ready == len(values) else "PARTIAL" if ready else "UNAVAILABLE"
        reason = None if ready == len(values) else "SOME_FEATURES_NOT_KNOWN" if ready else "NO_FEATURE_KNOWN"
    listing, book = timeline.universe.snapshot, market and market.book
    sequence = book and {"state": book.state, "reason": book.reason, "session": book.session, "last_update_id": book.last,
                         "updates_since_snapshot": book.updates, "evidence_chain_sha256": book.chain,
                         "first_and_last_frame": book.frames}
    return {**cell, "disposition": disposition, "reason": reason,
            "contract": entry and {k: entry[k] for k in ("state", "reason", "contract_epoch", "contract_identity",
                                                         "since_frame", "first_seen_ms", "last_seen_ms")},
            "listing_sha256": listing and listing["content_sha256"],
            "scientific_admission": "UNKNOWN", "trade_eligibility": "NOT_GRANTED",
            **{"funding_schedule": None, "native_m1_schedule": "UNKNOWN", **context},
            "features": values, "unknown_costs": NEVER_KNOWN, "book_sequence": sequence}


def label_cell(row, timeline, clock):
    """What the next bar turned out to be, seen from a separate later clock. A raw fact, not a score."""
    label = {"observation_id": row["observation_id"], "candidate_id": None, "outcome_id": None, "state": "INVALID",
             "reason": "NO_ELIGIBLE_OBSERVATION", "as_of_ms": clock, "outcome": None, "bar_arrived_after_cutoff": None}
    if row["contract"] is None or not row["features"]:
        return label
    entry, _, reason, market = timeline.contract(row["symbol"], row["contract_epoch"], clock)
    if market is None or entry["since_frame"] != row["contract"]["since_frame"]:
        return {**label, "state": "CENSORED", "reason": reason or "CONTRACT_IDENTITY_CHANGED"}
    step, cutoff = STEPS[row["timeframe"]], row["as_of_ms"]
    store = market.bars.get(("klines", row["timeframe"]), {})
    opened = -(-cutoff // step) * step  # First bar that starts at or after the cutoff.
    decided, fact = store.get(cutoff // step * step - step), store.get(opened)
    label["bar_arrived_after_cutoff"] = decided["received_ms"] > cutoff if decided else None
    if opened + step > clock:
        return {**label, "state": "PENDING", "reason": "NEXT_BAR_NOT_CLOSED"}
    if fact is None:
        return {**label, "state": "UNOBSERVED", "reason": "NO_USABLE_NEXT_BAR"}
    if fact["conflict"]:
        return {**label, "reason": "CONFLICTING_BAR"}
    return {**label, "state": "KNOWN", "reason": None, "outcome": {
        "kind": "RAW_NEXT_CLOSED_BAR", "open_ms": opened, "close": plain(number(fact["value"]["close"])),
        "received_ms": fact["received_ms"], "source_sha256": fact["sha256"]}}


# Native M1 coverage

class SealedExchange:
    """Answers the native probe's two public methods from sealed bytes, only for the identical request."""

    def __init__(self):
        self.responses, self.used, self.facts = {}, [], {}

    def add(self, e, message, raw, sha256):
        # Compared here for every response, so a contract that is replaced or suspended does not hide a contradiction.
        funding = e["channel"] == "funding"
        store = self.facts.setdefault((e["symbol"], "funding" if funding else e["interval"]), {})
        for x in message if funding else closed_bars(e, message):
            keep(store, x["settled_ms" if funding else "open_ms"], x, e["receive_ms"], sha256)
        if proven_after(e, e["end_ms"]):  # Otherwise the last bar may still have been forming.
            key = (e["channel"], e["symbol"], e["interval"], e["start_ms"], e["end_ms"], e["limit"])
            self.responses.setdefault(key, {})[sha256] = raw

    def contradicted(self, window):
        return any(x["conflict"] for kind in ("funding", "15m", "1h")
                   for at, x in self.facts.get((window["symbol"], kind), {}).items()
                   if window["start_ms"] <= at < window["end_ms"])

    def answer(self, channel, interval, request):
        key = (channel, request["symbol"], interval, request["startTime"], request["endTime"], request["limit"])
        found = self.responses.get(key, {})
        if channel == "funding" and not found:
            require(not any(k[:2] == key[:2] and k[2] != "8h" for k in self.responses), "FUNDING_SCHEDULE_UNSUPPORTED")
        require(found, "NO_SEALED_RESPONSE")
        require(len(found) == 1, "CONFLICTING_RESPONSES")
        sha256, raw = next(iter(found.items()))
        self.used.append(sha256)
        return sealed.strict_json(raw)

    def fapiPublicGetKlines(self, request):  # noqa: N802 - the native probe calls this name
        return self.answer("klines", request["interval"], request)

    def fapiPublicGetFundingRate(self, request):  # noqa: N802
        return self.answer("funding", "8h", request)


def native_coverage(window, exchange, timeline, clock_ms):
    """Run the merged M1 probe and coverage check over sealed responses. Coverage is not science admission."""
    result = {**window, "state": "REFUSED", "reason": None, "clocks": None, "source_sha256": [], "as_of_ms": clock_ms,
              "point_in_time": False, "scientific_admission": "UNKNOWN"}
    exchange.used = []
    try:
        entry = timeline.universe.entries.get(window["symbol"])
        _, _, reason, _ = timeline.contract(window["symbol"], entry and entry["contract_epoch"], clock_ms)
        require(reason is None, reason)
        require(not exchange.contradicted(window), "CONFLICTING_EVIDENCE")
        require(window["start_ms"] >= entry["contract_epoch"], "BEFORE_CONTRACT_EPOCH")
        probe = m1.fetch_public_probe(exchange, exchange_info={"symbols": list(timeline.universe.raw.values())}, **window)
        clocks = {clock: m1.validate_public_coverage(symbol=window["symbol"], clock=clock, start_ms=window["start_ms"],
                                                     end_ms=window["end_ms"], klines=probe["klines"][clock],
                                                     funding=probe["funding_events"]) for clock in ("15m", "1h")}
    except Rejected as exc:
        return {**result, "reason": str(exc)}
    except FundingIngestError:
        aligned = window["start_ms"] % FUNDING_INTERVAL_MS == window["end_ms"] % FUNDING_INTERVAL_MS == 0
        return {**result, "reason": "NATIVE_PROBE_REFUSED" if aligned else "WINDOW_NOT_ON_8H_GRID"}
    except BAD_INPUT:
        return {**result, "reason": "MALFORMED_SOURCE"}
    return {**result, "state": "COVERED", "clocks": clocks, "source_sha256": sorted(set(exchange.used))}


# Entry points

def observe(request_path, capture_path, a1_paths=None):
    """Rebuild the whole batch from the sealed bytes. The same inputs always give the same bytes."""
    with localcontext(MATH):
        request_path, capture_path = safe_path(request_path), safe_path(capture_path)
        a1_paths = a1_paths and tuple(safe_path(p) for p in a1_paths)
        request = verify_request(sealed.strict_json(read_plain(request_path, MAX_FRAME_BYTES)))
        c, root = sealed.open_capture(capture_path, request["capture_sha256"])
        require(c["start_ms"] <= min(x["as_of_ms"] for x in request["cells"])
                and request["label_as_of_ms"] <= c["end_ms"], "CLOCK_OUTSIDE_CAPTURE")
        a1_rows, a1_problem = load_a1(request, a1_paths)
        timeline, exchange, listings = Timeline(), SealedExchange(), {}
        rows, labels, coverage = [None] * len(request["cells"]), [], []
        wanted, label_clock = {x["symbol"] for x in request["cells"]}, request["label_as_of_ms"]
        clocks = sorted({x["as_of_ms"] for x in request["cells"]})

        def answer(clock):
            for i, cell in enumerate(request["cells"]):
                if cell["as_of_ms"] == clock:
                    row = observe_cell(cell, timeline)
                    row.update(a1=join_a1(cell, a1_rows, a1_problem, c["mode"]), evidence_class=c["mode"],
                               real_capture=NOT_AUTHORIZED, rights_state=c["rights_state"], feature_version=FEATURES)
                    row["observation_id"] = digest(row)
                    rows[i] = row
            snapshot = timeline.universe.snapshot
            if snapshot:  # Full listings are large; `eligibility` returns the one with this hash.
                listings[snapshot["content_sha256"]] = {
                    "snapshot_sha256": snapshot["content_sha256"],
                    **{k: v for k, v in snapshot.items() if k not in ("entries", "content_sha256")},
                    "requested_entries": [x for x in snapshot["entries"] if x["symbol"] in wanted]}

        def finish():
            labels.extend(label_cell(row, timeline, label_clock) for row in rows)
            coverage.extend(native_coverage(w, exchange, timeline, label_clock) for w in request["coverage"])

        for index, e, message, verdict, sha256, raw in sealed.replay(c, root):
            if e["receive_ms"] is not None:
                while clocks and e["receive_ms"] > clocks[0]:
                    answer(clocks.pop(0))
                if not clocks and not labels and e["receive_ms"] > label_clock:
                    finish()
            timeline.step(index, e, message, verdict, sha256)
            if verdict == sealed.ACCEPTED and e["receive_ms"] is not None and e["channel"] in ("klines", "funding"):
                exchange.add(e, message, raw, sha256)
        for clock in clocks:
            answer(clock)
        if not labels:
            finish()
        counts = {name: sum(r["disposition"] == name for r in rows) for name in DISPOSITIONS}
        result = {
            "schema": BATCH, "not_authority": True, "current_recommendation": False, "strategy_eligibility": "UNKNOWN",
            "request_id": request["request_id"], "request_sha256": digest(request),
            "capture": {k: c[k] for k in ("capture_id", "mode", "rights_state", "real_capture", "content_sha256",
                                          "start_ms", "end_ms", "frames", "bytes", "verdicts", "segments")},
            "capture_producer": c["producer"], "validator": code_identity(sealed.__file__, __file__),
            "a1": {"observations_sha256": request["a1_observations_sha256"], "problem": a1_problem},
            "freshness_ms": FRESH_MS, "frames": timeline.tally,
            "counts": {"expected": len(rows), **counts},
            "label_counts": {name: sum(x["state"] == name for x in labels) for name in LABELS},
            "listings": [listings[k] for k in sorted(listings)], "cells": rows, "labels": labels,
            "native_m1_coverage": coverage}
        result["content_sha256"] = digest(result)
        safe_text(encoded(result).decode())
        return result


def load_verified(request_path, capture_path, batch_path, a1_paths=None):
    """Consumer entry point: the batch rebuilt from sealed bytes, or a refusal. Standalone JSON is never trusted."""
    paths = [safe_path(p) for p in (batch_path, request_path, capture_path)]
    claimed_bytes = read_plain(paths[0], MAX_FRAME_BYTES)
    claimed, rebuilt = sealed.strict_json(claimed_bytes), observe(*paths[1:], a1_paths)
    require(isinstance(claimed, dict) and claimed.get("schema") == BATCH, "BATCH_VERSION")
    require(claimed.get("validator") == rebuilt["validator"], "VALIDATOR_CHANGED")
    require(claimed_bytes == encoded(rebuilt), "BATCH_MISMATCH")
    return rebuilt


def listed_at(capture_path, expected_sha256, cutoff_ms):
    """Contract state from the sealed listings received by a cutoff."""
    timeline, late = Timeline(), False
    millisecond(cutoff_ms, "CELL_CUTOFF")
    c, root = sealed.open_capture(capture_path, expected_sha256)
    with localcontext(MATH):
        for index, e, message, verdict, sha256, _ in sealed.replay(c, root):  # Read to the end: only that proves the totals.
            late = late or e["receive_ms"] is not None and e["receive_ms"] > cutoff_ms
            if not late and e["channel"] == "exchange_info":
                timeline.step(index, e, message, verdict, sha256)
    return timeline


def eligibility(capture_path, expected_sha256, cutoff_ms):
    """The full versioned listing snapshot in force at a cutoff, with every entry and its reason."""
    timeline = listed_at(capture_path, expected_sha256, cutoff_ms)
    require(timeline.listing_error is None, timeline.listing_error)
    require(cutoff_ms <= timeline.universe.valid_until, "LISTING_STALE")
    return timeline.universe.snapshot


def instrument_definitions(capture_path, expected_sha256, cutoff_ms, symbols):
    """Original listing rows of eligible contracts at a cutoff, in the shape the native parser reads.

    Raises before returning anything if one symbol is not eligible, so nothing unsupported reaches that parser.
    """
    require(isinstance(symbols, (list, tuple)) and 0 < len(symbols) <= u01.MAX_CELLS
            and all(isinstance(s, str) for s in symbols) and len(set(symbols)) == len(symbols), "SYMBOLS")
    timeline = listed_at(capture_path, expected_sha256, cutoff_ms)
    for symbol in symbols:
        entry = timeline.universe.entries.get(symbol)
        _, _, reason, _ = timeline.contract(symbol, entry and entry["contract_epoch"], cutoff_ms)
        require(reason is None, reason)
    return {"server_time_ms": timeline.universe.snapshot["source_server_ms"],
            "listing_sha256": timeline.universe.snapshot["content_sha256"],
            "symbols": [timeline.universe.raw[s] for s in symbols]}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--request", required=True, help="external request naming the capture and advisory hashes")
    p.add_argument("--capture", required=True, help="sealed capture folder")
    p.add_argument("--a1-manifest", help="external U01 manifest")
    p.add_argument("--a1-observations", help="external U01 observation batch")
    p.add_argument("--verify", help="recompute this batch and write a receipt to --output")
    p.add_argument("--output", required=True, help="new external file")
    args = p.parse_args(argv)
    try:
        # Judge every supplied path by form before the first one is looked up.
        output, request, capture = (safe_path(x) for x in (args.output, args.request, args.capture))
        verify = None if args.verify is None else safe_path(args.verify)
        given = [x is not None for x in (args.a1_manifest, args.a1_observations)]
        require(given[0] == given[1], "A1_PATHS_REQUIRED")
        a1 = (safe_path(args.a1_manifest), safe_path(args.a1_observations)) if given[0] else None
        new_output(output)
        if verify is not None:
            batch = load_verified(request, capture, verify, a1)
            result = {"schema": RECEIPT, "not_authority": True, "reproduced": True,
                      "request_sha256": batch["request_sha256"],
                      "capture_sha256": batch["capture"]["content_sha256"], "batch_sha256": batch["content_sha256"],
                      "validator": batch["validator"], "counts": batch["counts"]}
            result["content_sha256"] = digest(result)
        else:
            result = observe(request, capture, a1)
        require(u01.lookup(output) is None, "OUTPUT_EXISTS")
        write_json(output, result)
    except (Rejected, *BAD_INPUT) as exc:
        reason = str(exc) if isinstance(exc, Rejected) else "MALFORMED_OR_UNAVAILABLE_INPUT"
        print(json.dumps({"state": "HOLD", "reason": reason, "not_authority": True}))
        return 2
    counts = result["counts"]
    complete = counts["OBSERVED"] == counts["expected"]
    print(json.dumps({"state": "WRITTEN" if complete else "WRITTEN_WITH_GAPS", "schema": result["schema"],
                      "content_sha256": result["content_sha256"], "counts": counts, "real_capture": NOT_AUTHORIZED,
                      "not_authority": True}))
    return 0 if complete else 3


if __name__ == "__main__":
    raise SystemExit(main())
