"""Offline A1 graph bridge. Only the model transport and frozen data are fixtures."""
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from tools.research_advisory.edgepath_quantitative_worker import tree

from tools.data_ingestion.edgepath_observation_contract import read_plain, safe_path
from tools.hermes.a1_shadow import snapshots
from tools.hermes.a1_shadow.contracts import (
    HERMES_SHA, ROLES, UPSTREAM_SHA, digest, encoded, require, stamp, verify_snapshot, write_json,
)
from tools.hermes.a1_shadow.run import Budget, callback_for, seal_packet
from tools.research_advisory import a1_batch_review as a1

IMAGE = "sha256:40a8d5124e80af909f3586cf69703f637142390749f7ac9548ba68d47cd97541"
FIXTURE = "LABELED_SYNTHETIC"
NODES = {"Market Analyst", "Bull Researcher", "Bear Researcher", "Research Manager", "Portfolio Manager",
         "Trader", "Aggressive Analyst", "Neutral Analyst", "Conservative Analyst"}
PINS = {
    "worker": "1c00877fd411af4ea1d3a54a5d007aa614c0bbf93891980e7392c3693c13cc52",
    "inspect": "627b46a906b2d0b10bd2585b3346d9468a08781706debf1ea4b95cd34fe96e7f",
    "source": "8e148073ae1822566df6d819b7bb34ba848cefae6e2f57347a2f7cf0a09861a9",
    "python": "5f7b89a612c9b8af1d6456cdfcd1dbe5ca630849e79aebced9bee9a6694952ec",
}
PROFILE_HASHES = {
    "director": "4fc5eb6a3c52677f0b6f82b84712fc829047cf9f35c9928c5d31f2b9cd9a0136",
    "research-critic": "7d1f06fa7048353ad2b0185e8e0aa8b1fef94f95332453e2549b69fd9f42fa05",
    "research-scout": "f74dcb8c6d87c82212252e990337e0bf9882c30ccbadf799c3fc703ffacfd58a",
}


def pinned_child(seat, name):
    """Use the running fixture interpreter and approved external trees only."""
    require(seat == Path(sys.prefix).parent and name in ("worker", "inspect"), "LOCAL_SEAT")
    exe = safe_path(sys._base_executable)
    require(hashlib.sha256(read_plain(exe, 512_000)).hexdigest() == PINS["python"], "INTERPRETER_PIN")
    site = safe_path(seat / name / "Lib/site-packages")
    require(a1.lookup(site) is not None, "SITE_MISSING")
    folders = {name: site}
    if name == "worker":
        source = safe_path(seat / "TradingAgents")
        require(a1.lookup(source) is not None, "GRAPH_SOURCE")
        status = subprocess.check_output(["git", "-C", str(source), "status", "--porcelain",
                                          "--untracked-files=all", "--ignored"], timeout=20)
        require(not status, "SOURCE_INVENTORY")
        folders["source"] = source / "tradingagents"
    fingerprints = {}
    for key, folder in folders.items():
        require(not folder.lstat().st_file_attributes & 0x400, "LINKED_RUNTIME")
        # Ignore unused bytecode and force imports to an absent cache prefix.
        files = {k:v for k,v in tree(folder).items() if "__pycache__/" not in k}
        fingerprints[key] = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
    require(all(PINS[k] == v for k,v in fingerprints.items()), "DISTRIBUTION_PIN")
    cache = seat / "unused-bytecode"
    require(not os.path.lexists(cache), "CACHE_PRESENT")
    return [str(exe), "-I", "-S", "-B", "-X", f"pycache_prefix={cache}"], site


def profile_identity(seat):
    require(seat == Path(sys.prefix).parent, "LOCAL_SEAT")
    proof = a1.read_json(safe_path(seat / "profile-proof/profiles.native.json"))
    require(proof["image_id"] == IMAGE and proof["hermes_sha"] == HERMES_SHA and
            proof["network"] == "none" and proof["model_calls"] == 0 and not proof["credential_files"]
            and proof["profile_soul_hashes_before"] == proof["profile_soul_hashes_after"]
            and {r["role"] for r in proof["native_creation"] if r["exit_code"] == 0} == set(ROLES),
            "PROFILE_PROOF")
    identities = {}
    for role in ROLES:
        rel = Path("profiles") / role
        folder = seat / "hermes" / rel
        soul = read_plain(safe_path(folder / "SOUL.md"), 4096)
        config = read_plain(safe_path(folder / "config.yaml"), 4096)
        require(hashlib.sha256(soul).hexdigest() == PROFILE_HASHES[role] ==
                proof["profile_soul_hashes_after"][str(rel / "SOUL.md")]
                and hashlib.sha256(config).hexdigest() ==
                "43b1f3b2755bf69539a0134c610a924da80ea82df3c4aa3947ca103c6d39be67", "PROFILE_CHANGED")
        identities[role] = digest([IMAGE, role, soul.decode(), config.decode()])
    return identities


def graph_child(source, snapshot_path, target):
    """Run the original graph. The only model client is a bounded, labeled fixture."""
    import socket
    def deny(*args, **kwargs):
        raise PermissionError("OFFLINE_ONLY")
    socket.socket.connect = socket.socket.connect_ex = socket.getaddrinfo = deny
    from unittest.mock import patch

    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage, ToolMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from tools.hermes.a1_shadow.upstream import native_graph, verify_pin

    snapshot = verify_snapshot(a1.read_json(snapshot_path))
    require(snapshot["synthetic"] is True, "FIXTURE_REQUIRED")
    module = verify_pin(source)
    budget = Budget(max_calls=16)
    traces = []
    callback = callback_for(budget, traces)
    day = snapshot["as_of"][:10]

    class FixtureModel(BaseChatModel):
        @property
        def _llm_type(self):
            return "U04_LABELED_FIXTURE"

        def bind_tools(self, *args, **kwargs):
            return self

        def with_structured_output(self, *args, **kwargs):
            raise NotImplementedError("fixture text only")

        def _generate(self, messages, **kwargs):
            budget.reserve()
            market = any("get_verified_market_snapshot" in str(m.content) for m in messages)
            if market and not any(isinstance(m, ToolMessage) for m in messages):
                message = AIMessage(content="", tool_calls=[
                    {"id": "fixture-data", "name": "get_stock_data", "args": {"start_date": day, "end_date": day}},
                    {"id": "fixture-verified", "name": "get_verified_market_snapshot", "args": {"curr_date": day}}])
            else:
                message = AIMessage(content="LABELED SYNTHETIC. Thin evidence. **Rating**: Hold\n"
                                    "**Recommendation**: Hold\nFINAL TRANSACTION PROPOSAL: **HOLD**")
            return ChatResult(generations=[ChatGeneration(message=message)])

    class Client:
        def get_llm(self):
            return FixtureModel(callbacks=[callback])

    with patch.object(module, "create_tier_client", lambda *args, **kwargs: Client()):
        state, rating, calls, _ = native_graph(snapshot, source, target.parent / "native", "FIXTURE", callback)
    nodes = sorted({row["node"] for row in traces if row["event"] == "node"})
    require(NODES <= set(nodes) and rating == "Hold" and calls and budget.calls == len(budget.usage),
            "GRAPH_INCOMPLETE")
    result = dict(origin=FIXTURE, source=UPSTREAM_SHA, snapshot=digest(snapshot), nodes=nodes,
                  rating=rating, calls=calls, model_calls=budget.calls, tokens=None, traces=traces,
                  state=json.loads(json.dumps(state, default=str)), not_authority=True)
    require(len(encoded(result)) <= 512_000, "GRAPH_OUTPUT")
    write_json(target, result)


def graph(seat, snapshot, output):
    source = safe_path(seat / "TradingAgents")
    command, site = pinned_child(seat, "worker")
    home = output.parent
    env = {key: os.environ[key] for key in ("SystemRoot", "PATH", "WINDIR", "ComSpec") if key in os.environ}
    env.update(USERPROFILE=str(home), HOME=str(home), APPDATA=str(home), LOCALAPPDATA=str(home),
               TEMP=str(home), TMP=str(home), LANGSMITH_TRACING="false", LANGCHAIN_TRACING_V2="false")
    repo = Path(__file__).resolve().parents[3]
    entry = ("import sys;sys.path[:0]=sys.argv[1:4];"
             "from tools.hermes.a1_shadow.edgepath_lab_graph import graph_child;"
             "from pathlib import Path;graph_child(*map(Path,sys.argv[3:]))")
    result = subprocess.run([*command, "-c", entry, str(repo), str(site), str(source), str(snapshot), str(output)],
                            cwd=home, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90)
    require(result.returncode == 0, "GRAPH_FAILED")
    return a1.read_json(output)


def packet(snapshot, proof, profiles_by_role, repo_sha, latency):
    require(proof["origin"] == FIXTURE and proof["source"] == UPSTREAM_SHA
            and proof["snapshot"] == digest(snapshot) and proof["not_authority"] is True
            and proof["rating"] == "Hold" and NODES <= set(proof["nodes"])
            and 8 <= proof["model_calls"] <= 16 and proof["calls"] and proof["tokens"] is None,
            "GRAPH_PROVENANCE")
    state = proof["state"]
    require(all(row["event"] in ("node", "model_start", "model_end") for row in proof["traces"]),
            "GRAPH_EVENTS")
    require(state["final_rating"] == "Hold" and state["company_of_interest"] == snapshot["symbol"]
            and state["trade_date"] == snapshot["as_of"][:10] and state["asset_type"] == "crypto"
            and all(state["investment_debate_state"][f"{role}_history"] for role in ("bull", "bear"))
            and all(state["risk_debate_state"][f"{role}_history"] for role in ("aggressive", "neutral", "conservative"))
            and sum(t["event"] == "model_start" for t in proof["traces"]) == proof["model_calls"]
            and sum(t["event"] == "model_end" for t in proof["traces"]) == proof["model_calls"]
            and not any(t["event"] == "model_error" for t in proof["traces"]), "GRAPH_TRACE")
    inputs = (state["market_report"], state["investment_debate_state"], state["final_trade_decision"])
    reports, receipts = {}, {}
    for role, material, evidence in zip(ROLES, inputs, ("klines", "funding", "exchange_info"), strict=True):
        # Controlled research decisions preserve the graph's HOLD and its uncertainty.
        veto = role == "research-critic" and (not snapshot["funding"] or
                                              "VETO" in state["investment_debate_state"]["bear_history"])
        reports[role] = dict(action="HOLD" if veto else "RESEARCH", rationale=f"{role} fixture evidence gap",
                             dissent=["Portfolio HOLD", "No scientific evidence"], unknowns=["edge"],
                             evidence_refs=[digest(snapshot), snapshot["sources"][evidence]["raw_sha256"]],
                             novelty="UNKNOWN",
                             history_refs=[], confidence=None, not_authority=True)
        receipts[role] = dict(role=role, profile_id=role, model="FIXTURE", provider="FIXTURE",
                              session_id=digest([role, digest(snapshot), profiles_by_role[role]]),
                              prompt_sha256=digest([role, digest(material), profiles_by_role[role]]),
                              output_sha256=digest(reports[role]), status="COMPLETED", origin=FIXTURE)
    summary = dict(status="COMPLETED", origin=FIXTURE, state_sha256=digest(proof),
                   model_calls=proof["model_calls"], nodes=proof["nodes"])
    return seal_packet(snapshot, repo_sha, reports, receipts, summary, Budget(max_calls=0), latency)


def stage(seat, root, cutoff, hourly, markets):
    """Build original A1 snapshot/packet pairs for the exact hourly U02 cutoff."""
    identities = profile_identity(seat)
    as_of = stamp(datetime.fromtimestamp(cutoff / 1000, UTC))
    repo_sha = a1.validator_identity()["repo_sha"]
    cells = []
    for symbol, (bars, events) in hourly.items():
        data = {"/fapi/v1/exchangeInfo": {"symbols": markets}, "/fapi/v1/klines": bars,
                "/fapi/v1/fundingRate": events}
        snapshot, raw = snapshots.capture(symbol, as_of, [symbol], lambda key, _: (data[key], encoded(data[key])))
        snapshot["synthetic"] = True
        for source in snapshot["sources"].values():
            source["observed_utc"] = as_of
        folder = root / "snapshots" / symbol
        run = root / "run" / symbol
        folder.mkdir(parents=True)
        run.mkdir(parents=True)
        for name, content in raw.items():
            (folder / (name + ".raw.json")).write_bytes(content)
        write_json(folder / "snapshot.json", snapshot)
        start = time.monotonic()
        proof = graph(seat, folder / "snapshot.json", run / "graph.json")
        latency = time.monotonic() - start
        write_json(run / "advisory.json", packet(snapshot, proof, identities, repo_sha, latency))
        cells.append(dict(symbol=symbol, as_of=as_of, timeframe="1h", venue="BINANCE_USDM",
                          contract_type="PERPETUAL", contract_epoch=snapshot["contract_epoch"],
                          producer_repo_sha=repo_sha, packet_sha256=None,
                          snapshot_dir=f"snapshots/{symbol}", packet_dir=f"run/{symbol}"))
    manifest, output = root / "a1.json", root / "observations.json"
    write_json(manifest, dict(schema=a1.INTAKE, batch_id="u04-fixture", mode=a1.SYNTHETIC,
                              anchor_provenance=None, evaluation_clock="CELL_AS_OF",
                              admitted_symbols=list(hourly), prior_snapshot_sha256=[], cells=cells))
    write_json(output, a1.intake(manifest))
    return manifest, output
