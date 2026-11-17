"""Read-only public USD-M capture. No supplied URLs, redirects, auth or live fallback."""
from __future__ import annotations

import argparse
import hashlib
import json
from datetime import UTC, datetime
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, build_opener

from .contracts import (
    check_path,
    digest,
    external_new,
    read_json,
    require,
    stamp,
    utc,
    verify_batch,
    verify_snapshot,
    write_json,
)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError("SOURCE_REDIRECT_DENIED")


def public_get(endpoint, parameters):
    require(endpoint in {"/fapi/v1/exchangeInfo", "/fapi/v1/klines", "/fapi/v1/fundingRate"}, "SOURCE_ENDPOINT")
    url = "https://fapi.binance.com" + endpoint + "?" + urlencode(parameters)
    with build_opener(ProxyHandler({}), HTTPSHandler(), NoRedirect()).open(url, timeout=30) as response:
        raw = response.read(4_000_001)
    require(len(raw) <= 4_000_000, "SOURCE_BOUND")
    return json.loads(raw), raw


def capture(symbol, as_of, admitted, fetch=public_get):
    require(symbol in admitted, "UNSUPPORTED_SYMBOL")
    cutoff = int(utc(as_of).timestamp() * 1000)
    require(cutoff <= int(datetime.now(UTC).timestamp() * 1000), "FUTURE_ASOF")
    requests = {
        "exchange_info": ("/fapi/v1/exchangeInfo", {}),
        "klines": ("/fapi/v1/klines", {"symbol": symbol, "interval": "1h", "endTime": cutoff - 1,
                                      "startTime": cutoff - 240 * 3600000, "limit": 240}),
        "funding": ("/fapi/v1/fundingRate", {"symbol": symbol, "endTime": cutoff,
                                           "startTime": cutoff - 72 * 3600000, "limit": 100}),
    }
    data, sources, raws = {}, {}, {}
    for name, (endpoint, parameters) in requests.items():
        data[name], raws[name] = fetch(endpoint, parameters)
        sources[name] = {"endpoint": endpoint, "raw_sha256": hashlib.sha256(raws[name]).hexdigest(),
                         "observed_utc": stamp(datetime.now(UTC))}
    matches = [v for v in data["exchange_info"]["symbols"] if v["symbol"] == symbol]
    require(len(matches) == 1, "SYMBOL_SOURCE")
    instrument = matches[0]
    require(instrument["contractType"] == "PERPETUAL" and instrument["quoteAsset"] == "USDT"
            and instrument["marginAsset"] == "USDT", "PERP_IDENTITY")
    require(all(f["symbol"] == symbol for f in data["funding"]), "WRONG_FUNDING_SYMBOL")
    s = {"schema": "cpw_a1_snapshot_v1", "symbol": symbol, "venue": "BINANCE_USDM",
         "contract_type": "PERPETUAL", "contract_epoch": instrument["onboardDate"],
         "timeframe": "1h", "as_of": as_of,
         "bars": [[int(b[0]), int(b[6]), *map(float, b[1:6])] for b in data["klines"] if int(b[6]) < cutoff],
         "funding": [[int(f["fundingTime"]), float(f["fundingRate"])] for f in data["funding"]],
         "sources": sources, "unknowns": ["mark", "open_interest", "order_book", "news", "strategy_eligibility", "confidence"],
         "synthetic": False}
    return verify_snapshot(s), raws


def recheck_raw(snapshot, directory):
    """Re-derive normalized fields from original endpoint bytes, not hash labels alone."""
    from pathlib import Path
    observed = {}
    verify_snapshot(snapshot)
    for name, receipt in snapshot["sources"].items():
        path = Path(directory) / (name + ".raw.json")
        check_path(path)
        require(path.stat().st_nlink == 1 and path.stat().st_size <= 4_000_000, "RAW_SOURCE_BOUND")
        with path.open("rb") as handle:
            raw = handle.read(4_000_001)
        require(len(raw) <= 4_000_000 and hashlib.sha256(raw).hexdigest() == receipt["raw_sha256"], "RAW_SOURCE_HASH")
        observed[receipt["endpoint"]] = (json.loads(raw), raw)
    rebuilt, _ = capture(snapshot["symbol"], snapshot["as_of"], [snapshot["symbol"]],
                         lambda endpoint, _: observed[endpoint])
    rebuilt["sources"] = snapshot["sources"]
    require(digest(rebuilt) == digest(snapshot), "NORMALIZATION_MISMATCH")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--config", required=True)
    p.add_argument("--output", required=True)
    args = p.parse_args()
    config = verify_batch(read_json(args.config))
    out = external_new(args.output)
    for symbol in config["symbols"]:
        for n, as_of in enumerate(config["as_of"]):
            target = out / f"{symbol}-{n}"
            target.mkdir()
            try:
                snapshot, raws = capture(symbol, as_of, config["symbols"])
                for name, raw in raws.items():
                    (target / (name + ".raw.json")).write_bytes(raw)
                write_json(target / "snapshot.json", snapshot)
                recheck_raw(snapshot, target)
            except Exception as exc:
                write_json(target / "HOLD.json", {"state": "HOLD", "reason": type(exc).__name__, "not_authority": True})
                raise


if __name__ == "__main__":
    main()
