"""B1 native offline proof and independently provisioned DEMO owner entry.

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
import re
import logging
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit


ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests/fixtures/nautilus_binance_testnet/private.json"


def _require(ok, reason):
    if not ok:
        raise PermissionError(reason)


def loader_identity():
    """Verify the locked CPython environment before importing native dependencies."""
    import subprocess
    root = ROOT
    exe = Path(sys.executable)
    site = exe.parent.parent / "lib" / ("python%d.%d" % sys.version_info[:2]) / "site-packages"
    _require(sys.platform == "linux" and sys.flags.isolated and sys.flags.no_site
               and sys.dont_write_bytecode and sys.version_info[:3] == (3, 12, 10)
               and Path.cwd() == root and site.is_dir(), "isolated Linux venv required")
    def git(*args):
        return subprocess.check_output(["/usr/bin/git", "--no-optional-locks", *args], cwd=root,
                                       timeout=15, env={"PATH": "/usr/bin:/bin"})
    _require(not git("status", "--porcelain", "--untracked-files=all"), "dirty worktree")
    head = git("rev-parse", "HEAD").decode().strip()
    tree = git("rev-parse", "HEAD^{tree}").decode().strip()
    digest = hashlib.sha256()
    paths = [exe.resolve(), exe.parent.parent / "pyvenv.cfg"]
    for name in ("src", "tools"):
        paths.extend(p for p in (root / name).rglob("*") if p.is_file() or p.is_symlink())
    paths.extend(p for p in site.rglob("*") if p.is_file() or p.is_symlink())
    for p in sorted(paths):
        _require(not p.is_symlink() and p.resolve(strict=True) == p, "substituted loader path")
        with p.open("rb") as stream:
            digest.update(str(p).encode() + b"\0" + hashlib.file_digest(stream, "sha256").digest())
    return dict(head=head, tree=tree, executable=str(exe), inventory=digest.hexdigest(),
                host=hashlib.sha256(Path("/etc/machine-id").read_bytes()).hexdigest())


def _bootstrap():
    """Load only a separately attested, isolated checkout and native dependency tree."""
    if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode and sys.platform == "linux"):
        raise PermissionError("isolated owner launch required")
    anchor = Path("/etc/cpw-b1/pin.json")
    for item in (anchor.parent, anchor):
        info = item.lstat()
        if info.st_uid or info.st_mode & 0o022 or item.resolve(strict=True) != item:
            raise PermissionError("unsafe owner anchor")
    pin = json.loads(anchor.read_bytes())
    if pin["runtime"] != loader_identity():
        raise PermissionError("wrong runtime")
    site = Path(sys.executable).parent.parent / "lib/python3.12/site-packages"
    if not site.is_dir() or site.resolve(strict=True) != site:
        raise PermissionError("unsafe interpreter")
    sys.path.extend([str(site), str(ROOT)])
    from importlib.metadata import version
    _require(version("nautilus_trader") == "1.231.0" and version("websockets") == "15.0.1",
             "native dependency mismatch")


if __name__ == "__main__" and sys.argv[1:] == ["--owner-identity"]:
    try:
        print(json.dumps(loader_identity(), sort_keys=True))
    except Exception:
        raise SystemExit("unverified runtime; HOLD") from None
    raise SystemExit(0)

if __name__ == "__main__" and sys.argv[1:2] == ["--owner"]:
    try:
        _bootstrap()
    except Exception:
        raise SystemExit("owner pin unavailable; HOLD") from None

from src.execution import nautilus_binance_testnet as b1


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
            if params.get("type") == "LIMIT":
                data.update(price=params["price"], type="LIMIT")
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
        _guard_events(self, cache)


def _guard_events(self, cache):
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
    return _run_bound(config, permit, authority)


def _run_bound(config, permit, authority):
    operational = getattr(authority, "operational", False)
    card = b1._authorize(config, permit, authority)
    config = {"profile": b1.PROFILE, "trader_id": card["trader_id"],
              "symbols": [k.removesuffix("-PERP.BINANCE") for k in card["instruments"]]}

    cycle = card["actions"] == ["TWO_SYMBOL_CYCLE"]
    mutation = cycle or card["actions"] == ["LIMIT_BUY_CANCEL"]
    readback = card["actions"] == ["READBACK"]

    async def observe():
        transport, credentials = authority.open_transport(card) if mutation else authority.open_read_only(card)
        if readback:
            transport.prior = authority.trust.prior_cycle()
        b1.require(type(credentials) is tuple and len(credentials) == 2
                   and all(type(v) is str and v for v in credentials), "missing DEMO binding")
        b1.require(transport.account_fingerprint == card["account"], "wrong DEMO account")
        native_config = b1._native_config(config, *credentials)
        request = transport.request
        socket_class = transport.websocket_class()
        limits = card["limits"]
        count = weight = sockets = orders = cancels = 0
        approved = None
        current = None
        closed = False
        seen_ack = set()
        signed = card.get("order")
        reducing = False
        terminal = "FILLED" if cycle else "CANCELED"
        wire_order_id = None
        lookup = False

        def admit(ok):
            if not (ok and not closed and authority.active(card) and card["start"] <= time.time() < card["expiry"]
                    and not transport.ws_interrupted and not transport.uncertain_event
                    and not transport.query_failed):
                transport.uncertain_event = True
                raise PermissionError("B1 action scope exhausted")

        async def bounded(method, url, *args, **kwargs):
            nonlocal count, weight, orders, cancels, wire_order_id, lookup
            parts = urlsplit(url)
            verb = str(method).rsplit(".", 1)[-1].upper()
            charge = card["weights"].get(parts.path)
            mutation_allowed = False
            if mutation and parts.path == "/fapi/v1/order" and verb in ("POST", "DELETE", "GET"):
                admit(approved is not None and current is not None and current.synchronized
                      and not current.client._is_dual_side_position and current.node.kernel.cache.order(
                          approved.client_order_id) is approved)
                body = kwargs.get("body", args[1] if len(args) > 1 else None)
                pairs = parse_qsl(parts.query)
                if body:
                    pairs += parse_qsl(body.decode() if isinstance(body, bytes) else body)
                params = dict(pairs)
                symbol = signed["instrument_id"].removesuffix("-PERP.BINANCE")
                expected_id = "B1-" + signed["request_id"]
                admit(len(pairs) == len(params) and params.get("symbol") == symbol
                      and str(approved.client_order_id) == expected_id
                      and (cycle or not current.node.kernel.cache.positions_open()))
                if verb == "POST":
                    admit(orders == (leg_index if cycle else 0) and cancels == 0
                          and params.get("newClientOrderId") == expected_id
                          and params.get("side") == ("SELL" if reducing else "BUY") and params.get("type") == "LIMIT"
                          and params.get("timeInForce") == "GTC"
                          and params.get("positionSide", "BOTH") == "BOTH"
                          and params.get("reduceOnly", "false").lower() == ("true" if reducing else "false")
                          and set(params) <= {"symbol", "side", "type", "timeInForce", "quantity", "price",
                              "newClientOrderId", "positionSide", "reduceOnly", "timestamp", "recvWindow",
                              "signature", "newOrderRespType"}
                          and b1.decimal(params["quantity"]) == b1.decimal(signed["quantity"])
                          and b1.decimal(params["price"]) == b1.decimal(signed["limit_price"])
                          and b1.decimal(params["quantity"]) * b1.decimal(params["price"])
                          <= b1.decimal(limits["max_notional"]))
                    orders += 1
                elif verb == "GET":
                    admit(not lookup and cancels == (0 if cycle else 1) and approved.status.name == terminal
                          and params.get("orderId") == str(approved.venue_order_id)
                          and set(params) <= {"symbol", "orderId", "recvWindow", "timestamp", "signature"})
                    lookup = True
                else:
                    admit(not cycle and orders == 1 and cancels == 0 and approved.venue_order_id is not None
                          and params.get("origClientOrderId", expected_id) == expected_id
                          and params.get("orderId", str(approved.venue_order_id)) == str(approved.venue_order_id)
                          and ("orderId" in params or "origClientOrderId" in params)
                          and set(params) <= {"symbol", "orderId", "origClientOrderId",
                                                "timestamp", "recvWindow", "signature"})
                    cancels += 1
                mutation_allowed = True
            admit(parts.scheme + "://" + parts.netloc == b1.URLS["rest"] and not parts.fragment
                  and (verb == "GET" and (parts.path in b1.READ_PATHS or operational and parts.path in EXTRA_READS)
                       or verb == "POST" and parts.path == b1.LISTEN_KEY
                       or operational and verb == "DELETE" and parts.path == b1.LISTEN_KEY
                       or mutation_allowed)
                  and count < limits["max_requests"] and charge is not None
                  and weight + charge <= limits["max_weight"])
            if operational and verb == "POST" and mutation_allowed:
                # Budget for cancel, exact status, exposure snapshot and listen-key shutdown.
                reserve = ["/fapi/v1/order"] * 2 + ["/fapi/v3/positionRisk"] * 3 + [
                    "/fapi/v1/openOrders", "/fapi/v1/openAlgoOrders", b1.LISTEN_KEY]
                if cycle:
                    reserve += ["/fapi/v1/userTrades"] * 6 + ["/fapi/v1/allOrders"] * 2 + [
                        "/fapi/v1/allAlgoOrders", "/fapi/v3/positionRisk", "/fapi/v3/positionRisk",
                        "/fapi/v1/income"] * 2 + ["/fapi/v2/account", "/fapi/v1/symbolConfig"]
                if cycle and not reducing:
                    reserve += reserve + ["/fapi/v1/ticker/bookTicker", "/fapi/v1/premiumIndex"] * 2
                admit(count + 1 + len(reserve) <= limits["max_requests"]
                      and weight + charge + sum(card["weights"][k] for k in reserve) <= limits["max_weight"])
            count += 1
            weight += charge
            reply = await request(method, url, *args, **kwargs)
            if mutation_allowed:
                try:
                    ack = json.loads(reply.body)
                    admit(reply.status == 200 and ack["symbol"] == symbol and ack["clientOrderId"] == expected_id
                          and ack["status"] == ("NEW" if verb == "POST" else terminal)
                          and ack["side"] == ("SELL" if reducing else "BUY") and ack["type"] == "LIMIT"
                          and b1.decimal(ack["origQty"]) == b1.decimal(signed["quantity"])
                          and b1.decimal(ack["price"]) == b1.decimal(signed["limit_price"])
                          and b1.decimal(ack["executedQty"]) == (b1.decimal(signed["quantity"]) if cycle and verb == "GET" else 0)
                          and type(ack["orderId"]) is int and ack["orderId"] > 0
                          and (verb == "POST" or str(ack["orderId"]) == str(approved.venue_order_id)))
                    if verb == "POST":
                        wire_order_id = str(ack["orderId"])
                except Exception:
                    transport.uncertain_event = True
                    raise PermissionError("ambiguous acknowledgement") from None
            return reply

        class BoundedSocket:
            @staticmethod
            async def connect(loop_, config, handler, **kwargs):
                nonlocal sockets
                parts = urlsplit(config.url)
                admit(parts.scheme + "://" + parts.netloc == b1.URLS["stream"]
                      and not parts.fragment and sockets < limits["max_sockets"] and sockets == 0)
                sockets += 1

                def watch(raw):
                    event = json.loads(raw)
                    if operational and not 0 <= time.time_ns() // 1_000_000 - event["E"] <= 5000:
                        transport.uncertain_event = True
                    if event["e"] == "ORDER_TRADE_UPDATE":
                        row = event["o"]
                        status = row["X"]
                        if (approved is None or row["c"] != str(approved.client_order_id)
                                or status in seen_ack or status not in {"NEW", terminal}
                                or (status == "CANCELED" and cancels != 1)
                                or row["x"] != ("TRADE" if status == "FILLED" else status)
                                or b1.decimal(row["z"]) != (b1.decimal(signed["quantity"]) if status == "FILLED" else 0)
                                or row["s"] != signed["instrument_id"].removesuffix("-PERP.BINANCE")
                                or row["S"] != ("SELL" if reducing else "BUY") or row["o"] != "LIMIT" or row["f"] != "GTC"
                                or row["ps"] != "BOTH" or row["R"] is not reducing
                                or b1.decimal(row["q"]) != b1.decimal(signed["quantity"])
                                or b1.decimal(row["p"]) != b1.decimal(signed["limit_price"])):
                            transport.uncertain_event = True
                        if status == "FILLED" and ("NEW" not in seen_ack
                                or b1.decimal(row["l"]) != b1.decimal(signed["quantity"])
                                or row["N"] != "USDT" or b1.decimal(row["n"]) < 0):
                            transport.uncertain_event = True
                        seen_ack.add(status)
                    elif operational:
                        if (event["e"] != "ACCOUNT_UPDATE" or not cycle or approved is None
                                or event["a"]["m"] not in {"ORDER", "FUNDING_FEE"}
                                or any(pos["s"] != signed["instrument_id"].removesuffix("-PERP.BINANCE")
                                       or pos["ps"] != "BOTH" for pos in event["a"]["P"])):
                            transport.uncertain_event = True
                    handler(raw)

                return await socket_class.connect(loop_, config, watch if mutation or operational else handler, **kwargs)

        if operational:
            transport.admission = admit
        transport.request = bounded
        transport.websocket_class = lambda: BoundedSocket
        async with _native_session(config, transport, native_config) as state:
            result = b1.verify_read_first(state, card)
            if operational:
                await transport.snapshot(state)
                if readback:
                    result.update(readback=True, flat=True, legs=transport.prior["legs"])
                admit(not transport.uncertain_event and not transport.ws_interrupted)
                if mutation and not cycle:
                    target = card["order"]["instrument_id"].removesuffix("-PERP.BINANCE")
                    fee = b1.decimal(card["order"]["fee_reserve"])
                    admit(fee >= max(b1.decimal(transport._observations[target][k])
                                     for k in ("makerCommissionRate", "takerCommissionRate")))
            if mutation:
                current = state
                legs = card["order"] if cycle else [card["order"]]
                evidence = []
                for leg_index, signed in enumerate(legs):
                    reducing = cycle and leg_index % 2 == 1
                    seen_ack.clear()
                    lookup = False
                    wire_order_id = None
                    if cycle:
                        target = signed["instrument_id"].removesuffix("-PERP.BINANCE")
                        if leg_index:
                            await transport.refresh_quotes(state)
                        fee = b1.decimal(signed["fee_reserve"])
                        admit(fee >= max(b1.decimal(transport._observations[target][k])
                                         for k in ("makerCommissionRate", "takerCommissionRate")))
                        quotes, reference = transport.quotes, transport.references[signed["instrument_id"]]
                    else:
                        quotes, reference = transport.fresh_quotes()
                    cap = str(b1.decimal(signed["quantity"]) * b1.decimal(signed["limit_price"]))
                    caps = dict(order_cap=cap, gross_cap=cap, net_cap=cap, fee_reserve=signed["fee_reserve"])
                    intent = dict(request_id=signed["request_id"], instrument_id=signed["instrument_id"],
                                  target_qty="0" if reducing else signed["quantity"])
                    approved = b1.prepare_offline_order(state, intent, quotes, now_ns=time.time_ns(),
                        limits=caps, reference=reference, limit_price=signed["limit_price"])
                    admit(approved is not None and approved.is_reduce_only == reducing)
                    state.strategy.submit_order(approved)
                    for _ in range(40):
                        await asyncio.sleep(0.05 if operational else 0.005)
                        if approved.status.name in ("FILLED", "REJECTED") or (
                                not cycle and approved.status.name == "ACCEPTED"):
                            break
                    admit(str(approved.venue_order_id) == wire_order_id and approved.venue_order_id is not None)
                    if not cycle:
                        admit(seen_ack == {"NEW"} and orders == 1 and approved.status.name == "ACCEPTED"
                              and not approved.trade_ids)
                        state.strategy.cancel_order(approved)
                        for _ in range(40):
                            await asyncio.sleep(0.05 if operational else 0.005)
                            if approved.status.name == "CANCELED":
                                break
                    admit(seen_ack == {"NEW", terminal} and approved.status.name == terminal
                          and len(approved.trade_ids) == int(cycle))
                    from nautilus_trader.core.uuid import UUID4
                    from nautilus_trader.execution.messages import GenerateOrderStatusReport
                    command = GenerateOrderStatusReport(approved.instrument_id, approved.client_order_id,
                                                        approved.venue_order_id, UUID4(), time.time_ns())
                    report = await state.client.generate_order_status_report(command)
                    admit(report is not None and report.client_order_id == approved.client_order_id
                          and report.venue_order_id == approved.venue_order_id
                          and report.instrument_id == approved.instrument_id and report.order_status == approved.status
                          and report.account_id == approved.account_id and report.order_side == approved.side
                          and report.quantity == approved.quantity and report.price == approved.price
                          and report.filled_qty == approved.filled_qty)
                    if cycle:
                        evidence.append(await confirm_leg(state, approved, signed, reducing, evidence))
                    else:
                        mass, observed = await observe_mass(state)
                        admit(observed["complete_for_observation"] and mass is not None)
                    admit(not state.node.kernel.cache.orders_open() and not state.node.kernel.cache.orders_inflight()
                          and len(state.node.kernel.cache.positions_open()) == int(cycle and not reducing))
                result = dict(decision=b1.HOLD, read_first=True, orders=orders, cancels=cancels,
                              new_orders=False, resume=False)
                if cycle:
                    result["legs"] = evidence
                    result["flat"] = True
        admit(sockets == 1 and transport.socket.is_closed())
        if operational:
            admit(transport._closed_key)
            result.update(closed=True, digest=authority.card_sha256, head=card["head"],
                          requests=transport.requests, count=count, weight=weight,
                          observations=transport._observations, action=card["actions"][0])
        closed = True
        if not mutation:
            authority.observed(card)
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
                    if isinstance(transport, DemoTransport):
                        await client._ws_client.unsubscribe_user_data_stream()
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
    if argv is None and sys.argv[1:2] == ["--owner"]:
        try:
            return owner_cli(sys.argv[2:])
        except (Exception, KeyboardInterrupt):
            print(b1.HOLD, file=sys.stderr)
            return 1
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="requires an isolated offline process")
    parser.add_argument("--profile")
    parser.add_argument("--symbols", nargs="+", default=["BTCUSDT", "ETHUSDT"])
    args = parser.parse_args(argv)
    config = {"profile": args.profile, "symbols": args.symbols, "trader_id": "CPWB1-000000000001"}
    if not args.offline:
        b1.physical_node(config)
        return 0
    print(json.dumps(asyncio.run(proof(config)), default=str, indent=2))
    return 0




async def confirm_leg(state, order, signed, reducing, earlier):
    """A signed leg cannot advance until native, REST, position and cash evidence agree."""
    from nautilus_trader.core.nautilus_pyo3 import HttpMethod
    from nautilus_trader.core.uuid import UUID4
    from nautilus_trader.execution.messages import GenerateFillReports

    transport = state.transport
    cache = state.node.kernel.cache
    b1.require(str(order.venue_order_id) not in transport.known, "duplicate venue order")
    transport.known.add(str(order.venue_order_id))
    symbol = signed["instrument_id"].removesuffix("-PERP.BINANCE")
    before = b1.decimal(transport._observations["wallet"])
    await state.client._update_account_state()
    await asyncio.sleep(0)
    account, = cache.accounts()
    wallet = account.last_event.info
    after = b1.decimal(wallet["total_wallet_balance"])
    b1.require(after == b1.decimal(transport._observations["wallet"]) and
               b1.decimal(wallet["available_balance"]) > 0, "native wallet discrepancy")
    if reducing:
        b1.require(after == b1.decimal(wallet["available_balance"])
                   and not any(b1.decimal(wallet[k]) for k in ("total_initial_margin", "total_maint_margin")),
                   "residual margin")
    # A flat account may omit closed orders. Only the targeted native order and fill
    # reports can settle those, and every open exposure is checked independently.
    mass = await state.client.generate_mass_status(lookback_mins=None)
    b1.require(mass is not None and mass.account_id == account.id and not transport.query_failed
               and not transport.uncertain_event and not transport.ws_interrupted, "uncertain mass report")
    positions = [r for rows in mass.position_reports.values() for r in rows]
    if reducing:
        b1.require(not positions and not cache.positions_open() and not cache.orders_open(), "residual position")
    else:
        position, = positions
        native, = cache.positions_open()
        b1.require(position.instrument_id == native.instrument_id == order.instrument_id
                   and position.account_id == native.account_id == account.id
                   and position.quantity == native.quantity == order.quantity
                   and position.position_side.name == native.side.name == "LONG", "position mismatch")
    b1.require(all(str(o.venue_order_id) in transport.known and o.order_status.name == "FILLED"
                   for o in mass.order_reports.values()), "unexpected mass order")
    command = GenerateFillReports(order.instrument_id, order.venue_order_id, None, None, UUID4(), time.time_ns())
    fills = await state.client.generate_fill_reports(command)
    matches = [f for f in fills if f.venue_order_id == order.venue_order_id]
    # The active-symbol report is empty after a close. Query the specific order
    # through the pinned venue client and use the same native FillReport parser.
    targeted = await state.client._http_account.query_user_trades(
        symbol=order.instrument_id.symbol.value, order_id=int(order.venue_order_id.value))
    row, = targeted
    matches.append(row.parse_to_fill_report(account_id=account.id, instrument_id=order.instrument_id,
                                            report_id=UUID4(), ts_init=time.time_ns(), use_position_ids=False))
    event, = [e for e in order.events if type(e).__name__ == "OrderFilled"]
    b1.require((reducing or len(matches) >= 2) and len(matches) <= 3 and all(f.trade_id == event.trade_id and f.instrument_id == order.instrument_id
               and f.account_id == event.account_id and f.order_side == event.order_side
               and f.last_qty == event.last_qty and f.last_px == event.last_px
               and f.commission == event.commission and f.liquidity_side == event.liquidity_side
               for f in matches), "native fill discrepancy")
    client = state.client._http_client
    async def history(name):
        return json.loads(await client.sign_request(HttpMethod.GET, "/fapi/v1/" + name,
                        {"symbol": symbol, "timestamp": str(time.time_ns() // 1_000_000)}))
    orders = await history("allOrders")
    b1.require(len(orders) == (2 if reducing else 1) and all(o["status"] == "FILLED"
               and o["symbol"] == symbol and str(o["orderId"]) in transport.known for o in orders),
               "history incomplete")
    trades = await history("userTrades")
    entries = [r for r in trades if str(r["orderId"]) == str(order.venue_order_id)]
    trade, = entries
    b1.require(str(trade["id"]) == str(event.trade_id) and trade["symbol"] == symbol
               and trade["side"] == order.side.name and trade["commissionAsset"] == "USDT"
               and b1.decimal(trade["commission"]) == event.commission.as_decimal()
               and b1.decimal(trade["qty"]) == event.last_qty.as_decimal()
               and b1.decimal(trade["price"]) == event.last_px.as_decimal(), "unmatched venue economics")
    fee = event.commission.as_decimal()
    pnl = b1.decimal(trade["realizedPnl"])
    b1.require(0 <= fee <= b1.decimal(signed["fee_reserve"]) * event.last_qty.as_decimal()
               * event.last_px.as_decimal() and (reducing or pnl == 0), "fee or realized PnL conflict")
    income = await history("income")
    b1.require(all(i["asset"] == "USDT" and i["symbol"] == symbol and i["incomeType"] in
                   {"COMMISSION", "REALIZED_PNL", "FUNDING_FEE"} for i in income)
               and len({i["tranId"] for i in income}) == len(income), "unknown income history")
    previous = [e for e in earlier if e["symbol"] == symbol]
    funding = sum(b1.decimal(i["income"]) for i in income if i["incomeType"] == "FUNDING_FEE")
    prior_funding = b1.decimal(previous[-1]["funding_total"]) if previous else b1.D(0)
    b1.require(sum(b1.decimal(i["income"]) for i in income if i["incomeType"] == "COMMISSION")
               == -fee - sum(b1.decimal(e["fee"]) for e in previous)
               and sum(b1.decimal(i["income"]) for i in income if i["incomeType"] == "REALIZED_PNL")
               == pnl + sum(b1.decimal(e["realized"]) for e in previous)
               and after - before == pnl - fee + funding - prior_funding, "cash conservation failure")
    if reducing:
        b1.require(len(previous) == 1 and len(trades) == 2, "incomplete round trip")
        b1.require(pnl == (event.last_px.as_decimal() - b1.decimal(previous[0]["price"]))
                   * event.last_qty.as_decimal(), "realized PnL mismatch")
    else:
        b1.require(len(trades) == 1, "unexpected fill")
    return dict(symbol=symbol, reduce_only=reducing, quantity=str(event.last_qty), price=str(event.last_px),
                fee=str(fee), realized=str(pnl), funding_total=str(funding), before=str(before), after=str(after),
                trade_hash=hashlib.sha256(canonical(trade)).hexdigest(),
                order_hash=hashlib.sha256(str(order.venue_order_id).encode()).hexdigest(),
                flat=reducing)



class DemoTransport:
    """Bounded native HTTP/WS seam. One TLS connection per request, no redirects or retries."""
    operational = True

    def __init__(self, card, key):
        self.card = card
        self.account_fingerprint = hashlib.sha256(key.encode("ascii")).hexdigest()
        self.margin_mode = None
        self.requests = []
        self.ws_interrupted = self.uncertain_event = self.query_failed = False
        self.listen_key = None
        self.socket = None
        self._closed_key = False
        self._observations = {}
        self.admission = None
        self.known = set()
        self.prior = None

    def hold_on_uncertain_events(self, cache):
        _guard_events(self, cache)

    def _http(self, verb, target, headers):
        import http.client
        import ssl
        conn = http.client.HTTPSConnection("demo-fapi.binance.com", 443, timeout=3,
                                           context=ssl.create_default_context())
        try:
            self.admission(True)
            conn.request(verb, target, headers=headers)
            reply = conn.getresponse()
            b1.require(reply.status == 200, "DEMO REST status refused")
            data = reply.read(8_388_609)
            b1.require(0 < len(data) <= 8_388_608, "DEMO body refused")
            return data
        finally:
            conn.close()

    async def request(self, method, url, headers=None, body=None, keys=None, timeout_secs=None):
        try:
            parts = urlsplit(url)
            verb = str(method).rsplit(".", 1)[-1].upper()
            path = parts.path
            b1.require(parts.scheme == "https" and parts.netloc == "demo-fapi.binance.com"
                       and not parts.fragment and not body and headers and not self.ws_interrupted
                       and not self.uncertain_event and not self.query_failed, "DEMO transport refused")
            args = parse_qsl(parts.query, strict_parsing=True)
            params = dict(args)
            symbols = {n.removesuffix("-PERP.BINANCE") for n in self.card["instruments"]}
            b1.require(len(params) == len(args) and params.get("symbol") in symbols | {None}
                       and not ({"symbols", "listenKey"} & params.keys()), "unapproved query")
            b1.require(hashlib.sha256(headers["X-MBX-APIKEY"].encode("ascii")).hexdigest()
                       == self.account_fingerprint, "key mismatch")
            if path not in {"/fapi/v1/time", "/fapi/v1/exchangeInfo", b1.LISTEN_KEY,
                            "/fapi/v1/ticker/bookTicker", "/fapi/v1/premiumIndex"}:
                b1.require("signature" in params and "timestamp" in params and
                           abs(int(params["timestamp"]) - time.time_ns() // 1_000_000) <= 5000,
                           "unsigned or stale native request")
            b1.require((verb == "GET" and path in b1.READ_PATHS | EXTRA_READS)
                       or (path == b1.LISTEN_KEY and verb in ("POST", "DELETE"))
                       or (path == "/fapi/v1/order" and self.card["actions"] in (["LIMIT_BUY_CANCEL"], ["TWO_SYMBOL_CYCLE"])
                           and verb in ("GET", "POST", "DELETE")), "route denied")
            if path == b1.LISTEN_KEY:
                b1.require(verb == ("POST" if self.listen_key is None else "DELETE")
                           and not self._closed_key and not params, "listen key lifecycle")
            target = path + ("?" + parts.query if parts.query else "")
            b1.require(self.admission is not None, "unbound transport")
            self.admission(True)
            raw = await asyncio.to_thread(self._http, verb, target, headers)
            data = json.loads(raw)
            name = path.rsplit("/", 1)[-1]
            entry = {"method": verb, "route": name, "symbol": params.get("symbol")}
            self.requests.append(entry)
            if path == b1.LISTEN_KEY and verb == "POST":
                self.listen_key = data["listenKey"]
                b1.require(re.fullmatch(r"[A-Za-z0-9_-]{12,256}", self.listen_key), "invalid stream key")
            elif path == b1.LISTEN_KEY:
                b1.require(data == {}, "listen key cleanup uncertain")
                self._closed_key = True
            elif name == "time":
                b1.require(abs(time.time_ns() // 1_000_000 - data["serverTime"]) <= 2400, "clock drift")
            elif name == "account":
                b1.require(data["canTrade"] is True and not data.get("multiAssetsMargin", False)
                           and (self.known or not any(b1.decimal(p["positionAmt"]) for p in data["positions"])),
                           "unexpected account exposure")
                b1.require(data.get("multiAssetsMargin", False) is False
                           and all(r["asset"] == "USDT" or not b1.decimal(r["walletBalance"])
                                   for r in data["assets"]), "unexpected collateral")
                self._observations["wallet"] = data["totalWalletBalance"]
                self._observations["available"] = data["availableBalance"]
            elif name == "symbolConfig":
                chosen = [s for s in data if s["symbol"] in symbols]
                b1.require(len(chosen) == len(symbols) and {i["symbol"] for i in chosen} == symbols
                           and all(i["marginType"] == "CROSSED" and 0 < i["leverage"]
                                   <= self.card["limits"]["max_leverage"] for i in chosen), "margin mismatch")
                self.margin_mode = "CROSSED"
                self._observations["leverage"] = {s["symbol"]: s["leverage"] for s in chosen}
            elif name in {"openOrders", "openAlgoOrders", "allAlgoOrders", "positionRisk"}:
                b1.require(type(data) is list and not any(name != "positionRisk" or
                           (not self.known and b1.decimal(p["positionAmt"])) for p in data), "external exposure")
            elif name in {"userTrades", "allOrders"}:
                b1.require(type(data) is list and params.get("symbol") in symbols, "history scope")
                entry.update(filters={k: params[k] for k in ("symbol", "startTime", "endTime", "limit",
                                                              "orderId", "fromId") if k in params},
                             response_sha256=hashlib.sha256(raw).hexdigest(), rows=len(data))
                if self.prior is None:
                    b1.require(all(str(i["orderId"]) in self.known for i in data), "unexpected account history")
                else:
                    legs = [leg for leg in self.prior["legs"] if leg["symbol"] == params["symbol"]]
                    hashes = ([hashlib.sha256(canonical(i)).hexdigest() for i in data] if name == "userTrades"
                              else [hashlib.sha256(str(i["orderId"]).encode()).hexdigest() for i in data])
                    field = "trade_hash" if name == "userTrades" else "order_hash"
                    b1.require(sorted(hashes) == sorted(leg[field] for leg in legs)
                               and all(i["symbol"] == params["symbol"] for i in data)
                               and (name != "allOrders" or all(i["status"] == "FILLED" for i in data)),
                               "readback mismatch")
            return SimpleNamespace(status=200, headers={}, body=raw)
        except Exception:
            self.query_failed = True
            raise PermissionError("DEMO request refused; HOLD") from None

    def websocket_class(self):
        owner = self

        class Socket:
            @classmethod
            async def connect(cls, loop_, config, handler, **kwargs):
                from websockets.asyncio.client import connect
                import ssl

                class Direct(connect):
                    def process_redirect(self, exc):
                        return exc

                b1.require(owner.socket is None and owner.listen_key and not config.has_proxy_url
                           and config.url == b1.URLS["stream"] + "/ws?listenKey=" + owner.listen_key,
                           "unexpected private stream")
                instance = cls()
                instance.handler = handler
                instance.closing = False
                try:
                    owner.admission(True)
                    instance.conn = await Direct(config.url, proxy=None, ssl=ssl.create_default_context(),
                                                 open_timeout=3, close_timeout=2, ping_interval=None,
                                                 max_size=1_048_576, logger=logging.getLogger("b1.private"))
                except Exception:
                    owner.ws_interrupted = True
                    raise PermissionError("private stream unavailable") from None
                owner.socket = instance
                instance.task = asyncio.create_task(instance.receive())
                return instance

            async def receive(self):
                try:
                    async for frame in self.conn:
                        if not self.closing:
                            self.handler(frame.encode() if isinstance(frame, str) else frame)
                except Exception:
                    owner.ws_interrupted = True
                finally:
                    if not self.closing:
                        owner.ws_interrupted = True

            async def disconnect(self):
                self.closing = True
                await self.conn.close()
                await self.task

            def is_closed(self):
                return self.conn.state.name == "CLOSED" and self.task.done()

            def is_disconnecting(self):
                return self.closing and not self.is_closed()

            def is_reconnecting(self):
                return False

        return Socket

    async def snapshot(self, state):
        """Request exact history even when a flat native mass query omits the symbols."""
        from nautilus_trader.core.nautilus_pyo3 import HttpMethod
        client = state.client._http_client
        for instrument in state.client._instrument_provider.list_all():
            symbol = instrument.id.symbol.value.removesuffix("-PERP")
            for name in ("allOrders", "allAlgoOrders", "userTrades"):
                await client.sign_request(HttpMethod.GET, "/fapi/v1/" + name,
                                          {"symbol": symbol, "timestamp": str(time.time_ns() // 1_000_000)})
            for name in ("commissionRate", "income"):
                payload = {"symbol": symbol, "timestamp": str(time.time_ns() // 1_000_000)}
                value = json.loads(await client.sign_request(HttpMethod.GET, "/fapi/v1/" + name, payload))
                if name == "income":
                    b1.require(type(value) is list, "income unavailable")
                    if self.prior is None:
                        b1.require(not value, "unreconciled income")
                    else:
                        legs = [leg for leg in self.prior["legs"] if leg["symbol"] == symbol]
                        b1.require(all(i["symbol"] == symbol and i["asset"] == "USDT" and i["incomeType"] in
                                       {"COMMISSION", "REALIZED_PNL", "FUNDING_FEE"} for i in value)
                                   and len({i["tranId"] for i in value}) == len(value), "income lineage")
                        totals = {k: sum(b1.decimal(i["income"]) for i in value if i["incomeType"] == k)
                                  for k in ("COMMISSION", "REALIZED_PNL", "FUNDING_FEE")}
                        b1.require(totals["COMMISSION"] == -sum(b1.decimal(x["fee"]) for x in legs)
                                   and totals["REALIZED_PNL"] == sum(b1.decimal(x["realized"]) for x in legs)
                                   and totals["FUNDING_FEE"] == b1.decimal(legs[-1]["funding_total"]),
                                   "historical cash conflict")
                else:
                    b1.require(value["symbol"] == symbol, "commission identity")
                    self._observations[symbol] = {k: str(b1.decimal(value[k]))
                                                  for k in ("makerCommissionRate", "takerCommissionRate")}
        await self.refresh_quotes(state)

    async def refresh_quotes(self, state):
        from nautilus_trader.core.nautilus_pyo3 import HttpMethod
        from nautilus_trader.model.data import QuoteTick
        client = state.client._http_client
        quotes = {}
        references = {}
        for instrument in state.client._instrument_provider.list_all():
            symbol = instrument.id.symbol.value.removesuffix("-PERP")
            def get(path):
                return client.send_request(HttpMethod.GET, path, {"symbol": symbol})
            book = json.loads(await get("/fapi/v1/ticker/bookTicker"))
            mark = json.loads(await get("/fapi/v1/premiumIndex"))
            now = time.time_ns()
            b1.require(book["symbol"] == mark["symbol"] == symbol and
                       all(0 <= now - t["time"] * 1_000_000 <= 5_000_000_000 for t in (book, mark)),
                       "invalid quote observation")
            quotes[str(instrument.id)] = QuoteTick(instrument.id, instrument.make_price(book["bidPrice"]),
                instrument.make_price(book["askPrice"]), instrument.make_qty(book["bidQty"]),
                instrument.make_qty(book["askQty"]), book["time"] * 1_000_000, now)
            references[str(instrument.id)] = (mark["markPrice"], mark["time"] * 1_000_000)
            self._observations[symbol].update({k: str(b1.decimal(mark[k])) for k in
                                               ("indexPrice", "markPrice", "lastFundingRate")})
        self.quotes, self.references = quotes, references

    def fresh_quotes(self):
        return self.quotes, self.references[self.card["order"]["instrument_id"]]



# The non-root operator has read access to the root-owned pin and grant.
# The runner cannot write either, or create a replacement for an absent pin.
OWNER = Path("/etc/cpw-b1")
STATE = Path("/var/lib/cpw-b1")
WEIGHTS = {"exchangeInfo": 1, "time": 1, "account": 5, "positionRisk": 5, "symbolConfig": 5,
           "dual": 30, "openOrders": 40, "openAlgoOrders": 40, "allAlgoOrders": 5, "allOrders": 5, "userTrades": 5,
           "listenKey": 1, "commissionRate": 20, "income": 30, "bookTicker": 2, "premiumIndex": 1,
           "order": 1}
EXTRA_READS = {"/fapi/v1/allAlgoOrders", "/fapi/v1/commissionRate", "/fapi/v1/income", "/fapi/v1/ticker/bookTicker",
               "/fapi/v1/premiumIndex"}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def private_file(path, data, mode=0o600):
    """Exclusive, durable publication. Partial writes permanently deny reuse."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    directory = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def protected(path, uid, directory=False):
    import stat
    info = path.lstat()
    b1.require(path.is_absolute() and path.resolve(strict=True) == path and info.st_uid == uid
               and not info.st_mode & 0o022 and (stat.S_ISDIR(info.st_mode) if directory
               else stat.S_ISREG(info.st_mode) and info.st_nlink == 1), "unsafe owner path")
    return info


def verify_pin():
    import pwd
    protected(OWNER, 0, True)
    path = OWNER / "pin.json"
    protected(path, 0)
    pin = json.loads(path.read_bytes())
    b1.require(set(pin) == {"public_key", "runtime", "operator", "session", "secret_ref", "account"}
               and pin["runtime"] == loader_identity() and len(bytes.fromhex(pin["public_key"])) == 32,
               "owner pin mismatch")
    uid = pwd.getpwnam(pin["operator"]).pw_uid
    b1.require(uid != 0 and os.getuid() == os.geteuid() and os.getuid() in (0, uid), "wrong operator")
    protected(STATE, uid, True)
    b1.require(not STATE.stat().st_mode & 0o077, "state must be private")
    return pin, uid


def prepare(pin, facts):
    """Offline canonical candidate from independently supplied UI and public instrument facts."""
    import secrets
    b1.require(set(facts) == {"symbols", "wallet", "max_leverage", "start", "expiry", "max_requests",
                               "max_weight", "max_seconds", "trader_id", "metadata", "action"}
               or set(facts) == {"symbols", "wallet", "max_leverage", "start", "expiry", "max_requests",
                                 "max_weight", "max_seconds", "trader_id", "metadata", "action",
                                 "prior_read", "order"}, "unexpected inputs")
    cycle = facts["action"] == "TWO_SYMBOL_CYCLE"
    mutation = cycle or facts["action"] == "LIMIT_BUY_CANCEL"
    readback = facts["action"] == "READBACK"
    b1.require(((mutation or readback) and {"prior_read", "order"} <= facts.keys()) or
               (facts["action"] == "READ_FIRST" and "order" not in facts), "separate action required")
    symbols = facts["symbols"]
    config = dict(profile=b1.PROFILE, symbols=symbols, trader_id=facts["trader_id"])
    b1.validate_profile(config)
    metadata = facts["metadata"]
    b1.require(set(metadata) == set(symbols) and all(metadata[s]["symbol"] == s for s in symbols),
               "metadata mismatch")
    import msgspec
    from nautilus_trader.adapters.binance.futures.providers import _symbol_info_to_dict
    from nautilus_trader.adapters.binance.futures.schemas.market import BinanceFuturesSymbolInfo
    instruments = {}
    for symbol in symbols:
        row = msgspec.json.decode(canonical(metadata[symbol]), type=BinanceFuturesSymbolInfo)
        instruments[symbol + "-PERP.BINANCE"] = hashlib.sha256(canonical(_symbol_info_to_dict(row))).hexdigest()
    limits = {k: facts[k] for k in ("wallet", "max_leverage", "max_requests", "max_weight", "max_seconds")}
    limits.update(max_sockets=1, margin_mode="CROSSED", max_orders=int(mutation), max_cancels=int(mutation),
                  max_notional="0")
    paths = b1.READ_PATHS | EXTRA_READS | {b1.LISTEN_KEY}
    card = {k: pin[k] for k in ("operator", "session", "account", "secret_ref")}
    card.update(owner="Karl", head=pin["runtime"]["head"], instruments=instruments,
                nonce=secrets.token_hex(16), start=facts["start"], expiry=facts["expiry"],
                actions=[facts["action"]], limits=limits, routes=b1.URLS, profile=b1.PROFILE,
                mode="ONE_WAY_NETTING", native=b1.VERSION, trader_id=facts["trader_id"])
    if readback:
        card.update(prior_read=facts["prior_read"], order=facts["order"])
    if mutation:
        card.update(prior_read=facts["prior_read"], order=facts["order"])
        paths |= {"/fapi/v1/order"}
        legs = card["order"] if cycle else [card["order"]]
        limits["max_notional"] = str(sum(b1.decimal(leg["quantity"]) * b1.decimal(leg["limit_price"])
                                         for leg in legs))
        if cycle:
            limits.update(max_orders=4, max_cancels=0)
    card["weights"] = {p: WEIGHTS[p.rsplit("/", 1)[-1]] for p in paths}
    b1.require(0 < card["expiry"] - card["start"] <= limits["max_seconds"] <= 300
               and 0 < limits["max_requests"] <= 160 and 0 < limits["max_weight"] <= 2400,
               "bounded window or budget required")
    return canonical(card)


def append_only(path, install=False):
    """Reject filesystems without a kernel-enforced, non-truncatable owner witness."""
    import array
    import fcntl
    import subprocess
    if install:
        subprocess.run(["/usr/bin/chattr", "+a", str(path)], check=True, timeout=5,
                       env={"PATH": "/usr/bin:/bin"}, capture_output=True)
    flags = array.array("L", [0])
    with path.open("rb") as stream:
        fcntl.ioctl(stream, 0x80086601, flags)  # Linux x86_64 FS_IOC_GETFLAGS
    b1.require(flags[0] & 0x20, "append-only witness required")


class InstalledGrant:
    operational = True
    def __init__(self, pin, uid, raw, signature, installation=False):
        self.card = json.loads(raw)
        self.card_sha256 = hashlib.sha256(raw).hexdigest()
        self.public_key = bytes.fromhex(pin["public_key"])
        self.binding = {k: v for k, v in self.card.items() if k not in
                        ("native", "profile", "routes", "mode", "trader_id")}
        self.pin = pin
        self.prior_nonce = None
        self.uid = uid
        self.nonce = self.card["nonce"]
        b1.require(re.fullmatch("[0-9a-f]{32}", self.nonce), "bad nonce")
        self.grant = OWNER / (self.nonce + ".approved")
        self.store = STATE / (self.nonce + ".sqlite")
        self.witness = OWNER / (self.nonce + ".ledger")
        self.burn = STATE / (self.nonce + ".used")
        self.permit = raw, signature
        self.config = dict(profile=b1.PROFILE, trader_id=self.card["trader_id"],
                           symbols=[s.removesuffix("-PERP.BINANCE") for s in self.card["instruments"]])
        self._check_context()
        b1._authorize(self.config, self.permit, self, verify_only=True)
        if not installation:
            b1.require(os.getuid() == uid, "operator launch only")
            self._check_installation()

    def _check_context(self):
        card = self.card
        b1.require(card["head"] == self.pin["runtime"]["head"] and self.runtime_identity() ==
                   {k: card[k] for k in ("operator", "session", "account", "secret_ref")}, "unbound operator")
        paths = b1.READ_PATHS | EXTRA_READS | {b1.LISTEN_KEY}
        if card["actions"] not in (["READ_FIRST"], ["READBACK"]):
            paths |= {"/fapi/v1/order"}
        b1.require(card["weights"] == {p: WEIGHTS[p.rsplit("/", 1)[-1]] for p in paths}
                   and card["limits"]["max_sockets"] == 1 and card["limits"]["max_seconds"] <= 300
                   and card["limits"]["max_requests"] <= 160 and card["limits"]["max_weight"] <= 2400,
                   "operational budget mismatch")

    def runtime_identity(self):
        return {k: self.pin[k] for k in ("operator", "session", "account", "secret_ref")}

    def _check_installation(self):
        protected(self.grant, 0)
        record = json.loads(self.grant.read_bytes())
        info = protected(self.store, self.uid)
        append_only(self.witness)
        witness = protected(self.witness, self.uid)
        b1.require(witness.st_size == 0, "consumed owner witness")
        self.store_identity = info.st_dev, info.st_ino
        if "prior_read" in self.card and self.card["actions"] != ["READBACK"]:
            prior = OWNER / (self.card["prior_read"] + ".observed")
            protected(prior, 0)
            self.prior_nonce = json.loads(prior.read_bytes())["nonce"]
        b1.require(record == dict(digest=self.card_sha256, pin=hashlib.sha256(canonical(self.pin)).hexdigest(),
                                  witness=[witness.st_dev, witness.st_ino], store=list(self.store_identity),
                                  database=hashlib.sha256(self.store.read_bytes()).hexdigest())
                   and not self.burn.exists() and not self.revoked(), "used, revoked or replaced grant")

    def revoked(self):
        return ((OWNER / (self.nonce + ".revoked")).exists() or not self.grant.exists()
                or self.prior_nonce is not None and ((OWNER / (self.prior_nonce + ".revoked")).exists()
                or not (OWNER / (self.card["prior_read"] + ".observed")).exists()))

    def prior_cycle(self):
        bind = self.card["order"]
        previous = bind["cycle_nonce"]
        path = STATE / (previous + ".receipt")
        protected(path, self.uid)
        raw = path.read_bytes()
        receipt = json.loads(raw)
        approval = OWNER / (previous + ".approved")
        protected(approval, 0)
        proof = json.loads(approval.read_bytes())
        b1.require(hashlib.sha256(raw).hexdigest() == bind["receipt_sha256"]
                   and proof["digest"] == receipt["digest"] == self.card["prior_read"]
                   and proof["pin"] == hashlib.sha256(canonical(self.pin)).hexdigest()
                   and receipt["head"] == self.card["head"] and receipt["action"] == "TWO_SYMBOL_CYCLE"
                   and receipt["closed"] and receipt["flat"] and receipt["decision"] == b1.HOLD
                   and receipt["resume"] is False and receipt["new_orders"] is False
                   and len(receipt["legs"]) == 4 and receipt["legs"][-1]["flat"]
                   and {leg["symbol"] + "-PERP.BINANCE" for leg in receipt["legs"]} == set(self.card["instruments"])
                   and b1.decimal(receipt["legs"][-1]["after"]) == b1.decimal(self.card["limits"]["wallet"]),
                   "unverified cycle proof")
        return receipt

    def install(self):
        import sqlite3
        b1.require(os.getuid() == 0 and not self.grant.exists() and not self.burn.exists()
                   and not (OWNER / (self.nonce + ".revoked")).exists(), "owner installation refused")
        if self.card["actions"] == ["READBACK"]:
            self.prior_cycle()
        private_file(self.store, b"")
        db = sqlite3.connect(self.store)
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("CREATE TABLE b1_permits(nonce TEXT PRIMARY KEY, digest TEXT UNIQUE, context TEXT, "
                       "expiry INTEGER, action TEXT, state TEXT)")
            context = b1.DemoAuthority._context(self.card)
            if self.card["actions"] not in (["READ_FIRST"], ["READBACK"]):
                prior = self.card["prior_read"]
                path = OWNER / (prior + ".observed")
                protected(path, 0)
                read = json.loads(path.read_bytes())
                b1.require(read["digest"] == prior and read["context"] == context and read["expiry"] > time.time()
                           and not (OWNER / (read["nonce"] + ".revoked")).exists(), "prior read unavailable")
                private_file(OWNER / (prior + ".assigned"), self.card_sha256.encode(), 0o644)
                db.execute("INSERT INTO b1_permits VALUES(?,?,?,?,?,?)",
                           (read["nonce"], prior, context, read["expiry"], "READ_FIRST", "OBSERVED"))
            db.execute("INSERT INTO b1_permits VALUES(?,?,?,?,?,?)",
                       (self.nonce, self.card_sha256, context, self.card["expiry"], self.card["actions"][0], "APPROVED"))
            db.commit()
        finally:
            db.close()
        os.chown(self.store, self.uid, -1)
        info = protected(self.store, self.uid)
        private_file(self.witness, b"")
        os.chown(self.witness, self.uid, -1)
        append_only(self.witness, install=True)
        witness = protected(self.witness, self.uid)
        record = dict(witness=[witness.st_dev, witness.st_ino], digest=self.card_sha256, pin=hashlib.sha256(canonical(self.pin)).hexdigest(),
                      store=[info.st_dev, info.st_ino], database=hashlib.sha256(self.store.read_bytes()).hexdigest())
        private_file(self.grant, canonical(record), 0o644)
        return {"installed": self.card_sha256, "nonce": self.nonce}

    def burn_once(self):
        self._check_installation()
        with self.witness.open("ab", buffering=0) as ledger:
            b1.require(ledger.write(b"1") == 1, "witness write failed")
            os.fsync(ledger.fileno())
            b1.require(os.fstat(ledger.fileno()).st_size == 1, "witness race")
        private_file(self.burn, self.card_sha256.encode())
        private_file(STATE / (self.card_sha256 + ".used"), self.nonce.encode())

    def open_transport(self, card):
        import getpass
        import warnings
        b1.require(sys.stdin.isatty() and sys.stderr.isatty(), "private terminal required")
        warnings.simplefilter("error", getpass.GetPassWarning)
        key = getpass.getpass("DEMO key: ")
        b1.require(hashlib.sha256(key.encode("ascii")).hexdigest() == card["account"], "account key mismatch")
        secret = getpass.getpass("DEMO secret: ")
        b1.require(bool(secret) and not self.revoked(), "missing key or revoked")
        return DemoTransport(card, key), (key, secret)


def owner_cli(argv):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("action", choices=["prepare", "install", "run", "confirm-read", "revoke"])
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path, nargs="?")
    parser.add_argument("--signature", type=Path)
    args = parser.parse_args(argv)
    if args.action == "revoke":
        protected(OWNER, 0, True)
        b1.require(os.getuid() == 0 and re.fullmatch("[0-9a-f]{32}", str(args.input)), "owner only")
        private_file(OWNER / (str(args.input) + ".revoked"), b"REVOKED", 0o644)
        return 0
    pin, uid = verify_pin()
    if args.action == "prepare":
        b1.require(args.output is not None and os.getuid() == uid, "operator only")
        raw = prepare(pin, json.loads(args.input.read_bytes()))
        private_file(args.output, raw)
        private_file(args.output.with_suffix(".message"), b"CPW/B1-E/DEMO/v1\0" + raw)
        print(hashlib.sha256(raw).hexdigest())
        return 0
    admin = args.action != "run"
    b1.require(os.getuid() == (0 if admin else uid), "wrong role")
    grant = InstalledGrant(pin, uid, args.input.read_bytes(), args.signature.read_bytes(), admin)
    if args.action == "install":
        print(json.dumps(grant.install()))
    elif args.action == "confirm-read":
        b1.require(grant.card["actions"] == ["READ_FIRST"] and not grant.revoked(), "invalid prior")
        protected(grant.grant, 0)
        protected(grant.burn, uid)
        append_only(grant.witness)
        b1.require(protected(grant.witness, uid).st_size == 1, "missing burn proof")
        protected(grant.store, uid)
        proof = STATE / (grant.nonce + ".receipt")
        protected(proof, uid)
        receipt = json.loads(proof.read_bytes())
        b1.require(receipt["digest"] == grant.card_sha256 and receipt["read_first"] is True
                   and receipt["decision"] == b1.HOLD and receipt["resume"] is False
                   and receipt["new_orders"] is False and receipt["closed"] is True
                   and grant.burn.read_text() == grant.card_sha256, "unconfirmed read")
        import sqlite3
        with sqlite3.connect(grant.store.as_uri() + "?mode=ro", uri=True) as db:
            context = b1.DemoAuthority._context(grant.card)
            b1.require(db.execute("SELECT state FROM b1_permits WHERE nonce=? AND digest=? AND context=?",
                                  (grant.nonce, grant.card_sha256, context)).fetchone() == ("OBSERVED",),
                       "unverified durable read")
        private_file(OWNER / (grant.card_sha256 + ".observed"),
                     canonical(dict(digest=grant.card_sha256, context=context, expiry=grant.card["expiry"],
                                    nonce=grant.nonce, receipt=hashlib.sha256(proof.read_bytes()).hexdigest())), 0o644)
        print(grant.card_sha256)
    else:
        logging.disable(logging.CRITICAL)
        result = _run_bound(grant.config, grant.permit, b1.DemoAuthority(grant))
        private_file(STATE / (grant.nonce + ".receipt"), canonical(result))
        print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
