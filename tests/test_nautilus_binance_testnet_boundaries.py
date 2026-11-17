"""Independent B1 numeric limits and native adverse lifecycle checks."""
import asyncio
from decimal import Decimal as D
import time

import pytest

from src.execution import nautilus_binance_testnet as b1
from tools.nautilus_adapter.binance_testnet_runner import offline_session, submit_offline
from test_nautilus_binance_testnet import CONFIG, drain, receipt, submit, update


LIMITS = dict(order_cap="1000", gross_cap="2000", net_cap="2000", fee_reserve="0.001")


@pytest.fixture(autouse=True)
def offline_native_required():
    pytest.importorskip("nautilus_trader")


def quote(instrument, now, price="60000.00"):
    from nautilus_trader.model.data import QuoteTick
    return QuoteTick(instrument.id, instrument.make_price(price), instrument.make_price(price),
                     instrument.make_qty(10), instrument.make_qty(10), now, now)


def test_decimal_reference_admission_and_negative_limits():
    async def run():
        async with offline_session(CONFIG) as s:
            instrument = s.client._instrument_provider.list_all()[0]
            if instrument.base_currency.code != "BTC":
                instrument = s.client._instrument_provider.list_all()[1]
            now = time.time_ns()
            tick = quote(instrument, now)
            args = dict(now_ns=now, free_balance="1000", exposures={str(instrument.id): "0"},
                        reference=("60000", now), **LIMITS)
            plan = b1.plan_order(instrument, tick, "0", "0.010", **args)
            assert plan == dict(side="BUY", quantity=D("0.010"), reduce_only=False, notional=D("600"))
            for change, reason in [({"order_cap": "599.99"}, "order cap"),
                ({"gross_cap": "599.99"}, "gross cap"), ({"net_cap": "599.99"}, "net cap"),
                ({"free_balance": "600"}, "free balance"), ({"reference": None}, "reference"),
                ({"now_ns": now+6_000_000_000}, "stale")]:
                with pytest.raises(ValueError, match=reason):
                    b1.plan_order(instrument, tick, "0", "0.010", **{**args, **change})
            for target, reason in [("0.0001", "quantity"), ("NaN", "nonfinite")]:
                with pytest.raises(ValueError, match=reason):
                    b1.plan_order(instrument, tick, "0", target, **args)
            with pytest.raises(ValueError, match="minimum notional"):
                b1.plan_order(instrument, quote(instrument,now,"1000"), "0", "0.001",
                              **{**args,"reference":("1000",now)})
            with pytest.raises(ValueError, match="cross-zero"):
                b1.plan_order(instrument, tick, "0.01", "-0.01", **args)
            intent = dict(request_id="one", instrument_id=str(instrument.id), target_qty="0.010")
            quotes = {str(i.id): quote(i, now, "60000" if i.base_currency.code == "BTC" else "3000")
                      for i in s.client._instrument_provider.list_all()}
            order = submit_offline(s, intent, quotes, now_ns=now, limits=LIMITS, reference=("60000",now))
            await drain()
            assert order.status.name == "SUBMITTED"
            assert submit_offline(s,intent,quotes,now_ns=now,limits=LIMITS,reference=("60000",now)) is None
            with pytest.raises(ValueError, match="content mismatch"):
                submit_offline(s,{**intent,"target_qty":"0.020"},quotes,now_ns=now,limits=LIMITS, reference=("60000",now))
            receipt("risk-admission", {"plan": plan, "duplicate": "NO_SECOND_ORDER", "caps": LIMITS,
                "assumptions": "TEST_ONLY explicit 0.001 fee reserve, unit leverage, synthetic quote; no economic qualification"})
    asyncio.run(run())


@pytest.mark.parametrize("terminal", ["CANCELED", "EXPIRED"])
def test_partial_then_terminal_preserves_residual_no_retry(terminal):
    async def run():
        async with offline_session(CONFIG) as s:
            order = await submit(s,"BTCUSDT","0.010")
            update(s,order)
            await drain()
            update(s,order,kind="TRADE",status="PARTIALLY_FILLED",last="0.004",cumulative="0.004",trade=1,commission="0.096")
            await drain()
            if terminal == "CANCELED":
                s.transport.reject_cancel = True
                s.strategy.cancel_order(order)
                await drain()
                assert any(type(e).__name__ == "OrderCancelRejected" for e in order.events)
                s.transport.reject_cancel = False
                s.strategy.cancel_order(order)
                await drain()
                assert sum(r["method"] == "DELETE" and r["route"] == "order" for r in s.transport.requests) == 2
            update(s,order,kind=terminal,status=terminal,cumulative="0.004")
            await drain()
            assert order.status.name == terminal
            positions = s.node.kernel.cache.positions_open()
            assert len(positions)==1 and positions[0].signed_decimal_qty()==D("0.004")
            assert sum(r["method"]=="POST" and r["route"]=="order" for r in s.transport.requests)==1
            receipt("partial-"+terminal.lower(), b1.observations(s.node))
    asyncio.run(run())


def test_out_of_order_fill_vetoes_further_offline_submission():
    async def run():
        async with offline_session(CONFIG) as s:
            order = await submit(s, "BTCUSDT", "0.010")
            update(s, order)
            await drain()
            update(s, order, kind="TRADE", status="FILLED", last="0.005",
                   cumulative="0.010", trade=52, commission="0.12")
            await drain()
            assert s.transport.uncertain_event
            before = len(s.transport.requests)
            with pytest.raises(ValueError, match="trust unavailable"):
                submit_offline(s, {}, {}, now_ns=time.time_ns(), limits=LIMITS, reference=None)
            assert len(s.transport.requests) == before
            receipt("missing-fill-admission-hold", b1.observations(s.node))
    asyncio.run(run())


def test_native_rejection_and_missing_report_do_not_spawn_orders():
    async def run():
        async with offline_session(CONFIG) as s:
            s.transport.reject_submit=True
            order=await submit(s,"BTCUSDT","0.010")
            assert order.status.name=="REJECTED"
            assert not s.node.kernel.cache.positions()
            s.transport.fail_route="positionRisk"
            report=await s.client.generate_mass_status(lookback_mins=None)
            # Native may return partial reports after swallowing query failure. CPW never resumes.
            hold=b1.reconciliation_hold(complete=False,one_way=True,fresh=True,known_history=False)
            assert not hold["snapshot_observable"] and not hold["new_orders"]
            receipt("reject-missing-report", {"native":b1.observations(s.node), "mass_returned":report is not None,"hold":hold})
    asyncio.run(run())


def test_native_two_cycles_long_flat_short_flat():
    async def run():
        async with offline_session(CONFIG) as s:
            for index,side in enumerate(["BUY","SELL","SELL","BUY"]):
                order=await submit(s,"BTCUSDT","0.010",side,reduce_only=index%2==1)
                update(s,order,venue_id=200+index)
                await drain()
                update(s,order,kind="TRADE",status="FILLED",last="0.010",cumulative="0.010",
                    trade=900+index,venue_id=200+index,commission="0.24")
                await drain()
                assert order.status.name=="FILLED"
                if index%2==1:
                    assert not s.node.kernel.cache.positions_open()
            result=b1.observations(s.node)
            assert len(result["orders"])==4
            assert not s.node.kernel.cache.positions_open()
            # Exact fee oracle: 4 * 0.010 BTC * 60000 USDT/BTC * 0.0004.
            fills=[e for e in result["order_events"] if e["type"]=="OrderFilled"]
            assert sum(D(e["commission"].split()[0]) for e in fills)==D("0.96")
            receipt("long-flat-short-flat",result)
    asyncio.run(run())
