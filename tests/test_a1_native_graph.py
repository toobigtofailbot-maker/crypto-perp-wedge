"""Opt-in pinned native graph, SYNTHETIC model responses. Never authentic debate evidence."""
import json
import os
import subprocess
import sys
from pathlib import Path

if __name__ != "__main__":
    import pytest


def test_pinned_native_graph_with_labeled_fixture_model(tmp_path):
    worker, source = os.environ.get("A1_NATIVE_PYTHON"), os.environ.get("A1_UPSTREAM_SOURCE")
    if not worker or not source:
        pytest.skip("A1 isolated pinned worker/source required")
    from test_a1_shadow import snapshot
    (tmp_path / "snapshot.json").write_text(json.dumps(snapshot()))
    result = subprocess.run([worker, str(Path(__file__).resolve()), source, str(tmp_path / "native"), str(tmp_path / "snapshot.json")],
                            capture_output=True, text=True, timeout=180, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    receipt = json.loads((tmp_path / "native-receipt.json").read_text())
    assert receipt["origin"] == "LABELED_SYNTHETIC_NATIVE_GRAPH"
    assert receipt["model_calls"] >= 8
    assert {"Market Analyst", "Bull Researcher", "Bear Researcher", "Research Manager", "Portfolio Manager"} <= set(receipt["nodes"])
    assert receipt["tool_calls"]


def fixture_main():
    source, output, snapshot_file = sys.argv[1:]
    repo = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(repo), str(repo / "tests"), source]
    import socket
    from unittest.mock import patch

    import tradingagents.graph.trading_graph as upstream
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage, ToolMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    from tools.hermes.a1_shadow.run import Budget, callback_for
    from tools.hermes.a1_shadow.upstream import native_graph

    class FixtureModel(BaseChatModel):
        @property
        def _llm_type(self): return "A1_LABELED_FIXTURE"
        def bind_tools(self, *args, **kwargs): return self
        def with_structured_output(self, *args, **kwargs): raise NotImplementedError("fixture free-text path")
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            market = any("get_verified_market_snapshot" in str(m.content) for m in messages)
            if market and not any(isinstance(m, ToolMessage) for m in messages):
                message = AIMessage(content="", tool_calls=[
                    {"id": "fixture-data", "name": "get_stock_data", "args": {"start_date": "2026-11-15", "end_date": "2026-11-16"}},
                    {"id": "fixture-verified", "name": "get_verified_market_snapshot", "args": {"curr_date": "2026-11-16"}}])
            else:
                message = AIMessage(content="LABELED SYNTHETIC MODEL RESPONSE. Evidence thin; source-only HOLD. **Rating**: Hold\n**Recommendation**: Hold\nFINAL TRANSACTION PROPOSAL: **HOLD**")
            return ChatResult(generations=[ChatGeneration(message=message)])

    class Client:
        def get_llm(self): return FixtureModel(callbacks=[callback])

    budget = Budget({"max_calls": 80, "max_tokens": 20000000, "max_usd": 100,
                     "input_usd_per_million": .4, "output_usd_per_million": 1.6})
    traces = []
    callback = callback_for(budget, traces)
    # An unexpected vendor, identity or settlement network call fails this test physically.
    with patch.object(upstream, "create_tier_client", lambda *_a, **_k: Client()), \
         patch.object(socket.socket, "connect", side_effect=AssertionError("NETWORK_FORBIDDEN")):
        state, rating, calls, _config = native_graph(json.loads(Path(snapshot_file).read_text()), source, output, "FIXTURE", callback)
    receipt = {"origin": "LABELED_SYNTHETIC_NATIVE_GRAPH", "model_calls": budget.calls,
               "nodes": sorted({t["node"] for t in traces if t["event"] == "node"}),
               "tool_calls": calls, "rating_advice_only": rating, "network": "DENIED",
               "not_authority": True, "state": json.loads(json.dumps(state, default=str)), "traces": traces}
    Path(output + "-receipt.json").write_text(json.dumps(receipt, default=str), encoding="utf-8")


if __name__ == "__main__":
    fixture_main()
