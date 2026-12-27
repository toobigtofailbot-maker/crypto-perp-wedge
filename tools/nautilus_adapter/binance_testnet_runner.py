"""Manual B1 DEMO offline proof. No operational trust or credential resolver.

The only replaced components are the HTTP and WebSocket transport objects.
Factory, provider, private client, native events and engine remain upstream.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
import copy
import hashlib
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

from src.execution import nautilus_binance_testnet as b1

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests/fixtures/nautilus_binance_testnet/private.json"


class OfflineTransport:
    """Exchange-shaped synthetic responses. Never forwards a request or logs auth."""

    def __init__(self, fixture, symbols):
        self.fixture, self.symbols = fixture, symbols
        self.requests, self.ws = [], []
        self.hedge = False
        self.ws_interrupted = False
        self.fail_route = None
        self.reject_submit = False
        self.reject_cancel = False
        self.uncertain_event = False
        self.query_failed = False
        self.uncertain_submit = False

    async def request(self, method, url, headers=None, body=None, keys=None, timeout_secs=None):
        parts = urlsplit(url)
        b1.require(parts.scheme + "://" + parts.netloc == b1.URLS["rest"], "offline host refused")
        route = parts.path.rsplit("/", 1)[-1]
        verb = str(method).rsplit(".", 1)[-1].upper()
        # Native signing runs with a public fixture string; retain no auth/query/header bytes.
        params = dict(parse_qsl(parts.query))
        if body:
            params.update(parse_qsl(body.decode() if isinstance(body, bytes) else body))
        self.requests.append({"method": verb, "route": route, "symbol": params.get("symbol"),
                              "source": "TESTNET_SIMULATED_DEMO_OFFLINE"})
        if route == self.fail_route:
            self.query_failed = True
            raise TimeoutError("B1 offline injected timeout")
        if verb == "POST" and route == "listenKey":
            data = {"listenKey": "B1-OFFLINE-TOKEN-NOT-A-SECRET"}
        elif verb == "POST" and route == "order":
            if self.uncertain_submit:
                self.uncertain_event = True
                if self.uncertain_submit == "corrupt":
                    return SimpleNamespace(status=200, headers={}, body=b'{')
                if self.uncertain_submit == "missing":
                    return SimpleNamespace(status=200, headers={}, body=b'')
                raise TimeoutError("B1 offline ACK lost after possible venue acceptance")
            if self.reject_submit:
                return SimpleNamespace(status=400, headers={}, body=b'{"code":-2010,"msg":"B1 synthetic submit rejection"}')
            data = {**self.fixture["order_response"], "symbol": params["symbol"],
                    "clientOrderId": params["newClientOrderId"], "origQty": params["quantity"]}
        elif verb == "DELETE" and route == "order":
            if self.reject_cancel:
                return SimpleNamespace(status=400, headers={},
                    body=b'{"code":-2011,"msg":"B1 synthetic cancel rejection"}')
            data = {**self.fixture["order_response"], "symbol": params["symbol"],
                    "clientOrderId": params["origClientOrderId"], "status": "CANCELED"}
        elif verb == "GET":
            if route == "exchangeInfo":
                data = {"timezone": "UTC", "serverTime": 1700000000000, "rateLimits": [],
                    "exchangeFilters": [], "assets": [], "symbols": [row for row in self.fixture["symbols"]
                                                                            if row["symbol"] in self.symbols]}
            elif route == "symbolConfig":
                data = [{"symbol": s, "marginType": "CROSSED", "isAutoAddMargin": False,
                         "leverage": 1, "maxNotionalValue": "1000000"} for s in self.symbols]
            elif route == "dual":
                data = {"dualSidePosition": self.hedge}
            else:
                b1.require(route in self.fixture["responses"], "unconfigured offline route " + route)
                data = copy.deepcopy(self.fixture["responses"][route])
                if params.get("symbol") and isinstance(data, list):
                    data = [row for row in data if row.get("symbol") == params["symbol"]]
                if route == "account":
                    data["updateTime"] = time.time_ns() // 1_000_000
                    if not data["canTrade"]:
                        self.uncertain_event = True
        else:
            raise ValueError("unapproved offline mutation " + verb + " " + route)
        body = json.dumps(data).encode()
        if route == "userTrades":
            b1.require(not (set(params) - {"symbol", "startTime", "endTime", "limit", "orderId",
                                            "fromId", "timestamp", "signature", "recvWindow"}),
                       "unknown trade query scope; HOLD")
            self.requests[-1].update(
                filters={k: params[k] for k in ("symbol", "startTime", "endTime", "limit", "orderId", "fromId")
                         if k in params},
                response_sha256=hashlib.sha256(body).hexdigest(), rows=len(data))
        return SimpleNamespace(status=200, headers={}, body=body)

    def websocket_class(self):
        transport = self

        class Socket:
            def __init__(self, handler, callback):
                self.closed = False
                self.handler = handler
                self.callback = callback

            def post_reconnection(self):
                transport.ws_interrupted = True
                if self.callback is not None:
                    self.callback()

            @classmethod
            async def connect(cls, loop_, config, handler, post_reconnection=None, **kwargs):
                b1.require(config.url.startswith(b1.URLS["stream"] + "/"), "offline WS host refused")
                transport.ws.append({"event": "connect", "source": "TESTNET_SIMULATED_DEMO_OFFLINE"})
                transport.socket = cls(handler, post_reconnection)
                return transport.socket

            async def disconnect(self):
                self.closed = True

            def is_closed(self):
                return self.closed

            def is_disconnecting(self):
                return False

            def is_reconnecting(self):
                return False

        return Socket

    def hold_on_uncertain_events(self, cache):
        """Witness only; forward payloads to the pinned native parser."""
        from nautilus_trader.model.identifiers import ClientOrderId

        native_handler = self.socket.handler

        def receive(raw):
            try:
                message = json.loads(raw)
                if message["e"] == "ORDER_TRADE_UPDATE":
                    row = message["o"]
                    order = cache.order(ClientOrderId(row["c"])) if row["c"] else None
                    if order is None or str(order.instrument_id) != row["s"] + "-PERP.BINANCE":
                        self.uncertain_event = True
                    elif row["x"] == "TRADE":
                        cumulative = b1.decimal(row["z"])
                        old = order.filled_qty.as_decimal()
                        duplicate = any(str(trade) == str(row["t"]) for trade in order.trade_ids)
                        if duplicate:
                            event = next(e for e in order.events if type(e).__name__ == "OrderFilled"
                                         and str(e.trade_id) == str(row["t"]))
                            consistent = (event.last_qty.as_decimal() == b1.decimal(row["l"])
                                and event.last_px.as_decimal() == b1.decimal(row["L"])
                                and event.commission.as_decimal() == b1.decimal(row["n"])
                                and event.commission.currency.code == row["N"]
                                and (event.liquidity_side.name == "MAKER") == row["m"]
                                and event.order_side.name == row["S"]
                                and str(event.venue_order_id) == str(row["i"]))
                            if not consistent:
                                self.uncertain_event = True
                                return  # Contradictory economics cannot be applied to native state.
                        if (not duplicate and (order.is_closed or cumulative != old + b1.decimal(row["l"]))) or (
                                duplicate and cumulative > old):
                            self.uncertain_event = True
                elif message["e"] != "ACCOUNT_UPDATE":
                    self.uncertain_event = True
            except (ValueError, KeyError, TypeError):
                self.uncertain_event = True
            native_handler(raw)

        self.socket.handler = receive


@asynccontextmanager
async def offline_session(config):
    """One native node; caller must also use process-level network isolation."""
    fixture = json.loads(FIXTURE.read_text())
    transport = OfflineTransport(fixture, config["symbols"])
    async with _native_session(config, transport, b1.offline_config(config)) as state:
        yield state


def read_first(config, permit):
    """Enforce the gate even when invoked directly through the runner."""
    b1.validate_profile(config)
    authority = b1._demo_authority()
    if authority is None:
        raise PermissionError("B1-E exact owner action permit not installed; " + b1.HOLD)
    card = b1._authorize(config, permit, authority)
    config = {"profile": b1.PROFILE, "trader_id": card["trader_id"],
              "symbols": [k.removesuffix("-PERP.BINANCE") for k in card["instruments"]]}

    async def observe():
        transport, credentials = authority.open_read_only(card)
        b1.require(type(credentials) is tuple and len(credentials) == 2
                   and all(type(v) is str and v for v in credentials), "missing DEMO binding")
        b1.require(transport.account_fingerprint == card["account"], "wrong DEMO account")
        native_config = b1._native_config(config, *credentials)
        request = transport.request
        socket_class = transport.websocket_class()
        limits = card["limits"]
        count = weight = sockets = 0

        def admit(ok):
            if not (ok and card["start"] <= time.time() < card["expiry"]
                    and not transport.ws_interrupted and not transport.uncertain_event
                    and not transport.query_failed):
                transport.uncertain_event = True
                raise PermissionError("read-first scope exhausted")

        async def bounded(method, url, *args, **kwargs):
            nonlocal count, weight
            parts = urlsplit(url)
            verb = str(method).rsplit(".", 1)[-1].upper()
            charge = card["weights"].get(parts.path)
            admit(parts.scheme + "://" + parts.netloc == b1.URLS["rest"] and not parts.fragment
                  and (verb == "GET" and parts.path in b1.READ_PATHS
                       or verb == "POST" and parts.path == b1.LISTEN_KEY)
                  and count < limits["max_requests"] and charge is not None
                  and weight + charge <= limits["max_weight"])
            count += 1
            weight += charge
            return await request(method, url, *args, **kwargs)

        class BoundedSocket:
            @staticmethod
            async def connect(loop_, config, handler, **kwargs):
                nonlocal sockets
                parts = urlsplit(config.url)
                admit(parts.scheme + "://" + parts.netloc == b1.URLS["stream"]
                      and not parts.fragment and sockets < limits["max_sockets"] and sockets == 0)
                sockets += 1
                return await socket_class.connect(loop_, config, handler, **kwargs)

        transport.request = bounded
        transport.websocket_class = lambda: BoundedSocket
        async with _native_session(config, transport, native_config) as state:
            result = b1.verify_read_first(state, card)
        admit(sockets == 1 and transport.socket.is_closed())
        return result

    remaining = card["expiry"] - time.time()
    b1.require(remaining > 0, "expired before entry")
    return asyncio.run(asyncio.wait_for(observe(), timeout=remaining))


@asynccontextmanager
async def _native_session(config, transport, native_config):
    from nautilus_trader.adapters.binance import factories
    from nautilus_trader.adapters.binance.websocket import user, client as market_ws
    from nautilus_trader.live.node import TradingNode
    from nautilus_trader.model.identifiers import ClientId
    from nautilus_trader.config import StrategyConfig
    from nautilus_trader.trading.strategy import Strategy

    original_http = factories.BinanceHttpClient

    def http(**kwargs):
        result = original_http(**kwargs)
        result._client = transport
        return result

    caches = (factories.get_cached_binance_http_client, factories.get_cached_binance_futures_instrument_provider)
    for cached in caches:
        cached.cache_clear()
    node = client = None
    with patch.object(factories, "BinanceHttpClient", http), \
         patch.object(user, "WebSocketClient", transport.websocket_class()), \
         patch.object(market_ws, "WebSocketClient", transport.websocket_class()):
        try:
            node = TradingNode(config=native_config, loop=asyncio.get_running_loop())
            node.add_exec_client_factory("BINANCE", factories.BinanceLiveExecClientFactory)
            node.add_data_client_factory("BINANCE", factories.BinanceLiveDataClientFactory)
            node.build()
            strategy = Strategy(StrategyConfig(strategy_id="B1-001", oms_type="NETTING"))
            node.trader.add_strategy(strategy)
            client = node.kernel.exec_engine._clients[ClientId("BINANCE")]
            node.kernel.risk_engine.start()
            node.kernel.exec_engine.start()
            await client._connect()
            for instrument in client._instrument_provider.list_all():
                node.kernel.cache.add_instrument(instrument)
            transport.hold_on_uncertain_events(node.kernel.cache)
            state = SimpleNamespace(node=node, client=client, transport=transport, strategy=strategy)
            state.startup_mass, state.startup = await observe_mass(state)
            state.synchronized = (state.startup["complete_for_observation"]
                                  and await node.kernel.exec_engine.reconcile_execution_state(timeout_secs=2))
            yield state
        finally:
            if node is not None:
                if client is not None:
                    client._ws_client._cancel_keepalive()
                    await client._ws_client.disconnect()
                node.kernel.risk_engine.stop()
                node.kernel.exec_engine.stop()
                await asyncio.sleep(0)
                node.kernel.dispose()
            for cached in caches:
                cached.cache_clear()


async def observe_mass(state, *, reconcile=False):
    """Keep the original native report and bind its comparison to this query window."""
    start = len(state.transport.requests)
    mass = await state.client.generate_mass_status(lookback_mins=None)
    queries = state.transport.requests[start:]
    checked = b1.checked_mass(mass, queries)
    observation = b1.inspect_native_snapshot(state, checked, now_ns=time.time_ns())
    if checked is not mass:
        observation["repeated_query_proof"] = [q for q in queries if q["route"] == "userTrades"]
    if reconcile:
        b1.require(observation["complete_for_observation"] and state.synchronized
                   and not state.transport.ws_interrupted, "native reconciliation refused; HOLD")
        state.node.kernel.exec_engine.reconcile_execution_mass_status(checked)
    return mass, observation


async def proof(config):
    async with offline_session(config) as state:
        mass = state.startup_mass
        return {**b1.observations(state.node), "native_client": type(state.client).__name__,
            "trust_observation": state.startup,
            "native_node": type(state.node).__name__, "routes": b1.native_routes(),
            "one_way": not state.client._is_dual_side_position,
            "native_startup_synchronized": state.synchronized,
            "instruments": sorted(str(i.id) for i in state.client._instrument_provider.list_all()),
            "startup_mass_status": None if mass is None else mass.to_dict(),
            "transport": state.transport.requests, "physical": "NOT_EXECUTED"}


def submit_offline(state, intent, quotes, *, now_ns, limits, reference, budget=None):
    """The controlled harness is the sole writer of synthetic B1 order intents."""
    b1.require(type(state.transport) is OfflineTransport and state.synchronized
               and not state.transport.ws_interrupted and not state.transport.uncertain_event,
               "offline startup or stream trust unavailable; HOLD")
    b1.require(not state.transport.query_failed, "native query failed; HOLD")
    order = b1.prepare_offline_order(state, intent, quotes, now_ns=now_ns,
                                     limits=limits, reference=reference)
    if order is not None:
        if budget is not None:
            existing = state.node.kernel.cache.orders()
            b1.require(set(budget) == {"max_orders", "cumulative_cap"}
                       and type(budget["max_orders"]) is int and budget["max_orders"] > 0,
                       "invalid TEST_ONLY order budget")
            b1.require(len(existing) < budget["max_orders"], "TEST_ONLY order count exhausted")
            # Reserve submitted quantities, including ambiguous and canceled residuals.
            reserved = sum((o.quantity.as_decimal() * quotes[str(o.instrument_id)].ask_price.as_decimal()
                            for o in existing), b1.D(0))
            proposed = order.quantity.as_decimal() * quotes[str(order.instrument_id)].ask_price.as_decimal()
            b1.require(reserved + proposed <= b1.decimal(budget["cumulative_cap"]),
                       "TEST_ONLY cumulative order cap")
        state.strategy.submit_order(order)
    return order


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="requires an isolated offline process")
    parser.add_argument("--profile")
    parser.add_argument("--symbols", nargs="+", default=["BTCUSDT", "ETHUSDT"])
    args = parser.parse_args(argv)
    config = {"profile": args.profile, "symbols": args.symbols, "trader_id": "CPWB1-000000000001"}
    if not args.offline:
        b1.physical_node(config)
    print(json.dumps(asyncio.run(proof(config)), default=str, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
