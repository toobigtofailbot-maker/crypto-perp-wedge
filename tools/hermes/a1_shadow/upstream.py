"""Pinned native TradingAgents entry; only frozen data/identity edges are adapted."""
from __future__ import annotations

import csv
import io
import subprocess
from contextlib import ExitStack
from datetime import UTC
from pathlib import Path
from unittest.mock import patch

from .contracts import UPSTREAM_SHA, require, safe_text, verify_snapshot


class FrozenTools:
    def __init__(self, snapshot):
        self.snapshot = verify_snapshot(snapshot)
        self.calls = []

    def check(self, symbol, date):
        require(symbol == self.snapshot["symbol"], "WRONG_SYMBOL_TOOL")
        require(date <= self.snapshot["as_of"][:10], "CROSS_TIME_TOOL")

    def route(self, method, *args, **kwargs):
        require(not kwargs, "TOOL_ARGUMENTS")
        self.calls.append({"method": method, "arguments": list(args)})
        if method == "get_stock_data":
            symbol, start, end = args
            self.check(symbol, end)
            require(start <= end, "TOOL_DATE_ORDER")
            out = io.StringIO()
            writer = csv.writer(out)
            writer.writerow(["Date", "Open", "High", "Low", "Close", "Volume"])
            from datetime import datetime
            for bar in self.snapshot["bars"]:
                date = datetime.fromtimestamp(bar[0] / 1000, UTC).isoformat()
                if start <= date[:10] <= end:
                    writer.writerow([date, *bar[2:]])
            return out.getvalue()
        if method == "get_indicators":
            self.check(args[0], args[2])
            return "UNKNOWN: requested indicator not independently computed; use frozen OHLCV."
        return "UNAVAILABLE: no admitted causal USD-M source for this function; no vendor fallback."

    def verified(self, symbol, curr_date, look_back_days=30):
        self.check(symbol, curr_date)
        # Full snapshot carries exact cutoff, funding and explicit unknowns; no Yahoo lookup.
        import json
        return json.dumps(self.snapshot, sort_keys=True)


def verify_pin(source):
    source = Path(source)
    head = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    require(head == UPSTREAM_SHA, "UPSTREAM_PIN")
    require(not subprocess.check_output(["git", "-C", str(source), "status", "--porcelain", "--untracked-files=no"], text=True).strip(), "UPSTREAM_MODIFIED")
    import tradingagents.graph.trading_graph as module
    require(Path(module.__file__).resolve().is_relative_to(source.resolve()), "UPSTREAM_IMPORT_IDENTITY")
    return module


def native_graph(snapshot, source, output, model, callback, *, reasoning=None):
    module = verify_pin(source)
    from tradingagents.agents import tools
    from tradingagents.default_config import build_default_config
    frozen = FrozenTools(snapshot)
    out = Path(output)
    out.mkdir(exist_ok=False)
    cfg = build_default_config()
    cfg.update(llm_provider="chatgpt", quick_think_provider="chatgpt", deep_think_provider="chatgpt",
               quick_think_llm=model, deep_think_llm=model, backend_url=None,
               quick_think_backend_url=None, deep_think_backend_url=None,
               max_debate_rounds=1, max_risk_discuss_rounds=1, max_tool_rounds=2,
               max_recur_limit=60, max_tokens=None, llm_max_retries=0, openai_reasoning_effort=reasoning,
               checkpoint_enabled=True, results_dir=str(out / "results"),
               data_cache_dir=str(out / "cache"), memory_log_path=str(out / "memory.md"))
    # A new per-as-of memory log has no unsettled future decisions or cross-time lessons.
    with ExitStack() as stack:
        stack.enter_context(patch.object(tools, "route_to_vendor", frozen.route))
        stack.enter_context(patch.object(tools, "build_verified_market_snapshot", frozen.verified))
        stack.enter_context(patch.object(module, "resolve_instrument_identity", lambda ticker: {
            "company_name": snapshot["symbol"] + " Binance USD-M perpetual; not equity or spot",
            "exchange": "BINANCE_USDM", "quote_type": "PERPETUAL"}))
        graph = module.TradingAgentsGraph(selected_analysts=("market",), config=cfg, callbacks=[callback])
        state, rating = graph.propagate(snapshot["symbol"], snapshot["as_of"][:10], asset_type="crypto")
    # No native graph/node/agent implementation is replaced or subclassed.
    safe_text(str(state))
    require(state.get("market_report") and state.get("investment_debate_state")
            and state.get("risk_debate_state") and state.get("final_trade_decision"), "NATIVE_STATE_INCOMPLETE")
    return state, rating, frozen.calls, cfg
