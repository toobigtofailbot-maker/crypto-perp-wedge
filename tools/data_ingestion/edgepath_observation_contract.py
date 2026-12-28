"""Closed contracts for offline USD-M public observations. Evidence only: nothing here grants rights or authority."""
from __future__ import annotations

import hashlib
import os
import re
from datetime import UTC, datetime
from decimal import Context, Decimal
from pathlib import Path

from tools.data_ingestion import ccxt_public_funding_adapter, m1_public_source_probe, perp_public_data_adapter
from tools.data_ingestion.perp_public_data_adapter import PerpPublicDataError, normalize_for_instrument
from tools.hermes.a1_shadow.contracts import Rejected, closed, digest, encoded, require, safe_text
from tools.research_advisory import a1_batch_review as u01

TAPE = "cpw_u02_public_tape_v1"
SEGMENT = "cpw_u02_public_segment_v1"
CAPTURE = "cpw_u02_public_capture_v1"
ELIGIBILITY = "cpw_u02_eligibility_snapshot_v1"
FIXTURE, EXTERNAL = "CONTROLLED_FIXTURE", "EXTERNAL_ARCHIVE"
NOT_AUTHORIZED = "REAL_PASSIVE_CAPTURE_NOT_AUTHORIZED"

MAX_FRAMES = 10_000
MAX_FRAME_BYTES = 4_000_000
MAX_TOTAL_BYTES = 256_000_000
MAX_WINDOW_MS = 7 * 86_400_000
SEGMENT_FRAMES = 2_000
SEGMENT_BYTES = 64_000_000
SEGMENT_MS = 3_600_000
CLOCK_SKEW_MS = 1_000
DEPTH_LIMITS = (5, 10, 20, 50, 100, 500, 1000)
METADATA_TTL_MS = 86_400_000
MAX_LISTED = 5_000
MATH = Context(prec=60)  # Never depend on the caller's decimal settings.

STEPS = {"15m": 900_000, "30m": 1_800_000, "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}
FUNDING_STEPS = {"1h": 3_600_000, "2h": 7_200_000, "4h": 14_400_000, "8h": 28_800_000}
KLINES = ("klines", "mark_klines", "index_klines", "premium_klines")
BOOK = ("depth_snapshot", "depth_delta", "disconnect")
CHANNELS = ("exchange_info", *KLINES, "funding", "premium_index", "book_ticker", *BOOK)
STREAMED = ("book_ticker", *BOOK)

SYMBOL = r"[A-Z0-9]{1,20}USDT"
IDENTIFIER = r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}"
SESSION = r"[A-Za-z0-9][A-Za-z0-9-]{0,31}"
ENVELOPE = "channel symbol interval start_ms end_ms limit send_ms receive_ms session"
BAD_INPUT = u01.BAD_INPUT

ELIGIBLE = "ELIGIBLE_FOR_REVIEW"
STATES = (ELIGIBLE, "UNSUPPORTED", "DELISTED", "SUSPENDED", "STALE", "UNKNOWN")
STATUS = {"TRADING": ELIGIBLE, "PENDING_TRADING": "SUSPENDED", "TRADING_HALT": "SUSPENDED",
          "PRE_DELIVERING": "DELISTED", "DELIVERING": "DELISTED", "DELIVERED": "DELISTED",
          "PRE_SETTLE": "DELISTED", "SETTLING": "DELISTED", "CLOSE": "DELISTED"}


def millisecond(value, reason="CLOCK"):
    require(type(value) is int and 0 < value < 4_102_444_800_000, reason)
    return value


def number(value, reason="NUMBER_FORM"):
    """Plain decimal text only: no exponent, separator, sign prefix or non-ASCII digit."""
    require(isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,24}(?:\.[0-9]{1,18})?", value) is not None, reason)
    return Decimal(value)


def positive(value, reason="NUMBER_FORM"):
    result = number(value, reason)
    require(result > 0, reason)
    return result


def plain(value):
    """One spelling per number, so equal inputs always give equal bytes."""
    text = format(value, "f")
    text = text.rstrip("0").rstrip(".") if "." in text else text
    return "0" if text in ("-0", "") else text


# Paths

def safe_path(value):
    """U01's text-only path rules, plus a fixed local volume. Nothing at the target is touched."""
    # shortcut: only Windows fixed volumes are proven local, add another platform when its mounts are proven.
    require(os.name == "nt", "PLATFORM_NOT_VERIFIED")
    path = u01.local_path(value)
    import ctypes
    require(ctypes.windll.kernel32.GetDriveTypeW(path.drive + "\\") == 3, "NOT_A_FIXED_VOLUME")
    return path


def new_output(value):
    """A path where nothing exists yet, in an existing folder that is not itself a sealed capture."""
    path = safe_path(value)
    require(u01.lookup(path) is None, "OUTPUT_EXISTS")
    require(u01.lookup(path.parent) is not None, "OUTPUT_PARENT_MISSING")
    require(not path.name.endswith(".partial"), "OUTPUT_NAME")
    for folder in path.parents:
        require(not folder.name.endswith(".partial") and u01.lookup(folder / "capture.json") is None,
                "OUTPUT_IN_SEALED_FOLDER")
    return path


def file_size(path, limit, reason="FILE_BOUND"):
    """Size of an ordinary local file that is not a link, a hardlink or online-only."""
    info = u01.lookup(path)
    u01.require_plain(info, reason)
    require(info.st_size <= limit, reason)
    return info.st_size


def code_identity(*extra):
    """Repository commit plus the hash of every module that can change these results."""
    identity = u01.validator_identity()  # Already covers the A1 reader, whose path rules are used here.
    for name in (__file__, perp_public_data_adapter.__file__, m1_public_source_probe.__file__,
                 ccxt_public_funding_adapter.__file__, *extra):
        identity["code_sha256"][Path(name).name] = hashlib.sha256(
            Path(name).read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    return identity


def read_plain(path, limit, reason="FILE_BOUND"):
    """All bytes of one ordinary local file, refused if it is linked, too large or changed while read."""
    size = file_size(path, limit, reason)
    with open(path, "rb") as handle:
        raw = handle.read(limit + 1)
    require(len(raw) == size, reason)
    return raw


# Tape and capture

def verify_envelope(e):
    closed(e, ENVELOPE)
    channel, symbol = e["channel"], e["symbol"]
    require(isinstance(channel, str) and channel in CHANNELS, "CHANNEL")
    if channel == "exchange_info":
        require(symbol is None, "REQUEST_BINDING")
    else:
        u01.text(symbol, SYMBOL, "REQUEST_BINDING")
    if channel in KLINES:
        require(isinstance(e["interval"], str) and e["interval"] in STEPS, "INTERVAL")
    elif channel == "funding":
        # The declared settlement schedule. None means it is not known.
        require(e["interval"] is None or isinstance(e["interval"], str) and e["interval"] in FUNDING_STEPS, "INTERVAL")
    else:
        require(e["interval"] is None, "INTERVAL")
    if channel in KLINES or channel == "funding":
        require(millisecond(e["start_ms"]) < millisecond(e["end_ms"]), "REQUEST_WINDOW")
        require(type(e["limit"]) is int and 1 <= e["limit"] <= 1500, "REQUEST_LIMIT")
    else:
        require(e["start_ms"] is e["end_ms"] is None, "REQUEST_WINDOW")
        # None means the requested depth is not known, so the snapshot counts as cut off at its last level.
        require(e["limit"] is None or channel == "depth_snapshot" and type(e["limit"]) is int
                and e["limit"] in DEPTH_LIMITS, "REQUEST_LIMIT")
    for key in ("send_ms", "receive_ms"):
        require(e[key] is None or millisecond(e[key]), "CLOCK")
    if None not in (e["send_ms"], e["receive_ms"]):
        require(e["send_ms"] <= e["receive_ms"], "CLOCK_ORDER")
    if channel in STREAMED:
        u01.text(e["session"], SESSION, "SESSION")
    else:
        require(e["session"] is None, "SESSION")
    return e


def verify_header(h):
    """Capture identity and window. Only controlled fixtures pass: no native grant verifier exists to consult."""
    closed(h, "capture_id mode rights_claim start_ms end_ms")
    u01.text(h["capture_id"], IDENTIFIER, "CAPTURE_ID")
    require(h["mode"] in (FIXTURE, EXTERNAL), "MODE")
    require(h["mode"] == FIXTURE, NOT_AUTHORIZED)
    require(millisecond(h["start_ms"]) < millisecond(h["end_ms"]) <= h["start_ms"] + MAX_WINDOW_MS, "CAPTURE_WINDOW")
    require(h["end_ms"] <= int(datetime.now(UTC).timestamp() * 1000), "FUTURE_CLOCK")
    return h


def proven_after(e, end_ms):
    """True when the request left after `end_ms` on any clock, so the answer cannot describe an unfinished period."""
    return e["send_ms"] is not None and e["send_ms"] > end_ms + CLOCK_SKEW_MS


def rights_state(claim, header, used):
    """Describe a supplied rights claim against the captured (channel, symbol) pairs. No outcome authorizes capture."""
    if claim is None:
        return "ABSENT"
    try:
        closed(claim, "grant_id issuer host channels symbols start_ms end_ms purpose retention_until_ms expires_ms revoked")
        for key in ("grant_id", "issuer", "host", "purpose"):
            u01.text(claim[key], IDENTIFIER, "CLAIM")
        for key in ("channels", "symbols"):
            u01.hashes(claim[key], r"[A-Za-z0-9_]{1,32}", "CLAIM")
        for key in ("start_ms", "end_ms", "retention_until_ms", "expires_ms"):
            millisecond(claim[key], "CLAIM")
        require(isinstance(claim["revoked"], bool), "CLAIM")
        safe_text(encoded(claim).decode())
    except BAD_INPUT:
        return "MALFORMED"
    if claim["revoked"]:
        return "REVOKED"
    if min(claim["expires_ms"], claim["retention_until_ms"]) <= header["end_ms"]:
        return "EXPIRED"
    if not claim["start_ms"] <= header["start_ms"] < header["end_ms"] <= claim["end_ms"] \
            or claim["host"] != "fapi.binance.com" \
            or any(c not in claim["channels"] or s is not None and s not in claim["symbols"] for c, s in used):
        return "OUT_OF_SCOPE"
    return "UNVERIFIED"


# Instruments

def trading_rules(record):
    """Exact price, quantity and notional filters, or a refusal."""
    filters = {}
    require(isinstance(record["filters"], list), "RULES_INVALID")
    for item in record["filters"]:
        require(isinstance(item, dict) and isinstance(item.get("filterType"), str)
                and item["filterType"] not in filters, "RULES_INVALID")
        filters[item["filterType"]] = item
    price, lot, notional = (filters.get(k, {}) for k in ("PRICE_FILTER", "LOT_SIZE", "MIN_NOTIONAL"))
    rules = {name: positive(source.get(key), "RULES_INVALID") for name, source, key in (
        ("tick_size", price, "tickSize"), ("step_size", lot, "stepSize"), ("min_quantity", lot, "minQty"),
        ("max_quantity", lot, "maxQty"), ("min_notional", notional, "notional"))}
    for size, precision in (("tick_size", "price_precision"), ("step_size", "quantity_precision")):
        places = record[precision]
        require(type(places) is int and 0 <= places <= 18
                and -rules[size].normalize().as_tuple().exponent <= places, "RULES_INVALID")
    require(rules["min_quantity"] <= rules["max_quantity"]
            and rules["min_quantity"] % rules["step_size"] == 0, "RULES_INVALID")
    return {**{k: plain(v) for k, v in rules.items()},
            "price_precision": record["price_precision"], "quantity_precision": record["quantity_precision"]}


def classify(name, rows, server_ms):
    """State and reason for one listed symbol. Eligible means eligible for review, never for trading."""
    row = rows[0]
    epoch = row.get("onboardDate")
    entry = {"symbol": name, "rows": len(rows), "state": "UNKNOWN", "reason": None,
             "contract_epoch": epoch if type(epoch) is int and 0 < epoch < 4_102_444_800_000 else None,
             "contract_identity": None, "rules": None}
    if len(rows) > 1:
        return {**entry, "contract_epoch": None, "reason": "DUPLICATE_SYMBOL"}
    try:
        record = normalize_for_instrument("exchange_metadata", {"serverTime": server_ms, "symbols": rows}, symbol=name) \
            if re.fullmatch(SYMBOL, name) else None
        if row.get("contractType") != "PERPETUAL":
            return {**entry, "state": "UNSUPPORTED", "reason": "CONTRACT_TYPE"}
        if not row.get("quoteAsset") == row.get("marginAsset") == "USDT":
            return {**entry, "state": "UNSUPPORTED", "reason": "QUOTE_OR_MARGIN_ASSET"}
        if record is None:
            return {**entry, "state": "UNSUPPORTED", "reason": "SYMBOL_FORM"}
        record = record[0]
        require(record["base_asset"] == name[:-4] and record["pair"] == name, "IDENTITY_CONFLICT")
        status = record["status"]
        require(isinstance(status, str) and status in STATUS, "UNRECOGNIZED_STATUS")
        if STATUS[status] != ELIGIBLE:
            return {**entry, "state": STATUS[status], "reason": status}
        require(entry["contract_epoch"] is not None and epoch <= server_ms, "CONTRACT_EPOCH")
        require(type(row.get("deliveryDate")) is int, "DELIVERY_DATE")
        if row["deliveryDate"] <= server_ms:
            return {**entry, "state": "DELISTED", "reason": "DELIVERY_DATE_PASSED"}
        rules = trading_rules(record)
    except Rejected as exc:
        return {**entry, "reason": str(exc)}
    except PerpPublicDataError:
        return {**entry, "reason": "NATIVE_REFUSED"}
    except BAD_INPUT:
        return {**entry, "reason": "MALFORMED_ENTRY"}
    identity = {"venue": "BINANCE_USDM", "symbol": name, "base": name[:-4], "quote": "USDT", "margin": "USDT",
                "contract_type": "PERPETUAL", "contract_epoch": epoch, "rules": rules}
    return {**entry, "state": ELIGIBLE, "rules": rules, "contract_identity": digest(identity)}


class Universe:
    """Every symbol seen in this capture. Nothing is claimed about listings before the first observation."""

    def __init__(self):
        self.entries, self.raw, self.snapshot, self.valid_until = {}, {}, None, 0

    def update(self, payload, index, sha256, receive_ms):
        """Apply one full listing. Returns symbols whose usable identity changed."""
        grouped, malformed = {}, 0
        for row in payload["symbols"]:
            if isinstance(row, dict) and isinstance(row.get("symbol"), str) and row["symbol"]:
                grouped.setdefault(row["symbol"], []).append(row)
            else:
                malformed += 1
        previous, self.entries, changed = self.entries, {}, set()
        for name in sorted(grouped):
            shown = name if re.fullmatch(r"[A-Z0-9_]{1,40}", name) \
                else "SHA256:" + hashlib.sha256(name.encode("utf-8", "surrogatepass")).hexdigest()
            entry, old = classify(name, grouped[name], payload["serverTime"]), previous.get(shown)
            same = old and old["contract_identity"] and old["contract_identity"] == entry["contract_identity"]
            known = old and old["contract_epoch"] == entry["contract_epoch"]
            self.entries[shown] = {**entry, "symbol": shown, "since_frame": old["since_frame"] if same else index,
                                   "first_seen_ms": old["first_seen_ms"] if known else receive_ms,
                                   "last_seen_ms": receive_ms}
            if not same:
                changed.add(shown)
        for name in sorted(set(previous) - set(self.entries)):
            self.entries[name] = {**previous[name], "rows": 0, "state": "DELISTED", "since_frame": index,
                                  "reason": "ABSENT_FROM_LATEST_LISTING", "contract_identity": None, "rules": None}
            changed.add(name)
        self.raw = {name: rows[0] for name, rows in grouped.items()}
        self.valid_until = payload["serverTime"] + METADATA_TTL_MS
        rows = [self.entries[k] for k in sorted(self.entries)]
        self.snapshot = {
            "schema": ELIGIBILITY, "frame": index, "source_sha256": sha256, "source_server_ms": payload["serverTime"],
            "observed_ms": receive_ms, "valid_until_ms": self.valid_until,
            "history_before_first_seen": "UNKNOWN", "scientific_admission": "UNKNOWN", "trade_eligibility": "NOT_GRANTED",
            "counts": {"listed_rows": len(payload["symbols"]), "malformed_rows": malformed, "entries": len(rows),
                       **{state: sum(r["state"] == state for r in rows) for state in STATES}},
            "entries": rows}
        self.snapshot["content_sha256"] = digest(self.snapshot)
        return changed
