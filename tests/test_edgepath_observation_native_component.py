"""Pinned Nautilus types built from sealed listing bytes. Instruments and quotes only: no node, order, account or network."""
from __future__ import annotations

import asyncio
import copy
import json
import os
from decimal import Decimal

import pytest

from tests.test_edgepath_observation_capture import EPOCH, SOURCE, START, T, Tape, listed, no_network
from tools.data_ingestion.edgepath_observation_capture import open_capture, replay
from tools.hermes.a1_shadow.contracts import Rejected
from tools.research_advisory import market_observation_review as obs

nautilus = pytest.importorskip("nautilus_trader", reason="pinned Nautilus is not installed here")
pytestmark = pytest.mark.skipif(os.name != "nt", reason="only Windows fixed volumes are supported")
__all__ = ["no_network"]

from src.execution import nautilus_native_backend as backend  # noqa: E402
from src.execution import nautilus_portfolio_contract as pinned  # noqa: E402
from tools.nautilus_adapter import binance_usdm_public_probe as probe  # noqa: E402

SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]


@pytest.fixture(scope="module", autouse=True)
def loop():
    """Windows opens a local socket pair for a new loop, so make it before the per-test network guard is armed."""
    made = asyncio.new_event_loop()
    yield made
    made.close()


@pytest.fixture
def build(loop):
    return lambda source, symbols: loop.run_until_complete(backend._portfolio_instruments(source, symbols))


@pytest.fixture
def capture(tmp_path):
    rows = [listed(s) for s in SYMBOLS] + [listed("BTCUSDC", quoteAsset="USDC", marginAsset="USDC"), listed("XRPUSDT", filters=[])]
    tape = Tape().listing(rows, START + 10).premium("BTCUSDT", T).quote("BTCUSDT", T)
    return tmp_path / "capture", tape.seal(tmp_path / "capture")["content_sha256"]


def test_pinned_version():
    assert nautilus.__version__ == "1.231.0"


def test_sealed_definitions_become_native_perpetuals(capture, build):
    from nautilus_trader.model.instruments import CryptoPerpetual
    source = obs.instrument_definitions(*capture, T, SYMBOLS)
    built = build(source, SYMBOLS)
    assert list(built) == SYMBOLS
    for row in source["symbols"]:
        native, local = built[row["symbol"]]
        filters = {f["filterType"]: f for f in row["filters"]}
        for item, venue in ((native, "BINANCE"), (local, "CPWSIM")):
            assert isinstance(item, CryptoPerpetual) and str(item.id) == f"{row['symbol']}-PERP.{venue}"
            assert item.base_currency.code == row["baseAsset"] and not item.is_inverse
            assert item.quote_currency.code == item.settlement_currency.code == "USDT"
            assert item.price_increment.as_decimal() == Decimal(filters["PRICE_FILTER"]["tickSize"])
            assert item.size_increment.as_decimal() == Decimal(filters["LOT_SIZE"]["stepSize"])
            assert item.min_quantity.as_decimal() == Decimal(filters["LOT_SIZE"]["minQty"])


@pytest.mark.parametrize("symbol,reason", [("BTCUSDC", "QUOTE_OR_MARGIN_ASSET"), ("XRPUSDT", "RULES_INVALID"), ("DOGEUSDT", "NOT_LISTED")])
def test_unsupported_contract_never_reaches_the_native_parser(capture, build, symbol, reason):
    reached = []

    def chain(symbols):
        source = obs.instrument_definitions(*capture, T, symbols)
        reached.append(symbols)
        return build(source, symbols)

    assert list(chain(["BTCUSDT"])) == ["BTCUSDT"]
    with pytest.raises(Rejected, match=reason):
        chain(["BTCUSDT", symbol])
    assert reached == [["BTCUSDT"]]


@pytest.mark.parametrize("change", [{"status": "CLOSE"}, {"marginAsset": "BTC"}, {"baseAsset": "ETH"}, {"contractType": "CURRENT_QUARTER"}])
def test_definition_changed_after_the_seal_is_refused_natively(capture, build, change):
    source = obs.instrument_definitions(*capture, T, ["BTCUSDT"])
    source["symbols"][0].update(change)
    with pytest.raises(ValueError, match="wrong source instrument"):
        build(source, ["BTCUSDT"])


def test_native_transport_guard_is_live(no_network):
    """Control: the offline client given to the native provider refuses, and a raw socket is caught by the fixture."""
    import socket
    with pytest.raises(Exception):  # noqa: B017 - the protected module chooses the type
        backend.refuse_before_send()
    with pytest.raises(OSError, match="NETWORK_DENIED"):
        socket.create_connection(("127.0.0.1", 9))
    no_network.clear()


def test_sealed_quote_and_mark_pass_the_existing_native_projection(capture, build):
    """The projection's scope is BTCUSDT only. This proves type compatibility, not a feed or a simulation."""
    from nautilus_trader.adapters.binance.futures.types import BinanceFuturesMarkPriceUpdate
    from nautilus_trader.model.data import QuoteTick
    from nautilus_trader.model.objects import Price, Quantity
    native, _ = build(obs.instrument_definitions(*capture, T, ["BTCUSDT"]), ["BTCUSDT"])["BTCUSDT"]
    messages = {e["channel"]: (m, e["receive_ms"] * 1_000_000) for _, e, m, *_ in replay(*open_capture(*capture))}
    quote, received = messages["book_ticker"]
    tick = QuoteTick(native.id, Price.from_str(str(quote["bid"])), Price.from_str(str(quote["ask"])),
                     Quantity.from_str(str(quote["bid_size"])), Quantity.from_str(str(quote["ask_size"])),
                     quote["event_ms"] * 1_000_000, received)
    row = probe.observation_projection(tick, received)
    assert (row["kind"], Decimal(row["bid"]), Decimal(row["ask"])) == ("quote", quote["bid"], quote["ask"])
    mark, received = messages["premium_index"]
    update = BinanceFuturesMarkPriceUpdate(
        instrument_id=native.id, mark=Price.from_str(mark["mark"]), index=Price.from_str(mark["index"]),
        estimated_settle=Price.from_str(mark["index"]), funding_rate=Decimal(mark["indicated_rate"]),
        next_funding_ns=mark["next_funding_ms"] * 1_000_000, ts_event=mark["event_ms"] * 1_000_000, ts_init=received)
    row = probe.observation_projection(update, received)
    assert (row["kind"], Decimal(row["mark"]), Decimal(row["index"])) == ("mark", Decimal(mark["mark"]), Decimal(mark["index"]))
    with pytest.raises(ValueError, match="stale"):
        probe.observation_projection(tick, received + 11_000_000_000)


def test_pinned_execution_fixture_is_untouched_and_not_impersonated(capture):
    """U02 output has its own shape and hash. It cannot stand in for the frozen, test-only execution source."""
    before = copy.deepcopy(SOURCE)
    source = obs.instrument_definitions(*capture, T, ["BTCUSDT"])
    assert set(source) == {"server_time_ms", "listing_sha256", "symbols"} and "public_response_sha256" not in source
    assert source["symbols"][0]["onboardDate"] == EPOCH != SOURCE["symbols"][0]["onboardDate"]
    assert json.loads(pinned.SOURCE.read_bytes()) == before
