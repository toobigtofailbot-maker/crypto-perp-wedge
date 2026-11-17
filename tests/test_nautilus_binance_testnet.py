"""B1 DEMO offline native integration. Fixtures never qualify physical access."""
import asyncio
from decimal import Decimal as D
import json
import os
from pathlib import Path
import time

import pytest

from src.execution import nautilus_binance_testnet as b1
from tools.nautilus_adapter.binance_testnet_runner import offline_session, proof, submit_offline

CONFIG = {"profile": b1.PROFILE, "trader_id": "CPWB1-000000000001", "symbols": ["BTCUSDT", "ETHUSDT"]}


def receipt(name, data):
    if os.environ.get("CPW_B1_EVIDENCE"):
        p = Path(os.environ["CPW_B1_EVIDENCE"]) / (name + ".json")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, default=str, indent=2))


async def drain():
    for _ in range(20):
        await asyncio.sleep(0)


@pytest.mark.parametrize("config", [{}, {**CONFIG, "profile": None},
    {**CONFIG, "profile": "NONCAPITAL_BINANCE_USDM_TESTNET"},
    {**CONFIG, "environment": "LIVE"}, {**CONFIG, "environment": "DEMO"},
    {**CONFIG, "base_url_http": b1.URLS["rest"]}, {**CONFIG, "api_key": "UNAPPROVED"},
    {**CONFIG, "proxy_url": "http://localhost"}, {**CONFIG, "symbols": ["BTCUSDT"]},
    {**CONFIG, "symbols": ["BTCUSDT", "BTCUSDT"]}, {**CONFIG, "trader_id": "FOREIGN-001"}])
def test_profile_refuses_before_factory(config, monkeypatch):
    monkeypatch.setattr(b1, "native_routes", lambda: pytest.fail("native access before validation"))
    with pytest.raises(ValueError):
        b1.offline_config(config)


@pytest.mark.parametrize("permit", [None, {}, {"approved": True}, "Karl approved"])
def test_unsigned_physical_request_never_reads_credentials_or_builds(permit, monkeypatch):
    monkeypatch.setattr(b1, "native_routes", lambda: pytest.fail("private path reached native configuration"))
    with pytest.raises(PermissionError, match="exact owner action permit"):
        b1.physical_node(CONFIG, permit)


def test_demoonly_resolver_and_config():
    pytest.importorskip("nautilus_trader")
    from nautilus_trader.adapters.binance.common.enums import BinanceEnvironment as E, BinanceAccountType as A
    config = b1.offline_config(CONFIG)
    assert b1.native_routes() == b1.URLS
    for c in [config.data_clients["BINANCE"], config.exec_clients["BINANCE"]]:
        assert c.environment is E.DEMO and c.account_type is A.USDT_FUTURES and not c.us
        assert c.base_url_http is c.base_url_ws is c.proxy_url is None
        assert getattr(c, "base_url_ws_stream", None) is None
    c = config.exec_clients["BINANCE"]
    assert c.use_reduce_only and not c.use_trade_lite and not c.use_position_ids
    assert c.futures_leverages is c.futures_margin_types is None


@pytest.mark.parametrize("symbols", [["BTCUSDT", "ETHUSDT"], ["BTCUSDT", "ETHUSDT", "SOLUSDT"]])
def test_real_factory_private_startup_one_account_and_native_reports(symbols, monkeypatch):
    pytest.importorskip("nautilus_trader")
    from nautilus_trader.adapters.binance import factories
    counts = {"data": 0, "exec": 0}
    for key, factory in [("data", factories.BinanceLiveDataClientFactory), ("exec", factories.BinanceLiveExecClientFactory)]:
        original = factory.create
        def trace(*args, _key=key, _original=original, **kwargs):
            counts[_key] += 1
            return _original(*args, **kwargs)
        monkeypatch.setattr(factory, "create", staticmethod(trace))
    result = asyncio.run(proof({**CONFIG, "symbols": symbols}))
    assert counts == {"data": 1, "exec": 1}
    assert result["native_client"] == "BinanceFuturesExecutionClient"
    assert result["native_node"] == "TradingNode" and result["one_way"]
    assert result["instruments"] == sorted(s + "-PERP.BINANCE" for s in symbols)
    assert len(result["accounts"]) == 1 and result["startup_mass_status"] is not None
    assert result["physical"] == "NOT_EXECUTED" and result["funding_cash"]["value"] is None
    assert {r["route"] for r in result["transport"]} >= {"exchangeInfo", "account", "dual", "positionRisk", "listenKey"}
    receipt("startup-" + str(len(symbols)), {**result, "factory_invocations": counts})


async def submit(state, symbol, quantity, side="BUY", reduce_only=False):
    from nautilus_trader.core.uuid import UUID4
    from nautilus_trader.execution.messages import SubmitOrder
    from nautilus_trader.model.enums import OrderSide
    from nautilus_trader.model.identifiers import InstrumentId
    instrument = state.node.kernel.cache.instrument(InstrumentId.from_str(symbol + "-PERP.BINANCE"))
    factory = state.strategy.order_factory
    order = factory.market(instrument.id, OrderSide.BUY if side == "BUY" else OrderSide.SELL,
                           instrument.make_qty(quantity), reduce_only=reduce_only)
    state.node.kernel.cache.add_order(order)
    command = SubmitOrder(trader_id=state.node.trader_id, strategy_id=order.strategy_id,
        order=order, command_id=UUID4(), ts_init=state.node.kernel.clock.timestamp_ns())
    await state.client._submit_order(command)
    await drain()
    return order


def update(state, order, *, kind="NEW", status="NEW", last="0", cumulative="0", trade=0,
           venue_id=101, price="60000.00", commission="0", maker=False):
    now = time.time_ns() // 1_000_000
    inner = dict(s=order.instrument_id.symbol.value.replace("-PERP", ""), c=str(order.client_order_id),
        S=order.side.name, o="MARKET", f="GTC", q=str(order.quantity), p="0", ap=price,
        x=kind, X=status, i=venue_id, l=last, z=cumulative, L=price, N="USDT", n=commission,
        T=now, t=trade, b="0", a="0", m=maker, R=order.is_reduce_only, wt="CONTRACT_PRICE",
        ot="MARKET", ps="BOTH", pP=False, si=0, ss=0, rp="0", gtd=0)
    raw = json.dumps({"e": "ORDER_TRADE_UPDATE", "E": now, "T": now, "o": inner}).encode()
    state.transport.socket.handler(raw)
    return raw


def test_two_symbol_native_submit_partial_fills_duplicates_and_account():
    pytest.importorskip("nautilus_trader")
    from nautilus_trader.model.data import QuoteTick

    async def run():
        async with offline_session(CONFIG) as s:
            instruments = {i.base_currency.code: i for i in s.client._instrument_provider.list_all()}
            for idx, (symbol, qty, half, price, fee) in enumerate([
                ("BTCUSDT", "0.010", "0.005", "60000.00", "0.12"),
                ("ETHUSDT", "0.10", "0.05", "3000.00", "0.06")]):
                now = time.time_ns()
                quotes = {}
                for base, px in [("BTC", "60000"), ("ETH", "3000")]:
                    i = instruments[base]
                    p, depth = i.make_price(px), i.make_qty(2)
                    quotes[str(i.id)] = QuoteTick(i.id, p, p, depth, depth, now, now)
                order = submit_offline(s, {"request_id": f"entry-{idx}",
                    "instrument_id": symbol + "-PERP.BINANCE", "target_qty": qty}, quotes,
                    now_ns=now, limits=dict(order_cap="700", gross_cap="950", net_cap="950",
                                           fee_reserve="0.001"), reference=(price, now))
                await drain()
                assert order.status.name == "SUBMITTED"
                update(s, order, venue_id=101+idx, price=price)
                await drain()
                assert order.status.name == "ACCEPTED"
                raw = update(s, order, kind="TRADE", status="PARTIALLY_FILLED", last=half,
                    cumulative=half, trade=500+idx*10, venue_id=101+idx, price=price, commission=fee, maker=True)
                await drain()
                assert order.status.name == "PARTIALLY_FILLED"
                s.client._handle_user_ws_message(raw)
                await drain()
                assert order.filled_qty.as_decimal() == D(half)
                update(s, order, kind="TRADE", status="FILLED", last=half, cumulative=qty,
                    trade=501+idx*10, venue_id=101+idx, price=price, commission=fee)
                await drain()
                assert order.status.name == "FILLED" and order.filled_qty.as_decimal() == D(qty)
                assert len(order.trade_ids) == 2
            result = b1.observations(s.node)
            assert len(result["positions"]) == 2
            assert {p["instrument_id"] for p in result["positions"]} == {sym+"-PERP.BINANCE" for sym in CONFIG["symbols"]}
            fills = [e for e in result["order_events"] if e["type"] == "OrderFilled"]
            assert len(fills) == 4
            assert sum(D(e["commission"].split()[0]) for e in fills) == D("0.36")
            assert {e["liquidity_side"] for e in fills} == {"MAKER", "TAKER"}
            assert sum(D(p["realized_pnl"].split()[0]) for p in result["positions"]) == D("-0.36")
            assert len(result["accounts"]) == 1
            balance, = result["accounts"][0]["balances"]
            assert D(balance["total"]) == D(balance["free"]) + D(balance["locked"])
            assert result["funding_cash"] == {"source": "UNAVAILABLE", "value": None}
            receipt("two-symbol-native-fills", result)
    asyncio.run(run())


def test_native_one_way_hedge_refusal_and_reconnect_hold():
    pytest.importorskip("nautilus_trader")
    async def run():
        async with offline_session(CONFIG) as s:
            s.transport.hedge = True
            with pytest.raises(Exception, match="Hedge Mode"):
                await s.client._init_dual_side_position()
            s.transport.hedge = False
            await s.client._init_dual_side_position()
            before = len(s.transport.requests)
            s.transport.socket.post_reconnection()
            await drain()
            assert len(s.transport.requests) > before
            assert not b1.reconciliation_hold(complete=True, one_way=True, fresh=True, known_history=True)["resume"]
            receipt("reconnect-hold", {"requests": s.transport.requests, "decision": b1.reconciliation_hold()})
    asyncio.run(run())


@pytest.mark.parametrize("flags", [{}, {"complete": True}, {"complete": True, "one_way": True,
    "fresh": True, "known_history": True}])
def test_reconciliation_never_grants_restart_or_new_order(flags):
    decision = b1.reconciliation_hold(**flags)
    assert decision["decision"] == b1.HOLD and not decision["resume"] and not decision["new_orders"]
