"""Closed, bounded external evidence contracts shared with the shadow reader."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
from datetime import UTC, datetime
from pathlib import Path

UPSTREAM_SHA = "c4544913a14ed3df5f1ed7b9e8483270ce20682a"
HERMES_SHA = "f97608f178d1ffeca59860195ab7da295f7c8e5f"
ACTIONS = {"RESEARCH", "SHADOW_RECOMMEND", "HOLD", "NO_OPPORTUNITY"}
ROLES = ("research-scout", "research-critic", "director")
MAX_BYTES = 4_000_000


class Rejected(ValueError):
    """Safe reason codes only: never interpolate rejected external values."""


def require(condition, reason):
    if not condition:
        raise Rejected(reason)


def safe_text(text):
    require(isinstance(text, str) and len(text.encode()) <= MAX_BYTES, "TEXT_BOUND")
    secret = re.search(
        r"(?i)(Bearer\s+\S{16,}|sk-[\w-]{16,}|gh[pousr]_[\w]{20,}|"
        r"BEGIN (?:RSA |OPENSSH )?PRIVATE KEY|(?:access_token|refresh_token)\s*[\"']?\s*:)" , text)
    require(not secret, "CREDENTIAL_TEXT")
    for key, value in os.environ.items():
        if re.search(r"TOKEN|SECRET|PASSWORD|API_KEY|DSN", key, re.IGNORECASE) and len(value) >= 8:
            require(value not in text, "COPIED_CREDENTIAL")
    # Model text is never dispatched. Reject instruction-like content at publication as well.
    require(not re.search(r"(?i)(https?://|file://|ignore (?:all |previous )?instructions|"
                          r"/fapi/v1/order|curl\s|powershell|tool[_ -]?exfil)", text), "UNTRUSTED_INSTRUCTION_OR_URL")
    return text


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def utc(value):
    require(isinstance(value, str) and value.endswith("Z"), "UTC_REQUIRED")
    try:
        result = datetime.fromisoformat(value)
    except ValueError:
        raise Rejected("UTC_REQUIRED") from None
    require(result.utcoffset().total_seconds() == 0, "UTC_REQUIRED")
    return result


def stamp(value):
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def closed(value, keys):
    require(isinstance(value, dict) and set(value) == set(keys.split()), "CLOSED_FIELDS")


def read_json(path):
    path = Path(path).absolute()
    check_path(path)
    require(path.is_file() and path.stat().st_nlink == 1 and path.stat().st_size <= MAX_BYTES, "FILE_BOUND")
    raw = path.read_bytes()
    require(len(raw) <= MAX_BYTES, "FILE_BOUND")
    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, "DUPLICATE_KEY")
            result[key] = value
        return result
    try:
        return json.loads(raw, object_pairs_hook=pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(Rejected("NONFINITE")))
    except (UnicodeError, json.JSONDecodeError):
        raise Rejected("INVALID_JSON") from None


def write_json(path, value):
    path = Path(path).absolute()
    check_path(path)
    require(not any((p / ".git").exists() for p in path.parents), "EXTERNAL_ONLY")
    raw = encoded(value)
    require(len(raw) <= MAX_BYTES, "FILE_BOUND")
    with path.open("xb") as handle:
        handle.write(raw)


def external_new(path):
    path = Path(path).absolute()
    require(not any((p / ".git").exists() for p in (path, *path.parents)), "EXTERNAL_ONLY")
    check_path(path)
    path.mkdir(parents=False, exist_ok=False)
    return path


def check_path(path):
    for p in (Path(path).absolute(), *Path(path).absolute().parents):
        if p.exists() or p.is_symlink():
            info = p.lstat()
            require(not p.is_symlink() and not (getattr(info, "st_file_attributes", 0)
                    & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 1024)), "PATH_INDIRECTION")


def verify_snapshot(s, expected_hash=None):
    closed(s, "schema symbol venue contract_type contract_epoch timeframe as_of bars funding sources unknowns synthetic")
    require(s["schema"] == "cpw_a1_snapshot_v1", "SNAPSHOT_VERSION")
    require(re.fullmatch(r"[A-Z0-9]{2,16}USDT", s["symbol"]) is not None, "SYMBOL")
    require(s["venue"] == "BINANCE_USDM" and s["contract_type"] == "PERPETUAL", "PERP_IDENTITY")
    require(s["timeframe"] == "1h" and isinstance(s["synthetic"], bool), "TIMEFRAME")
    cutoff = int(utc(s["as_of"]).timestamp() * 1000)
    require(type(s["contract_epoch"]) is int and 0 < s["contract_epoch"] <= cutoff, "CONTRACT_EPOCH")
    require(2 <= len(s["bars"]) <= 500 and 1 <= len(s["funding"]) <= 100, "SOURCE_OMISSION")
    last = -1
    for b in s["bars"]:
        require(isinstance(b, list) and len(b) == 7, "BAR_SHAPE")
        start, end = b[:2]
        require(type(start) is int and type(end) is int and start > last and end == start + 3599999,
                "BAR_ORDER_OR_INTERVAL")
        require(end < cutoff, "FUTURE_BAR")
        for number in b[2:]:
            require(isinstance(number, (float, int)) and not isinstance(number, bool)
                    and math.isfinite(number) and number >= 0, "BAR_VALUE")
        o, h, l, c, _ = b[2:]
        require(l <= min(o, c) <= max(o, c) <= h and l > 0, "BAR_OHLC")
        if last >= 0:
            require(start == last + 3600000, "BAR_GAP")
        last = start
    require(0 <= cutoff - s["bars"][-1][1] <= 3600000, "OHLCV_STALE")
    last = -1
    for f in s["funding"]:
        require(isinstance(f, list) and len(f) == 2 and type(f[0]) is int
                and last < f[0] <= cutoff and isinstance(f[1], (int, float))
                and math.isfinite(f[1]), "FUTURE_OR_INVALID_FUNDING")
        last = f[0]
    require(cutoff - last <= 9 * 3600000, "FUNDING_STALE")
    require(set(s["sources"]) == {"exchange_info", "klines", "funding"}, "SOURCE_OMISSION")
    for source in s["sources"].values():
        closed(source, "endpoint raw_sha256 observed_utc")
        require(source["endpoint"] in {"/fapi/v1/exchangeInfo", "/fapi/v1/klines", "/fapi/v1/fundingRate"}, "SOURCE_ENDPOINT")
        require(re.fullmatch(r"[0-9a-f]{64}", source["raw_sha256"]) is not None, "SOURCE_HASH")
        utc(source["observed_utc"])
    require(s["unknowns"] == ["mark", "open_interest", "order_book", "news", "strategy_eligibility", "confidence"], "UNKNOWNS")
    if expected_hash is not None:
        require(digest(s) == expected_hash, "ALTERED_SNAPSHOT")
    return s


def verify_batch(batch):
    closed(batch, "symbols as_of")
    symbols, times = batch["symbols"], batch["as_of"]
    require(isinstance(symbols, list) and len(symbols) == 3
            and all(isinstance(s, str) and re.fullmatch(r"[A-Z0-9]{2,16}USDT", s) for s in symbols)
            and len(set(symbols)) == 3 and {"BTCUSDT", "ETHUSDT"} <= set(symbols), "BATCH_SYMBOLS")
    require(isinstance(times, list) and len(times) == 2 and len(set(times)) == 2, "BATCH_ASOF")
    require(all(utc(t) <= datetime.now(UTC) for t in times), "FUTURE_ASOF")
    return batch


def verify_report(r):
    closed(r, "action rationale dissent unknowns evidence_refs novelty history_refs confidence not_authority")
    require(r["action"] in ACTIONS and r["not_authority"] is True and r["confidence"] is None, "REPORT_AUTHORITY")
    for key in ("rationale", "novelty"):
        require(isinstance(r[key], str) and 1 <= len(r[key]) <= 12000, "REPORT_TEXT")
        safe_text(r[key])
    for key in ("dissent", "unknowns", "evidence_refs", "history_refs"):
        require(isinstance(r[key], list) and len(r[key]) <= 40, "REPORT_LIST")
        for item in r[key]:
            safe_text(item)
    require(bool(r["evidence_refs"]) and bool(r["unknowns"]), "REPORT_EVIDENCE")
    return r
