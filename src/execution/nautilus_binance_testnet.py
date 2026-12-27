"""B1 DEMO-only admission and native observations. Physical access stays gated.

No credentials are read here. Offline transport injection is owned by the manual
proof runner. Native Nautilus owns orders, positions, account and reconciliation.
"""
from __future__ import annotations

from decimal import Decimal as D, InvalidOperation
import hashlib
import importlib.metadata
import json
import os
import re

PROFILE = "NONCAPITAL_BINANCE_USDM_DEMO"
VERSION = "1.231.0"
HOLD = "FROZEN / RECONCILIATION_REQUIRED / NO_NEW_ORDERS / NO_RESUME"
URLS = {"rest": "https://demo-fapi.binance.com", "stream": "wss://demo-fstream.binance.com",
        "public_stream": "wss://demo-fstream.binance.com",
        "ws_api": "wss://testnet.binancefuture.com/ws-fapi/v1"}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def validate_profile(config):
    require(not ({"BINANCE_API_KEY", "BINANCE_API_SECRET", "BINANCE_ED25519_API_KEY",
                  "BINANCE_ED25519_API_SECRET"} & set(os.environ)), "LIVE credential names present; refused")
    require(isinstance(config, dict) and set(config) == {"profile", "trader_id", "symbols"},
            "B1 profile fields refused")
    require(config["profile"] == PROFILE, "B1 requires explicit noncapital DEMO profile")
    require(isinstance(config["trader_id"], str) and
            re.fullmatch(r"CPWB1-[0-9a-f]{12}", config["trader_id"]), "task trader identity required")
    symbols = config["symbols"]
    require(isinstance(symbols, list) and 2 <= len(symbols) <= 3 and
            all(isinstance(s, str) and re.fullmatch(r"[A-Z0-9]{2,16}USDT", s) for s in symbols)
            and len(set(symbols)) == len(symbols), "two or three distinct USD-M symbols required")


def native_routes():
    require(importlib.metadata.version("nautilus-trader") == VERSION, "unverified native pin")
    from nautilus_trader.adapters.binance.common.enums import BinanceAccountType as A, BinanceEnvironment as E
    from nautilus_trader.adapters.binance.common import urls
    functions = {"rest": urls.get_http_base_url, "stream": urls.get_ws_base_url,
                 "public_stream": urls.get_ws_public_base_url, "ws_api": urls.get_ws_api_base_url}
    actual = {name: f(A.USDT_FUTURES, E.DEMO, False) for name, f in functions.items()}
    require(actual == URLS, "pinned DEMO endpoint mismatch; no override permitted")
    return actual


# Provisioned only by a separately reviewed, owner-controlled installation.
# No CLI, environment or permit field can select a trust source.
_TRUST = None


def _demo_authority():
    if _TRUST is None:
        return None
    return DemoAuthority(_TRUST)


class DemoAuthority:
    """Adapter for an independently provisioned pin, identity and nonce store.

    The owner controller supplies the immutable bindings, native transport factory
    and pre-existing store. No schema creation, enrolment or default grant here.
    """
    def __init__(self, trust):
        self.operational = getattr(trust, "operational", False)
        from pathlib import Path
        self.trust = trust
        self.binding = trust.binding
        self.public_key = trust.public_key
        self.card_sha256 = trust.card_sha256
        self.store = Path(trust.store)
        require(self.store.is_absolute() and self.store.resolve(strict=True) == self.store
                and self.store.is_file() and not self.store.is_symlink(), "untrusted nonce store")
        stat = self.store.stat()
        require((stat.st_dev, stat.st_ino) == trust.store_identity, "nonce store identity changed")

    def runtime_identity(self):
        return self.trust.runtime_identity()

    def open_read_only(self, card):
        require(card["actions"] in (["READ_FIRST"], ["READBACK"]), "observation only")
        return self.open_transport(card)

    def open_transport(self, card):
        require(self.active(card), "stale or revoked action")
        return self.trust.open_transport(card)

    def _connection(self):
        import sqlite3
        stat = self.store.stat()
        require((stat.st_dev, stat.st_ino) == self.trust.store_identity, "nonce store replaced")
        db = sqlite3.connect(self.store.as_uri() + "?mode=rw", uri=True, timeout=2, isolation_level=None)
        db.execute("PRAGMA synchronous=FULL")
        require(db.execute("PRAGMA journal_mode").fetchone()[0] in {"delete", "wal"}, "unsafe durability")
        return db

    @staticmethod
    def _context(card):
        fields = ("owner", "head", "operator", "session", "account", "secret_ref",
                  "trader_id", "instruments", "routes", "profile", "mode", "native")
        return hashlib.sha256(json.dumps({k: card[k] for k in fields}, sort_keys=True,
                                         separators=(",", ":")).encode()).hexdigest()

    def consume(self, digest, nonce, expiry, card):
        from contextlib import closing
        import time
        if self.operational:
            self.trust.burn_once()
        with closing(self._connection()) as db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time_ns() // 1_000_000_000
            context = self._context(card)
            if card["actions"] not in (["READ_FIRST"], ["READBACK"]):
                require(db.execute("""SELECT 1 FROM b1_permits WHERE digest=? AND context=?
                    AND action='READ_FIRST' AND state='OBSERVED' AND expiry>?""",
                    (card["prior_read"], context, now)).fetchone() is not None,
                    "prior verified read missing or revoked")
            changed = db.execute("""UPDATE b1_permits SET state='CONSUMED'
                WHERE nonce=? AND digest=? AND expiry=? AND expiry>? AND state='APPROVED'
                AND context=? AND action=?""",
                (nonce, digest, expiry, now, context, card["actions"][0])).rowcount
            require(changed == 1, "expired, revoked, missing or used nonce")
            db.commit()
            return True

    def active(self, card):
        if self.operational and self.trust.revoked():
            return False
        from contextlib import closing
        import time
        now = time.time_ns() // 1_000_000_000
        with closing(self._connection()) as db:
            current = db.execute("""SELECT 1 FROM b1_permits WHERE nonce=? AND digest=?
                AND state='CONSUMED' AND expiry>? AND context=?""",
                (card["nonce"], self.card_sha256, now, self._context(card))).fetchone()
            if not current:
                return False
            if card["actions"] in (["READ_FIRST"], ["READBACK"]):
                return True
            return db.execute("""SELECT 1 FROM b1_permits WHERE digest=? AND context=?
                AND state='OBSERVED' AND action='READ_FIRST' AND expiry>?""",
                (card["prior_read"], self._context(card), now)).fetchone() is not None

    def observed(self, card):
        require(self.active(card), "inactive read")
        from contextlib import closing
        import time
        require(card["actions"] in (["READ_FIRST"], ["READBACK"]), "observation only")
        with closing(self._connection()) as db:
            db.execute("BEGIN IMMEDIATE")
            count = db.execute("""UPDATE b1_permits SET state='OBSERVED' WHERE nonce=?
                AND digest=? AND state='CONSUMED' AND expiry>? AND context=?""",
                (card["nonce"], self.card_sha256, int(time.time()), self._context(card))).rowcount
            require(count == 1, "read receipt refused")
            db.commit()



def _runtime_head():
    """Check the running source tree independently of the signed card."""
    from pathlib import Path
    import subprocess
    root = Path(__file__).resolve().parents[2]
    def git(*args):
        return subprocess.check_output(["git", "--no-optional-locks", *args], cwd=root, timeout=5)
    head = git("rev-parse", "HEAD").decode().strip()
    require(not git("status", "--porcelain", "--untracked-files=all"), "unclean executable tree")
    for path in (Path(__file__).resolve(), root / "tools/nautilus_adapter/binance_testnet_runner.py"):
        require(path.read_bytes() == git("show", head + ":" + path.relative_to(root).as_posix()),
                "executable source differs from HEAD")
    return head


READ_PATHS = frozenset({
    "/fapi/v1/exchangeInfo", "/fapi/v1/time", "/fapi/v2/account", "/fapi/v3/positionRisk",
    "/fapi/v1/symbolConfig", "/fapi/v1/positionSide/dual", "/fapi/v1/openOrders",
    "/fapi/v1/openAlgoOrders", "/fapi/v1/userTrades", "/fapi/v1/allOrders",
})
LISTEN_KEY = "/fapi/v1/listenKey"


def _authorize(config, permit, authority, *, verify_only=False):
    """Validate a pinned, signed action. Only the launch path consumes it."""
    import time
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    require(type(permit) is tuple and len(permit) == 2, "signed card required")
    raw, signature = permit
    require(type(raw) is bytes and 0 < len(raw) <= 16384 and type(signature) is bytes
            and len(signature) == 64, "immutable card and detached signature required")
    digest = hashlib.sha256(raw).hexdigest()
    require(digest == authority.card_sha256, "unapproved card digest")
    try:
        Ed25519PublicKey.from_public_bytes(authority.public_key).verify(
            signature, b"CPW/B1-E/DEMO/v1\0" + raw)
    except InvalidSignature:
        raise ValueError("invalid owner signature") from None
    card = json.loads(raw.decode("utf-8"))
    require(type(card) is dict and raw == json.dumps(card, sort_keys=True, separators=(",", ":"),
            allow_nan=False).encode(), "noncanonical card")
    binding = authority.binding
    cycle = card.get("actions") == ["TWO_SYMBOL_CYCLE"]
    mutation = cycle or card.get("actions") == ["LIMIT_BUY_CANCEL"]
    readback = card.get("actions") == ["READBACK"]
    require(set(binding) == {"owner", "operator", "session", "head", "account", "secret_ref",
            "instruments", "limits", "nonce", "start", "expiry", "actions", "weights"} | ({"prior_read", "order"} if mutation or readback else set())
            and card == {**binding, "profile": PROFILE, "routes": URLS, "native": VERSION,
                         "trader_id": config["trader_id"], "mode": "ONE_WAY_NETTING"},
            "owner, execution context or action mismatch")
    require(all(type(card[k]) is str and card[k].strip() for k in ("operator", "session", "secret_ref"))
            and card["owner"] == "Karl"
            and re.fullmatch(r"[0-9a-f]{40}", card["head"])
            and re.fullmatch(r"[0-9a-f]{64}", card["account"])
            and re.fullmatch(r"[0-9a-f]{32}", card["nonce"]), "unbound identity")
    require(mutation or readback or card["actions"] == ["READ_FIRST"], "unsupported action")
    if readback:
        require(getattr(authority, "operational", False) and set(card["order"]) == {"cycle_nonce", "receipt_sha256"}
                and re.fullmatch(r"[0-9a-f]{32}", card["order"]["cycle_nonce"])
                and re.fullmatch(r"[0-9a-f]{64}", card["order"]["receipt_sha256"])
                and re.fullmatch(r"[0-9a-f]{64}", card["prior_read"]), "invalid evidence binding")
    instruments = card["instruments"]
    require(type(instruments) is dict and sorted(instruments) == sorted(s + "-PERP.BINANCE" for s in config["symbols"])
            and all(re.fullmatch(r"[0-9a-f]{64}", h) for h in instruments.values()),
            "instrument binding mismatch")
    limits = card["limits"]
    require(type(limits) is dict and set(limits) == {"wallet", "max_requests", "max_weight", "max_sockets", "max_seconds",
            "max_orders", "max_cancels", "max_notional", "max_leverage", "margin_mode"}
            and limits["margin_mode"] == "CROSSED", "invalid limit set")
    for key in ("max_requests", "max_weight", "max_sockets", "max_seconds", "max_leverage"):
        require(type(limits[key]) is int and limits[key] > 0, "invalid resource budget")
    require(all(type(limits[k]) is int for k in ("max_orders", "max_cancels"))
            and decimal(limits["wallet"]) > 0, "invalid limits")
    if cycle:
        legs = card["order"]
        require(getattr(authority, "operational", False) and type(legs) is list and len(legs) == 4
                and len(instruments) == 2 and re.fullmatch(r"[0-9a-f]{64}", card["prior_read"])
                and limits["max_orders"] == 4 and limits["max_cancels"] == 0, "cycle scope")
        ids = set()
        total = D(0)
        for i, leg in enumerate(legs):
            require(set(leg) == {"instrument_id", "request_id", "quantity", "limit_price", "fee_reserve"}
                    and leg["instrument_id"] in instruments
                    and re.fullmatch(r"[a-z0-9-]{1,24}", leg["request_id"]), "cycle leg")
            qty, price, fee = map(decimal, (leg["quantity"], leg["limit_price"], leg["fee_reserve"]))
            require(qty > 0 and price > 0 and 0 < fee < 1 and qty * price * (1 + fee)
                    < decimal(limits["wallet"]), "cycle budget")
            ids.add(leg["request_id"])
            total += qty * price
            if i % 2:
                require(leg["instrument_id"] == legs[i-1]["instrument_id"]
                        and qty == decimal(legs[i-1]["quantity"]), "unmatched reduce-only leg")
        require(len(ids) == 4 and legs[0]["instrument_id"] != legs[2]["instrument_id"]
                and total == decimal(limits["max_notional"]), "cycle aggregate")
    elif mutation:
        order = card["order"]
        require(set(order) == {"instrument_id", "request_id", "quantity", "limit_price", "fee_reserve"}
                and order["instrument_id"] in instruments
                and re.fullmatch(r"[a-z0-9-]{1,24}", order["request_id"])
                and re.fullmatch(r"[0-9a-f]{64}", card["prior_read"]), "invalid order binding")
        qty, price = decimal(order["quantity"]), decimal(order["limit_price"])
        fee = decimal(order["fee_reserve"])
        require(qty > 0 and price > 0 and 0 <= fee < 1 and limits["max_orders"] == limits["max_cancels"] == 1
                and qty * price <= decimal(limits["max_notional"])
                and qty * price * (1 + fee) < decimal(limits["wallet"]), "unsafe order caps")
    else:
        require(limits["max_orders"] == limits["max_cancels"] == 0
                and decimal(limits["max_notional"]) == 0, "read-first permits no mutations")
    now = time.time_ns() // 1_000_000_000
    require(type(card["start"]) is type(card["expiry"]) is int
            and card["start"] <= now < card["expiry"]
            and card["expiry"] - card["start"] <= limits["max_seconds"], "outside signed UTC window")
    weights = card["weights"]
    paths = READ_PATHS | {LISTEN_KEY}
    if getattr(authority, "operational", False):
        from tools.nautilus_adapter.binance_testnet_runner import EXTRA_READS
        paths |= EXTRA_READS
    require(type(weights) is dict and set(weights) == paths | ({"/fapi/v1/order"} if mutation else set())
            and all(type(v) is int and v > 0 for v in weights.values()), "unbound request weights")
    require(card["head"] == _runtime_head(), "wrong running HEAD")
    require(authority.runtime_identity() == {k: card[k] for k in
            ("operator", "session", "account", "secret_ref")}, "operator or account binding mismatch")
    native_routes()
    if verify_only:
        return card
    # The trusted service must check current revocation and atomically burn the nonce
    # in one durable operation. A failed or ambiguous consume never gets a retry.
    require(authority.consume(digest, card["nonce"], card["expiry"], card) is True,
            "revoked, expired or already consumed")
    return card


def physical_node(config, permit=None):
    """No public trust override, credential argument or raw node return."""
    validate_profile(config)
    from tools.nautilus_adapter.binance_testnet_runner import read_first
    try:
        return read_first(config, permit)
    except Exception:
        raise PermissionError("B1-E exact owner action permit refused; " + HOLD) from None


def verify_read_first(state, card):
    """Require a fresh, flat native snapshot before any further owner decision."""
    cache = state.node.kernel.cache
    require(state.synchronized and state.startup["complete_for_observation"]
            and not state.transport.uncertain_event and not state.transport.ws_interrupted
            and not state.transport.query_failed and not cache.orders() and not cache.positions()
            and not any(state.startup["counts"][k] for k in ("orders", "fills", "positions")),
            "unknown exposure or incomplete history; HOLD")
    account, = cache.accounts()
    require(state.transport.account_fingerprint == card["account"], "wrong DEMO account")
    limits = card["limits"]
    wallet = account.last_event.info
    require(decimal(wallet["total_wallet_balance"]) == decimal(limits["wallet"])
            == decimal(wallet["available_balance"]) and decimal(wallet["total_initial_margin"]) == 0
            and decimal(wallet["total_maint_margin"]) == 0, "unexpected opening balance")
    instruments = {str(i.id): hashlib.sha256(json.dumps(
        i.info, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
        for i in state.client._instrument_provider.list_all()}
    require(instruments == card["instruments"] and set(map(str, account.leverages())) == set(instruments)
            and all(0 < decimal(str(v)) <= limits["max_leverage"] for v in account.leverages().values())
            and state.transport.margin_mode == limits["margin_mode"], "instrument or margin mismatch")
    return {"decision": HOLD, "read_first": True, "new_orders": False, "resume": False}



def offline_config(config):
    """Native node configuration for the transport-injected offline harness only."""
    return _native_config(config, "B1-OFFLINE-NOT-A-CREDENTIAL", "B1-OFFLINE-NOT-A-CREDENTIAL")


def _native_config(config, api_key, api_secret):
    validate_profile(config)
    native_routes()
    from nautilus_trader.adapters.binance.common.enums import BinanceAccountType as A, BinanceEnvironment as E
    from nautilus_trader.adapters.binance.config import (
        BinanceDataClientConfig, BinanceExecClientConfig, BinanceInstrumentProviderConfig,
    )
    from nautilus_trader.common import Environment
    from nautilus_trader.config import LiveExecEngineConfig, LoggingConfig, TradingNodeConfig
    from nautilus_trader.model.identifiers import InstrumentId

    provider = BinanceInstrumentProviderConfig(load_ids=frozenset(
        InstrumentId.from_str(s + "-PERP.BINANCE") for s in config["symbols"]))
    common = dict(account_type=A.USDT_FUTURES, environment=E.DEMO, us=False,
                  api_key=api_key, api_secret=api_secret,
                  instrument_provider=provider)
    return TradingNodeConfig(environment=Environment.SANDBOX, trader_id=config["trader_id"],
        logging=LoggingConfig(log_level="ERROR"),
        exec_engine=LiveExecEngineConfig(reconciliation=True, filter_position_reports=False,
            filter_unclaimed_external_orders=False, generate_missing_orders=False,
            allow_overfills=False, inflight_check_interval_ms=0),
        data_clients={"BINANCE": BinanceDataClientConfig(**common, update_instruments_interval_mins=None)},
        exec_clients={"BINANCE": BinanceExecClientConfig(**common, use_reduce_only=True,
            use_trade_lite=False, use_position_ids=False, futures_leverages=None, futures_margin_types=None)},
        timeout_connection=3, timeout_reconciliation=2, timeout_portfolio=2,
        timeout_disconnection=2, timeout_post_stop=0)


def decimal(value):
    require(type(value) in (str, D), "exact Decimal/string required")
    try:
        number = D(value)
    except InvalidOperation:
        raise ValueError("invalid decimal amount") from None
    require(number.is_finite(), "nonfinite amount")
    return number


def plan_order(instrument, quote, current, target, *, now_ns, free_balance, exposures,
               order_cap, gross_cap, net_cap, fee_reserve, reference=None, max_age_ns=5_000_000_000):
    """Pure basket admission, not an OMS; settled native exposure is required."""
    current, target = decimal(current), decimal(target)
    values = [decimal(v) for v in (free_balance, order_cap, gross_cap, net_cap, fee_reserve)]
    free, cap, gross, net, fee = values
    require(min(free, cap, gross, net) > 0 and fee >= 0, "invalid risk caps")
    require(instrument.id == quote.instrument_id and not instrument.is_inverse
            and instrument.quote_currency.code == instrument.settlement_currency.code == "USDT",
            "wrong USD-M instrument")
    require(0 < quote.ts_event <= quote.ts_init <= now_ns and now_ns - quote.ts_event <= max_age_ns,
            "stale quote; HOLD")
    bid, ask = quote.bid_price.as_decimal(), quote.ask_price.as_decimal()
    step, tick = instrument.size_increment.as_decimal(), instrument.price_increment.as_decimal()
    require(0 < bid <= ask and bid % tick == ask % tick == 0, "invalid price filter")
    require(current * target >= 0, "cross-zero requires separately settled flat cycle")
    delta = target - current
    require(delta != 0, "no order needed")
    qty = abs(delta)
    require(qty % step == 0 and instrument.min_quantity.as_decimal() <= qty <=
            instrument.max_quantity.as_decimal(), "quantity filter")
    filters = {f["filterType"]: f for f in instrument.info["filters"]}
    require(instrument.info["status"] == "TRADING" and instrument.info["contractType"] == "PERPETUAL"
            and instrument.info["quoteAsset"] == instrument.info["marginAsset"] == "USDT",
            "ineligible USD-M instrument")
    price_filter = filters["PRICE_FILTER"]
    require(decimal(price_filter["minPrice"]) <= bid <= ask <= decimal(price_filter["maxPrice"]),
            "venue price bounds")
    market = filters["MARKET_LOT_SIZE"]
    mstep = decimal(market["stepSize"])
    require((mstep == 0 or qty % mstep == 0) and decimal(market["minQty"]) <= qty <=
            decimal(market["maxQty"]), "market quantity filter")
    if "PERCENT_PRICE" in filters:
        require(reference is not None and 0 < reference[1] <= now_ns and
                now_ns - reference[1] <= max_age_ns, "venue percent-price reference unavailable; HOLD")
        ref = decimal(reference[0])
        bands = filters["PERCENT_PRICE"]
        require(ref > 0 and bid >= ref * decimal(bands["multiplierDown"]) and
                ask <= ref * decimal(bands["multiplierUp"]), "venue percent-price band")
    require("PERCENT_PRICE_BY_SIDE" not in filters, "unsupported side-specific price bands; HOLD")
    require(qty * bid >= instrument.min_notional.as_decimal(), "minimum notional")
    require(qty <= (quote.ask_size if delta > 0 else quote.bid_size).as_decimal(), "insufficient depth")
    notional = qty * ask
    require(notional <= cap, "order cap")
    require(str(instrument.id) in exposures, "missing settled symbol exposure")
    projected = {k: decimal(v) for k, v in exposures.items()}
    require(projected[str(instrument.id)] == current * ask, "settled exposure mismatch")
    projected[str(instrument.id)] = target * ask
    require(sum(abs(v) for v in projected.values()) <= gross, "gross cap")
    require(abs(sum(projected.values())) <= net, "net cap")
    require(max(D(0), abs(target) - abs(current)) * ask + notional * fee < free,
            "free balance with explicit fee reserve")
    return {"side": "BUY" if delta > 0 else "SELL", "quantity": qty,
            "reduce_only": abs(target) < abs(current), "notional": notional}


def prepare_offline_order(state, intent, quotes, *, now_ns, limits, reference=None, limit_price=None):
    """Bounded intent to native order. The caller must enforce the transport gate.

    Native cache supplies idempotency and settled account/position truth. There is
    no second durable request ledger and no retry of a partially completed target.
    """
    from nautilus_trader.model.identifiers import ClientOrderId
    from nautilus_trader.model.enums import OrderSide
    from nautilus_trader.model.currencies import USDT

    require(set(intent) == {"request_id", "instrument_id", "target_qty"}, "intent fields refused")
    require(isinstance(intent["request_id"], str) and re.fullmatch(r"[a-z0-9-]{1,24}", intent["request_id"]),
            "invalid task request identity")
    digest = hashlib.sha256(json.dumps(intent, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    cache = state.node.kernel.cache
    identity = ClientOrderId("B1-" + intent["request_id"])
    previous = cache.order(identity)
    if previous is not None:
        require(previous.tags == ["B1-CONTENT-" + digest], "duplicate request content mismatch; HOLD")
        return None
    require(state.client._is_dual_side_position is False, "one-way mode not verified")
    require(not cache.orders_open() and not cache.orders_inflight(), "unsettled/external order; HOLD")
    instruments = {str(i.id): i for i in state.client._instrument_provider.list_all()}
    require(intent["instrument_id"] in instruments, "instrument not configured")
    instrument = instruments[intent["instrument_id"]]
    positions = cache.positions_open()
    require(all(str(p.instrument_id) in instruments and p.strategy_id == state.strategy.id for p in positions),
            "unknown/external position; HOLD")
    require(set(quotes) == set(instruments), "complete cross-symbol valuation required; HOLD")
    quantities = {}
    for position in positions:
        key = str(position.instrument_id)
        require(key not in quantities, "native netting discrepancy; HOLD")
        quantities[key] = position.signed_decimal_qty()
    exposures = {}
    for key, tick in quotes.items():
        require(str(tick.instrument_id) == key and 0 < tick.ts_event <= tick.ts_init <= now_ns
                and now_ns - tick.ts_event <= 5_000_000_000
                and 0 < tick.bid_price.as_decimal() <= tick.ask_price.as_decimal(),
                "stale or mismatched portfolio quote; HOLD")
        exposures[key] = quantities.get(key, D(0)) * tick.ask_price.as_decimal()
    current = quantities.get(intent["instrument_id"], D(0))
    accounts = cache.accounts()
    require(len(accounts) == 1, "native account missing or ambiguous")
    event = accounts[0].last_event
    require(0 < event.ts_event <= now_ns and now_ns - event.ts_event <= 5_000_000_000,
            "native account snapshot stale")
    # Native WS balance parser has no trustworthy free-margin derivation. Require REST info.
    require("available_balance" in event.info, "available margin missing; HOLD")
    free = min(accounts[0].balance_free(USDT).as_decimal(), decimal(event.info["available_balance"]))
    plan = plan_order(instrument, quotes[intent["instrument_id"]], current, intent["target_qty"], now_ns=now_ns,
        free_balance=free, exposures=exposures,
        reference=reference, **limits)
    if limit_price is not None:
        price = decimal(limit_price)
        reducing = plan["reduce_only"]
        tick = quotes[intent["instrument_id"]]
        require((not reducing and current == 0 and plan["side"] == "BUY" and tick.ask_price.as_decimal() == price)
                or (reducing and current > 0 and plan["side"] == "SELL" and decimal(intent["target_qty"]) == 0
                    and tick.bid_price.as_decimal() == price), "signed limit and current quote must match")
        return state.strategy.order_factory.limit(instrument.id, OrderSide.SELL if reducing else OrderSide.BUY,
            instrument.make_qty(plan["quantity"]), instrument.make_price(price), reduce_only=reducing,
            client_order_id=identity, tags=["B1-CONTENT-" + digest])
    return state.strategy.order_factory.market(instrument.id,
        OrderSide.BUY if plan["side"] == "BUY" else OrderSide.SELL,
        instrument.make_qty(plan["quantity"]), reduce_only=plan["reduce_only"],
        client_order_id=identity, tags=["B1-CONTENT-" + digest])


def reconciliation_hold(*, complete=False, one_way=False, fresh=False, known_history=False):
    """Even a successful read-only reconciliation cannot authorize restart/resume."""
    return {"decision": HOLD, "resume": False, "new_orders": False,
            "snapshot_observable": all((complete, one_way, fresh, known_history))}


def checked_mass(mass, queries):
    """Collapse only proven duplicate reads, retaining the original native mass intact."""
    if mass is None:
        return None
    raw = mass.to_dict()
    reads = [q for q in queries if q["route"] == "userTrades"]
    by_symbol = {}
    for query in reads:
        by_symbol.setdefault(query["symbol"], []).append(query)
    if not reads or any(len(pair) != 2 or pair[0] != pair[1] or "response_sha256" not in pair[0]
                        for pair in by_symbol.values()):
        return mass
    unique = {}
    counts = {}
    for venue_id, reports in raw["fill_reports"].items():
        for report in reports:
            symbol = report["instrument_id"].removesuffix("-PERP.BINANCE")
            key = (symbol, venue_id, report["trade_id"])
            unique.setdefault(key, []).append(report)
    for key, pair in unique.items():
        if len(pair) != 2 or key[0] not in by_symbol:
            return mass
        if any({k: v for k, v in row.items() if k not in {"report_id", "ts_init"}} !=
               {k: v for k, v in pair[0].items() if k not in {"report_id", "ts_init"}} for row in pair[1:]):
            return mass
        counts[key[0]] = counts.get(key[0], 0) + 1
    if not unique or any(counts.get(s, 0) != pair[0]["rows"] for s, pair in by_symbol.items()):
        return mass
    raw["fill_reports"] = {}
    for (_, venue_id, _), pair in unique.items():
        raw["fill_reports"].setdefault(venue_id, []).append(pair[0])
    return type(mass).from_dict(raw)


def inspect_native_snapshot(state, mass, *, now_ns):
    """Compare native venue reports with native cache without granting order authority."""
    cache = state.node.kernel.cache
    reasons = []
    if mass is None or state.transport.query_failed:
        reasons.append("MISSING_OR_FAILED_NATIVE_REPORT")
    if state.client._is_dual_side_position is not False:
        reasons.append("ONE_WAY_UNVERIFIED")
    if state.transport.uncertain_event:
        reasons.append("AMBIGUOUS_EVENT_HISTORY")
    ids = {i.id for i in state.client._instrument_provider.list_all()}
    accounts = cache.accounts()
    if len(accounts) != 1:
        reasons.append("ACCOUNT_MISSING_OR_AMBIGUOUS")
    else:
        event = accounts[0].last_event
        if not (0 < event.ts_event <= now_ns and now_ns - event.ts_event <= 5_000_000_000):
            reasons.append("STALE_ACCOUNT")
        info = event.info
        required = {"available_balance", "total_wallet_balance", "total_initial_margin", "total_maint_margin"}
        if not required <= set(info):
            reasons.append("MARGIN_SOURCE_UNAVAILABLE")
        else:
            values = {key: decimal(info[key]) for key in required}
            if min(values.values()) < 0 or values["available_balance"] > values["total_wallet_balance"]:
                reasons.append("ACCOUNT_MARGIN_CONTRADICTION")
    orders, fills, positions = [], [], []
    if mass is not None:
        if len(accounts) == 1 and mass.account_id != accounts[0].id:
            reasons.append("ACCOUNT_ID_MISMATCH")
        if not (0 < mass.ts_init <= now_ns and now_ns - mass.ts_init <= 5_000_000_000):
            reasons.append("STALE_MASS_STATUS")
        orders = list(mass.order_reports.values())
        fills = [row for rows in mass.fill_reports.values() for row in rows]
        positions = [row for rows in mass.position_reports.values() for row in rows]
        reported_ids = set()
        for row in orders:
            if row.instrument_id not in ids:
                reasons.append("UNKNOWN_ORDER_INSTRUMENT")
            order = cache.order(row.client_order_id) if row.client_order_id is not None else None
            if order is None or order.strategy_id != state.strategy.id:
                reasons.append("EXTERNAL_OR_UNKNOWN_ORDER")
            elif (row.venue_order_id != order.venue_order_id or row.order_status != order.status
                  or row.instrument_id != order.instrument_id or row.order_side != order.side
                  or row.quantity != order.quantity or row.account_id != order.account_id
                  or row.filled_qty != order.filled_qty):
                reasons.append("ORDER_REPORT_MISMATCH")
            reported_ids.add(row.client_order_id)
        if any(o.client_order_id not in reported_ids for o in cache.orders_open() + cache.orders_inflight()):
            reasons.append("PENDING_ORDER_REPORT_MISSING")
        if any(o.client_order_id not in reported_ids for o in cache.orders() if o.trade_ids):
            reasons.append("FILLED_ORDER_REPORT_MISSING")
        venue_trades = {(row.venue_order_id, row.trade_id) for row in fills}
        native_fills = [e for o in cache.orders() for e in o.events if type(e).__name__ == "OrderFilled"]
        if len(venue_trades) != len(fills) or len({(r.instrument_id, r.trade_id) for r in fills}) != len(fills):
            reasons.append("DUPLICATE_VENUE_TRADE_ID")
        if venue_trades != {(e.venue_order_id, e.trade_id) for e in native_fills}:
            reasons.append("FILL_LINEAGE_MISMATCH")
        for row in fills:
            match = next((e for e in native_fills if e.trade_id == row.trade_id
                          and e.venue_order_id == row.venue_order_id), None)
            if match is not None and (match.last_qty != row.last_qty or match.last_px != row.last_px
                                      or match.instrument_id != row.instrument_id or match.account_id != row.account_id
                                      or match.order_side != row.order_side or match.liquidity_side != row.liquidity_side
                                      or match.commission != row.commission):
                reasons.append("FILL_ECONOMICS_MISMATCH")
        venue_positions = {row.instrument_id: row for row in positions}
        native_positions = {p.instrument_id: p for p in cache.positions_open()}
        if len(positions) != len(venue_positions) or len(cache.positions_open()) != len(native_positions):
            reasons.append("DUPLICATE_POSITION")
        if set(venue_positions) != set(native_positions):
            reasons.append("POSITION_SET_MISMATCH")
        for identifier, row in venue_positions.items():
            native = native_positions.get(identifier)
            if row.account_id != mass.account_id or identifier not in ids or (native is not None and (
                    row.quantity != native.quantity or row.position_side.name != native.side.name)):
                reasons.append("POSITION_REPORT_MISMATCH")
    if reasons:
        state.transport.uncertain_event = True
    classification = "DEMO_OBSERVATION" if getattr(state.transport, "operational", False) else "TEST_ONLY_DEMO_TRANSPORT_INJECTED"
    return {"classification": classification, "decision": HOLD,
            "complete_for_observation": not reasons, "reasons": sorted(set(reasons)),
            "configured_instruments": sorted(str(i) for i in ids),
            "counts": {"accounts": len(accounts), "orders": len(orders), "fills": len(fills),
                       "positions": len(positions)}, "resume": False, "new_orders": False}


def position_observations(state, rows):
    """Read typed native REST position risk fields against the native cache."""
    positions = {str(p.instrument_id): p for p in state.node.kernel.cache.positions_open()}
    result = {}
    for row in rows:
        identifier = row.symbol + "-PERP.BINANCE"
        position = positions.get(identifier)
        mark = decimal(row.markPrice)
        quantity = decimal(row.positionAmt)
        if (identifier in result or position is None or quantity != position.signed_decimal_qty()
                or mark <= 0 or row.positionSide.name != "BOTH"):
            state.transport.uncertain_event = True
            raise ValueError("ambiguous native position risk; HOLD")
        result[identifier] = {"source": "TEST_ONLY_DEMO_TRANSPORT_INJECTED",
            "quantity": str(quantity), "mark": str(mark), "unrealized_pnl": row.unRealizedProfit,
            "margin_type": row.marginType, "leverage": str(row.leverage), "update_ms": row.updateTime,
            "notional_usdt": str(quantity * mark), "notional_source": "NATIVE_DERIVED"}
    if set(result) != set(positions):
        state.transport.uncertain_event = True
        raise ValueError("missing native position risk; HOLD")
    return result


def observations(node):
    """Read native state; never recompute an authoritative PnL or cash ledger."""
    cache = node.kernel.cache
    orders = sorted(cache.orders(), key=lambda o: str(o.client_order_id))
    def account_summary(account):
        event = account.last_event
        raw = type(event).to_dict(event)
        return {"source": "TESTNET_SIMULATED", "ts_event": event.ts_event,
                "balances": raw["balances"], "margins": raw["margins"],
                "leverages": {str(key): str(value) for key, value in account.leverages().items()},
                "wallet": {key: event.info[key] for key in (
                    "total_wallet_balance", "total_margin_balance", "total_initial_margin",
                    "total_maint_margin", "total_unrealized_profit", "available_balance",
                ) if key in event.info}}

    return {"environment": "DEMO", "classification": "TEST_ONLY_DEMO_TRANSPORT_INJECTED",
        "decision": HOLD, "native_version": VERSION,
        "orders": [type(o).to_dict(o) for o in orders],
        "positions": [type(p).to_dict(p) for p in cache.positions()],
        "accounts": [account_summary(a) for a in cache.accounts()],
        "sources": {"orders": "NATIVE_DERIVED", "positions": "NATIVE_DERIVED",
                    "order_events": "NATIVE_DERIVED", "commission_input": "TESTNET_SIMULATED"},
        "order_events": [type(e).to_dict(e) for o in orders for e in o.events],
        "funding_cash": {"source": "UNAVAILABLE", "value": None},
        "mark_index": {"source": "NOT_OBSERVED", "value": None},
        "cash_conservation": "NOT_PROVEN",
        "unrealized_pnl": {"source": "UNAVAILABLE", "value": None},
        "realized_pnl": [{"instrument_id": str(p.instrument_id), "source": "NATIVE_DERIVED",
                          "value": str(p.realized_pnl)} for p in cache.positions()],
        "economic_qualification": False}
