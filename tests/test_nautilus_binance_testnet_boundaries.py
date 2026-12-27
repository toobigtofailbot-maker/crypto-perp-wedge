"""Independent B1 numeric limits and native adverse lifecycle checks."""
import asyncio
from decimal import Decimal as D
import time
import json

import pytest

from src.execution import nautilus_binance_testnet as b1
from tools.nautilus_adapter.binance_testnet_runner import offline_session, submit_offline, observe_mass
from test_nautilus_binance_testnet import CONFIG, drain, receipt, submit, update


LIMITS = dict(order_cap="1000", gross_cap="2000", net_cap="2000", fee_reserve="0.001")


@pytest.mark.parametrize("case", ["external_order", "external_position", "margin_contradiction"])
def test_startup_ambiguity_blocks_admission_before_native_submission(case, monkeypatch):
    from tools.nautilus_adapter.binance_testnet_runner import OfflineTransport

    original = OfflineTransport.__init__

    def inject(self, fixture, symbols):
        original(self, fixture, symbols)
        responses = fixture["responses"]
        if case == "external_order":
            responses["openOrders"] = responses["allOrders"] = [fixture["order_response"]]
        elif case == "external_position":
            responses["positionRisk"] = [{**fixture["position_template"], "positionAmt": "0.010"}]
        else:
            responses["account"]["availableBalance"] = "1001"

    monkeypatch.setattr(OfflineTransport, "__init__", inject)

    async def run():
        async with offline_session(CONFIG) as state:
            assert not state.synchronized and not state.startup["complete_for_observation"]
            assert state.startup["reasons"]
            assert not state.node.kernel.cache.orders()
            with pytest.raises(ValueError, match="trust unavailable"):
                submit_offline(state, {}, {}, now_ns=time.time_ns(), limits=LIMITS, reference=None)
            assert not any(r["route"] == "order" for r in state.transport.requests)
            receipt("startup-refusal-" + case, state.startup)
    asyncio.run(run())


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
            # Generate exact lot quantities and assert cap monotonicity around the boundary.
            for lots in range(2, 16):
                quantity = D(lots) / 1000
                boundary = quantity * D("60000")
                admitted = b1.plan_order(instrument, tick, "0", quantity, **{
                    **args, "order_cap": str(boundary)})
                assert admitted["quantity"] == quantity
                with pytest.raises(ValueError, match="order cap"):
                    b1.plan_order(instrument, tick, "0", quantity, **{
                        **args, "order_cap": str(boundary-D("0.01"))})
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


@pytest.mark.parametrize("field,value", [("l", "0.006"), ("n", "0.19"), ("L", "60001.00"),
                                        ("N", "BTC"), ("m", False)])
def test_conflicting_duplicate_fill_freezes_without_second_effect(field, value):
    async def run():
        async with offline_session(CONFIG) as state:
            order = await submit(state, "BTCUSDT", "0.010")
            update(state, order)
            await drain()
            raw = update(state, order, kind="TRADE", status="PARTIALLY_FILLED", last="0.005",
                         cumulative="0.005", trade=42, commission="0.12", maker=True)
            await drain()
            before = b1.observations(state.node)
            message = json.loads(raw)
            message["o"][field] = value
            state.transport.socket.handler(json.dumps(message).encode())
            await drain()
            assert state.transport.uncertain_event
            assert b1.observations(state.node) == before
            with pytest.raises(ValueError, match="trust unavailable"):
                submit_offline(state, {}, {}, now_ns=time.time_ns(), limits=LIMITS, reference=None)
            receipt("duplicate-conflict-" + field, before)
    asyncio.run(run())


def test_two_symbol_snapshot_distinguishes_complete_missing_and_unknown_history():
    async def run():
        async with offline_session(CONFIG) as state:
            mass = await state.client.generate_mass_status(lookback_mins=None)
            complete = b1.inspect_native_snapshot(state, mass, now_ns=time.time_ns())
            assert complete["complete_for_observation"]
            assert len(complete["configured_instruments"]) == 2
            assert not complete["resume"] and not complete["new_orders"]
            order = await submit(state, "ETHUSDT", "0.10", side="SELL")
            update(state, order, venue_id=102, price="3000")
            await drain()
            update(state, order, kind="TRADE", status="FILLED", last="0.100", cumulative="0.100",
                   venue_id=102, price="3000", trade=55, commission="0.12")
            await drain()
            missing = b1.inspect_native_snapshot(state, mass, now_ns=time.time_ns())
            assert set(missing["reasons"]) >= {"FILL_LINEAGE_MISMATCH", "POSITION_SET_MISMATCH"}
            failed = b1.inspect_native_snapshot(state, None, now_ns=time.time_ns())
            assert "MISSING_OR_FAILED_NATIVE_REPORT" in failed["reasons"]
            stale = b1.inspect_native_snapshot(state, mass, now_ns=time.time_ns() + 6_000_000_000)
            assert "STALE_ACCOUNT" in stale["reasons"] and "STALE_MASS_STATUS" in stale["reasons"]
            receipt("native-snapshot-trust", dict(complete=complete, missing=missing, failed=failed, stale=stale))
    asyncio.run(run())


@pytest.mark.parametrize("fault", ["lost", "missing", "corrupt"])
def test_uncertain_submission_never_retries(fault):
    async def run():
        async with offline_session(CONFIG) as state:
            state.transport.uncertain_submit = fault
            now = time.time_ns()
            quotes = {str(i.id): quote(i, now, "60000" if i.base_currency.code == "BTC" else "3000")
                      for i in state.client._instrument_provider.list_all()}
            intent = dict(request_id="ack-" + fault, instrument_id="BTCUSDT-PERP.BINANCE", target_qty="0.010")
            order = submit_offline(state, intent, quotes, now_ns=now, limits=LIMITS, reference=("60000", now))
            await drain()
            assert state.node.kernel.cache.order(order.client_order_id) is order
            assert [type(e).__name__ for e in order.events] == ["OrderInitialized", "OrderSubmitted"]
            assert order.venue_order_id is None and not order.trade_ids
            assert state.transport.uncertain_event
            with pytest.raises(ValueError, match="trust unavailable"):
                submit_offline(state, {}, {}, now_ns=time.time_ns(), limits=LIMITS, reference=None)
            assert sum(r["method"] == "POST" and r["route"] == "order" for r in state.transport.requests) == 1
            mass, result = await observe_mass(state)
            assert "PENDING_ORDER_REPORT_MISSING" in result["reasons"]
            assert not result["new_orders"] and not result["resume"]
            pending = b1.observations(state.node)
            update(state, order, venue_id=211)
            await drain()
            assert order.status.name == "ACCEPTED" and str(order.venue_order_id) == "211"
            assert state.transport.uncertain_event
            with pytest.raises(ValueError, match="trust unavailable"):
                submit_offline(state, intent, quotes, now_ns=now, limits=LIMITS, reference=("60000", now))
            receipt("ack-" + fault, dict(observation=result, pending=pending,
                                        late_ack=b1.observations(state.node), requests=state.transport.requests))
    asyncio.run(run())


def test_native_two_symbol_rest_reports_detect_duplicate_ids_and_fee_change():
    async def run():
        async with offline_session(CONFIG) as state:
            responses = state.transport.fixture["responses"]
            for index, (symbol, quantity, price, commission) in enumerate([
                    ("BTCUSDT", "0.010", "60000", "0.24"), ("ETHUSDT", "0.100", "3000", "0.12")]):
                order = await submit(state, symbol, quantity)
                update(state, order, venue_id=101+index, price=price)
                await drain()
                update(state, order, kind="TRADE", status="FILLED", last=quantity, cumulative=quantity,
                       venue_id=101+index, trade=501+index, price=price, commission=commission)
                await drain()
                now_ms = time.time_ns() // 1_000_000
                responses["allOrders"].append({**state.transport.fixture["order_response"],
                    "symbol": symbol, "orderId": 101+index, "clientOrderId": str(order.client_order_id),
                    "type": "MARKET", "origQty": quantity, "executedQty": quantity, "status": "FILLED",
                    "avgPrice": price, "price": "0", "time": now_ms, "updateTime": now_ms})
                responses["userTrades"].append({**state.transport.fixture["trade_template"],
                    "symbol": symbol, "id": 501+index, "orderId": 101+index, "time": now_ms,
                    "commission": commission, "price": price, "qty": quantity,
                    "quoteQty": str(D(quantity)*D(price)), "maker": False})
                responses["positionRisk"].append({**state.transport.fixture["position_template"],
                    "symbol": symbol, "positionAmt": quantity, "entryPrice": price, "markPrice": price,
                    "updateTime": now_ms})
            mass, result = await observe_mass(state)
            receipt("rest-debug", dict(result=result, mass=mass.to_dict(), requests=state.transport.requests))
            # Pinned native active-symbol collection includes both PERP cache symbols
            # and plain venue symbols, issuing each normalized trade query twice.
            assert result["complete_for_observation"], result
            assert result["counts"] == {"accounts": 1, "orders": 2, "fills": 2, "positions": 2}
            raw = mass.to_dict()
            assert sum(map(len, raw["fill_reports"].values())) == 4
            reads = result["repeated_query_proof"]
            checked = b1.checked_mass(mass, reads)
            assert checked is not mass and mass.to_dict() == raw
            conflicting = mass.to_dict()
            conflicting["fill_reports"]["101"][1]["commission"] = "0.25000000 USDT"
            conflict = type(mass).from_dict(conflicting)
            assert b1.checked_mass(conflict, reads) is conflict
            assert b1.checked_mass(mass, reads[:-1]) is mass
            changed_reads = [dict(q) for q in reads]
            changed_reads[0]["response_sha256"] = "different"
            assert b1.checked_mass(mass, changed_reads) is mass
            before = b1.observations(state.node)
            risk = b1.position_observations(state, await state.client._futures_http_account.query_futures_position_risk())
            assert sum(D(row["notional_usdt"]) for row in risk.values()) == D("900")
            assert all(D(row["unrealized_pnl"]) == 0 for row in risk.values())
            assert before["cash_conservation"] == "NOT_PROVEN"
            _, applied = await observe_mass(state, reconcile=True)
            assert applied["complete_for_observation"]
            await drain()
            assert b1.observations(state.node) == before
            assert len([e for e in before["order_events"] if e["type"] == "OrderFilled"]) == 2
            assert sum(D(p["realized_pnl"].split()[0]) for p in before["positions"]) == D("-0.36")
            _, replay = await observe_mass(state, reconcile=True)
            assert replay["complete_for_observation"]
            assert b1.observations(state.node) == before
            responses["userTrades"][0]["commission"] = "0.25"
            changed = await state.client.generate_mass_status(lookback_mins=None)
            negative = b1.inspect_native_snapshot(state, changed, now_ns=time.time_ns())
            assert "FILL_ECONOMICS_MISMATCH" in negative["reasons"]
            with pytest.raises(ValueError, match="reconciliation refused"):
                await observe_mass(state, reconcile=True)
            assert b1.observations(state.node) == before
            with pytest.raises(ValueError, match="trust unavailable"):
                submit_offline(state, {}, {}, now_ns=time.time_ns(), limits=LIMITS, reference=None)
            responses["positionRisk"][0]["positionAmt"] = "0.020"
            wrong_position = await state.client.generate_mass_status(lookback_mins=None)
            position_negative = b1.inspect_native_snapshot(state, wrong_position, now_ns=time.time_ns())
            assert "POSITION_REPORT_MISMATCH" in position_negative["reasons"]
            receipt("two-symbol-rest-reconciliation", dict(positive=result, replay=replay, fee_refusal=negative,
                    position_refusal=position_negative, mass=raw, checked=checked.to_dict(),
                    native=before, position_risk=risk, decision=b1.HOLD))
    asyncio.run(run())


@pytest.mark.parametrize("case", ["late_fill", "external_order", "stale_account", "budget"])
def test_adverse_history_and_account_boundaries(case):
    async def run():
        async with offline_session(CONFIG) as state:
            if case in {"late_fill", "external_order"}:
                order = await submit(state, "BTCUSDT", "0.010")
                ack = update(state, order)
                await drain()
                if case == "late_fill":
                    update(state, order, kind="CANCELED", status="CANCELED")
                    await drain()
                    update(state, order, kind="TRADE", status="FILLED", last="0.010", cumulative="0.010",
                           trade=64, commission="0.24")
                else:
                    raw = json.loads(ack)
                    raw["o"]["c"] = "B1-UNKNOWN-OFFLINE"
                    raw["o"]["i"] = 999
                    state.transport.socket.handler(json.dumps(raw).encode())
                await drain()
                assert state.transport.uncertain_event
                with pytest.raises(ValueError, match="trust unavailable"):
                    submit_offline(state, {}, {}, now_ns=time.time_ns(), limits=LIMITS, reference=None)
            else:
                now = time.time_ns() + (6_000_000_000 if case == "stale_account" else 0)
                quotes = {str(i.id): quote(i, now, "60000" if i.base_currency.code == "BTC" else "3000")
                          for i in state.client._instrument_provider.list_all()}
                intent = dict(request_id="budget-case", instrument_id="BTCUSDT-PERP.BINANCE", target_qty="0.010")
                before = len(state.transport.requests)
                with pytest.raises(ValueError, match="account snapshot stale" if case == "stale_account" else "cumulative order cap"):
                    submit_offline(state, intent, quotes, now_ns=now, limits=LIMITS, reference=("60000", now),
                                   budget=dict(max_orders=1, cumulative_cap="599.99"))
                assert len(state.transport.requests) == before
            receipt("adverse-" + case, b1.observations(state.node))
    asyncio.run(run())

@pytest.fixture
def demo_gate(monkeypatch):
    """Ephemeral TEST_ONLY signing and replay fixtures. No operational trust or credentials."""
    from types import SimpleNamespace
    from threading import Lock
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from tools.nautilus_adapter.binance_testnet_runner import OfflineTransport, FIXTURE

    async def instruments():
        async with offline_session(CONFIG) as state:
            return {str(i.id): b1.hashlib.sha256(json.dumps(
                i.info, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                for i in state.client._instrument_provider.list_all()}

    key = Ed25519PrivateKey.generate()
    now = int(time.time())
    # Unit tests isolate source provenance. The real probe is exercised on the clean checkout.
    monkeypatch.setattr(b1, "_runtime_head", lambda: "a" * 40)
    binding = dict(owner="Karl", operator="TEST_ONLY", session="TEST_ONLY", head="a" * 40,
        account="b" * 64, secret_ref="TEST_ONLY", instruments=asyncio.run(instruments()),
        limits=dict(wallet="1000", max_requests=30, max_weight=100, max_sockets=1, max_seconds=120,
                    max_orders=0, max_cancels=0, max_notional="0", max_leverage=1, margin_mode="CROSSED"),
        nonce="c" * 32, start=now - 1, expiry=now + 60, actions=["READ_FIRST"],
        weights={path: 1 for path in b1.READ_PATHS | {b1.LISTEN_KEY}})
    calls, burned, lock = [], set(), Lock()

    def consume(digest, nonce, expiry, card):
        with lock:
            if authority.revoked or nonce in burned or expiry <= time.time():
                return False
            burned.add(nonce)
            return True

    def open_read_only(card):
        transport = OfflineTransport(json.loads(FIXTURE.read_text()), CONFIG["symbols"])
        transport.account_fingerprint = authority.account
        transport.margin_mode = "CROSSED"
        calls.append(transport)
        return transport, ("TEST_ONLY", "TEST_ONLY")

    authority = SimpleNamespace(public_key=key.public_key().public_bytes_raw(), binding=binding,
        consume=consume, revoked=False, open_read_only=open_read_only, account=binding["account"])
    runtime = {k: binding[k] for k in ("operator", "session", "account", "secret_ref")}
    authority.runtime_identity = lambda: runtime
    authority.active = lambda card: not authority.revoked and card["nonce"] in burned
    authority.observed = lambda card: None
    monkeypatch.setattr(b1, "_demo_authority", lambda: authority)

    def signed(**changes):
        card = dict(binding, profile=b1.PROFILE, routes=b1.URLS, native=b1.VERSION,
                    trader_id=CONFIG["trader_id"], mode="ONE_WAY_NETTING")
        card.update(changes)
        raw = json.dumps(card, sort_keys=True, separators=(",", ":")).encode()
        authority.card_sha256 = b1.hashlib.sha256(raw).hexdigest()
        return raw, key.sign(b"CPW/B1-E/DEMO/v1\0" + raw)
    authority.other_domain = lambda raw: key.sign(b"TEST_ONLY/other-domain" + raw)
    return authority, signed, calls


@pytest.mark.parametrize("case", ["unsigned", "wrong_domain", "signature", "tamper", "owner", "operator", "session",
    "head", "account", "secret_ref", "instruments", "limits", "routes", "actions", "expiry",
    "start", "revoked", "missing_trust", "wrong_symbol", "wrong_trader", "wrong_key"])
def test_demo_denies_before_transport_or_factory(demo_gate, monkeypatch, case):
    authority, signed, calls = demo_gate
    config = dict(CONFIG)
    permit = signed()
    if case == "unsigned":
        permit = None
    elif case == "wrong_domain":
        permit = (permit[0], authority.other_domain(permit[0]))
    elif case == "signature":
        permit = (permit[0], bytes(64))
    elif case == "tamper":
        permit = (permit[0] + b" ", permit[1])
    elif case == "revoked":
        authority.revoked = True
    elif case == "missing_trust":
        monkeypatch.setattr(b1, "_demo_authority", lambda: None)
    elif case == "wrong_key":
        authority.public_key = bytes(32)
    elif case == "wrong_symbol":
        config["symbols"] = ["BTCUSDT", "SOLUSDT"]
    elif case == "wrong_trader":
        config["trader_id"] = "CPWB1-000000000002"
    elif case in ("start", "expiry"):
        now = int(time.time())
        start = now + 10 if case == "start" else now - 20
        authority.binding.update(start=start, expiry=start + 10)
        permit = signed()
    else:
        value = {"routes": {**b1.URLS, "rest": "https://fapi.binance.com"},
                 "actions": ["SUBMIT"], "limits": {**authority.binding["limits"], "max_orders": 1},
                 "instruments": {}}.get(case, "mismatch")
        permit = signed(**{case: value})
    monkeypatch.setattr(b1, "_native_config", lambda *args: pytest.fail("factory before authorization"))
    with pytest.raises(PermissionError, match="exact owner action permit"):
        b1.physical_node(config, permit)
    assert not calls


@pytest.mark.parametrize("case", ["wallet", "max_notional", "max_cancels", "max_orders",
                                  "max_requests", "max_seconds", "max_weight", "max_sockets"])
def test_demo_refuses_invalid_even_signed_budget(demo_gate, case):
    authority, signed, calls = demo_gate
    authority.binding["limits"][case] = "1" if case == "max_notional" else -1
    with pytest.raises(PermissionError):
        b1.physical_node(CONFIG, signed())
    assert not calls


def test_demo_single_use_read_first_real_native_factories(demo_gate):
    authority, signed, calls = demo_gate
    permit = signed()
    result = b1.physical_node(CONFIG, permit)
    assert result == {"decision": b1.HOLD, "read_first": True, "new_orders": False, "resume": False}
    with pytest.raises(PermissionError):
        b1.physical_node(CONFIG, permit)
    assert len(calls) == 1
    requests = calls[0].requests
    assert {"account", "dual", "positionRisk", "exchangeInfo"} <= {r["route"] for r in requests}
    assert all(r["method"] == "GET" or r["route"] == "listenKey" for r in requests)
    receipt("permit-read-first", dict(classification="TEST_ONLY", result=result, requests=requests))


def test_demo_wrong_account_consumes_without_retry(demo_gate):
    authority, signed, calls = demo_gate
    authority.account = "d" * 64
    permit = signed()
    for _ in range(2):
        with pytest.raises(PermissionError, match="NO_RESUME"):
            b1.physical_node(CONFIG, permit)
    assert len(calls) == 1 and not any(r["route"] == "order" for r in calls[0].requests)


def test_demo_request_budget_stops_before_private_account(demo_gate):
    authority, signed, calls = demo_gate
    authority.binding["limits"]["max_requests"] = 1
    with pytest.raises(PermissionError, match="NO_RESUME"):
        b1.physical_node(CONFIG, signed())
    assert len(calls) == 1 and [r["route"] for r in calls[0].requests] == ["exchangeInfo"]


def test_demo_cannot_cancel_even_task_orders(demo_gate):
    authority, signed, calls = demo_gate
    b1.physical_node(CONFIG, signed())
    with pytest.raises(PermissionError):
        asyncio.run(calls[0].request("DELETE", b1.URLS["rest"] + "/fapi/v1/order"))
    assert all(r["route"] != "order" for r in calls[0].requests)


def test_demo_atomic_replay_race(demo_gate):
    from concurrent.futures import ThreadPoolExecutor
    authority, signed, calls = demo_gate
    permit = signed()

    def check():
        try:
            b1._authorize(CONFIG, permit, authority)
        except ValueError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(lambda _: check(), range(8))) == 1
    assert not calls


@pytest.mark.parametrize("field", ["head", "operator", "session", "account", "secret_ref"])
def test_demo_signed_binding_must_match_running_context(demo_gate, field):
    authority, signed, calls = demo_gate
    authority.binding[field] = "d" * (40 if field == "head" else 64)
    with pytest.raises(PermissionError):
        b1.physical_node(CONFIG, signed())
    assert not calls


def test_demo_rejects_incomplete_weights_before_consumption(demo_gate):
    authority, signed, calls = demo_gate
    authority.binding["weights"].pop(b1.LISTEN_KEY)
    with pytest.raises(PermissionError):
        b1.physical_node(CONFIG, signed())
    assert not calls


def test_demo_weight_budget_blocks_before_private_account(demo_gate):
    authority, signed, calls = demo_gate
    authority.binding["limits"]["max_weight"] = 1
    with pytest.raises(PermissionError):
        b1.physical_node(CONFIG, signed())
    assert [r["route"] for r in calls[0].requests] == ["exchangeInfo"]


def test_demo_rejects_second_socket_and_alternate_path(demo_gate):
    from types import SimpleNamespace
    _, signed, calls = demo_gate
    b1.physical_node(CONFIG, signed())
    transport = calls[0]
    config = SimpleNamespace(url=b1.URLS["stream"] + "/ws")
    with pytest.raises(PermissionError):
        asyncio.run(transport.websocket_class().connect(None, config, None))
    assert len(transport.ws) == 1
    with pytest.raises(PermissionError):
        asyncio.run(transport.request("GET", b1.URLS["rest"] + "/other/account"))
    assert transport.uncertain_event


def test_direct_read_first_has_no_trust_argument(demo_gate, monkeypatch):
    from tools.nautilus_adapter.binance_testnet_runner import read_first
    authority, signed, calls = demo_gate
    permit = signed()
    monkeypatch.setattr(b1, "_demo_authority", lambda: None)
    with pytest.raises(PermissionError):
        read_first(CONFIG, permit)
    with pytest.raises(TypeError):
        read_first(CONFIG, permit, authority)
    assert not calls

def _test_store(path):
    import sqlite3
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE b1_permits(
            nonce TEXT PRIMARY KEY, digest TEXT UNIQUE, context TEXT, expiry INTEGER,
            action TEXT, state TEXT)""")


def _enroll_test_permit(authority, permit, path):
    import sqlite3
    card = json.loads(permit[0])
    authority.store = path
    stat = path.stat()
    authority.store_identity = (stat.st_dev, stat.st_ino)
    authority.open_transport = authority.open_read_only
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO b1_permits VALUES (?,?,?,?,?,?)",
                   (card["nonce"], authority.card_sha256, b1.DemoAuthority._context(card),
                    card["expiry"], card["actions"][0], "APPROVED"))
    return card


def test_durable_nonce_restart_race_and_revocation(demo_gate, tmp_path):
    import sqlite3
    import subprocess
    import sys
    authority, signed, calls = demo_gate
    path = tmp_path / "nonce.db"
    _test_store(path)
    card = _enroll_test_permit(authority, signed(), path)
    code = """
import sys,json
from pathlib import Path
from types import SimpleNamespace
from src.execution.nautilus_binance_testnet import DemoAuthority
p = Path(sys.argv[1])
c = json.loads(sys.argv[2])
d = sys.argv[3]
s = p.stat()
a = DemoAuthority(SimpleNamespace(store=p,store_identity=(s.st_dev,s.st_ino),
    binding={},public_key=None,card_sha256=d))
try:
    a.consume(d,c['nonce'],c['expiry'],c)
except ValueError:
    sys.exit(2)
"""
    args = [sys.executable, "-B", "-c", code, str(path), json.dumps(card), authority.card_sha256]
    children = [subprocess.Popen(args) for _ in range(3)]
    assert sorted(p.wait(timeout=30) for p in children) == [0, 2, 2]
    assert subprocess.run(args, timeout=30).returncode == 2
    instance = b1.DemoAuthority(authority)
    assert instance.active(card)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE b1_permits SET state='REVOKED'")
    assert not instance.active(card)
    with pytest.raises(ValueError):
        instance.observed(card)
    assert not calls


def test_durable_unavailable_or_corrupt_store_refused(demo_gate, tmp_path):
    authority, signed, calls = demo_gate
    path = tmp_path / "nonce.db"
    _test_store(path)
    card = _enroll_test_permit(authority, signed(), path)
    instance = b1.DemoAuthority(authority)
    path.write_bytes(b"bad store")
    with pytest.raises(Exception, match="database"):
        instance.consume(authority.card_sha256, card["nonce"], card["expiry"], card)
    assert not calls


@pytest.mark.parametrize("case", ["cancel", "no_prior", "lost", "missing", "corrupt", "rejected",
                                  "cancel_rejected", "wrong_account", "stale_quote", "cap", "external", "partial", "duplicate", "revoked"])
def test_guarded_native_limit_and_cleanup(demo_gate, tmp_path, monkeypatch, case):
    from tools.nautilus_adapter.binance_testnet_runner import OfflineTransport
    authority, signed, calls = demo_gate
    db = tmp_path / "nonce.db"
    _test_store(db)
    monkeypatch.setattr(b1, "_TRUST", authority)
    monkeypatch.setattr(b1, "_demo_authority", lambda: b1.DemoAuthority(b1._TRUST))
    prior = signed()
    _enroll_test_permit(authority, prior, db)
    if case != "no_prior":
        assert b1.physical_node(CONFIG, prior)["read_first"]
    prior_digest = authority.card_sha256
    authority.binding.update(actions=["LIMIT_BUY_CANCEL"], nonce="f"*32, prior_read=prior_digest,
        order=dict(instrument_id="BTCUSDT-PERP.BINANCE", request_id="bounded", quantity="0.010",
                   limit_price="60000", fee_reserve="0.001"))
    authority.binding["weights"]["/fapi/v1/order"] = 1
    authority.binding["limits"].update(max_orders=1,max_cancels=1,max_notional="599" if case=="cap" else "600")
    permit = signed()
    _enroll_test_permit(authority, permit, db)
    before = len(calls)
    original = authority.open_transport
    def open_test(card):
        transport, creds = original(card)
        if case in ("lost","missing","corrupt"):
            transport.uncertain_submit = case
        transport.reject_submit = case == "rejected"
        transport.reject_cancel = case == "cancel_rejected"
        if case == "wrong_account":
            transport.account_fingerprint = "e"*64
        if case == "external":
            transport.fixture["responses"]["openOrders"] = [transport.fixture["order_response"]]
        original_request = transport.request

        async def exchange(method, url, *args, **kwargs):
            if str(method).endswith("GET") and url.split("?")[0].endswith("/order"):
                from types import SimpleNamespace
                transport.requests.append(dict(method="GET", route="order", symbol="BTCUSDT"))
                rows = transport.fixture["responses"]["allOrders"]
                return SimpleNamespace(status=200, headers={}, body=json.dumps(rows[0]).encode())
            response = await original_request(method, url, *args, **kwargs)
            if not url.split("?")[0].endswith("/order") or response.status != 200 or transport.uncertain_event:
                return response
            row = json.loads(response.body)
            row.update(time=time.time_ns() // 1_000_000, type="LIMIT", origType="LIMIT", price="60000.00",
                       updateTime=time.time_ns() // 1_000_000)
            transport.fixture["responses"]["allOrders"] = [row]
            now = row["updateTime"]
            status = row["status"]
            if case == "partial":
                status = "PARTIALLY_FILLED"
            data = dict(s=row["symbol"], c=row["clientOrderId"], S="BUY", o="LIMIT", f="GTC",
                        q=row["origQty"], p=row["price"], ap="0", x=row["status"], X=status,
                        i=row["orderId"], l="0", z="0", L="0", N="USDT", n="0", T=now, t=0,
                        b="0", a="0", m=False, R=False, wt="CONTRACT_PRICE", ot="LIMIT",
                        ps="BOTH", pP=False, si=0, ss=0, rp="0", gtd=0)
            if case == "partial":
                data.update(x="TRADE", l="0.005", z="0.005", L=row["price"], t=501)
            raw = json.dumps(dict(e="ORDER_TRADE_UPDATE", E=now, T=now, o=data)).encode()
            transport.socket.handler(raw)
            if case == "duplicate":
                transport.socket.handler(raw)
            if case == "revoked":
                import sqlite3
                with sqlite3.connect(db) as store:
                    store.execute("UPDATE b1_permits SET state='REVOKED' WHERE action='READ_FIRST'")
            return response

        transport.request = exchange
        return transport, creds
    authority.open_transport = open_test
    async def instruments():
        async with offline_session(CONFIG) as state:
            return state.client._instrument_provider.list_all()
    instruments = asyncio.run(instruments())
    def fresh_quotes(self):
        now = time.time_ns() - (6_000_000_000 if case == "stale_quote" else 0)
        return ({str(i.id): quote(i,now,"60000" if i.base_currency.code=="BTC" else "3000")
                 for i in instruments}, ("60000", now))
    monkeypatch.setattr(OfflineTransport, "fresh_quotes", fresh_quotes, raising=False)
    if case == "cancel":
        result = b1.physical_node(CONFIG, permit)
        assert result["orders"] == result["cancels"] == 1 and not result["resume"]
    else:
        with pytest.raises(PermissionError, match="NO_RESUME"):
            b1.physical_node(CONFIG, permit)
    with pytest.raises(PermissionError):
        b1.physical_node(CONFIG, permit)
    requests = [r for transport in calls[before:] for r in transport.requests if r["route"] == "order"]
    assert len(requests) == (3 if case == "cancel" else 2 if case == "cancel_rejected" else
                            1 if case in ("lost","missing","corrupt","rejected","partial","duplicate","revoked") else 0)
    receipt("guarded-"+case, dict(classification="TEST_ONLY", requests=requests, decision=b1.HOLD))
