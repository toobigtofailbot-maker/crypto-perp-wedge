"""Independent CPW shadow reader. Produces comparison records only; no dispatch imports."""
from __future__ import annotations

import argparse
from pathlib import Path

from tools.hermes.a1_shadow.contracts import (
    ROLES,
    UPSTREAM_SHA,
    Rejected,
    closed,
    digest,
    read_json,
    require,
    safe_text,
    utc,
    verify_report,
    verify_snapshot,
    write_json,
)


def consume(packet, snapshot, *, repo_sha, admitted, clock, prior=(), host_observed_packet_sha256=None):
    result = {"schema": "cpw_a1_comparison_v1", "not_authority": True, "decision": "HOLD",
              "reason": None, "C0": "HOLD", "C1": "HOLD", "C2": "HOLD", "disagreement": False,
              "duplicate": False, "predictive_score": None, "evaluation_utc": clock}
    result["synthetic"] = snapshot.get("synthetic", "UNKNOWN") if isinstance(snapshot, dict) else "UNKNOWN"
    try:
        closed(packet, "schema not_authority repo_sha upstream_sha snapshot_sha256 symbol as_of cutoff expires_utc timeframe venue contract_epoch reports receipts graph history_refs subscription_usage latency_seconds strategy_eligibility confidence content_sha256")
        require(packet["schema"] == "cpw_a1_advisory_v1" and packet["not_authority"] is True, "AUTHORITY")
        unsigned = {k: v for k, v in packet.items() if k != "content_sha256"}
        require(digest(unsigned) == packet["content_sha256"], "PACKET_HASH")
        verify_snapshot(snapshot, packet["snapshot_sha256"])
        require(packet["repo_sha"] == repo_sha and packet["upstream_sha"] == UPSTREAM_SHA, "REPO_OR_UPSTREAM")
        require(packet["symbol"] == snapshot["symbol"] and packet["symbol"] in admitted, "WRONG_OR_UNSUPPORTED_SYMBOL")
        for field in ("as_of", "timeframe", "venue", "contract_epoch"):
            require(packet[field] == snapshot[field], "IDENTITY_MISMATCH")
        require(packet["cutoff"] == packet["as_of"], "CROSS_TIME")
        require(0 < (utc(packet["expires_utc"]) - utc(packet["as_of"])).total_seconds() <= 3600, "TTL_BOUND")
        require(utc(packet["as_of"]) <= utc(clock) < utc(packet["expires_utc"]), "STALE_TTL")
        require(packet["strategy_eligibility"] == "UNKNOWN" and packet["confidence"] is None, "UNMEASURED_QUALIFICATION")
        require(set(packet["reports"]) == set(ROLES) and set(packet["receipts"]) == set(ROLES), "FAILED_SPECIALIST")
        for role in ROLES:
            verify_report(packet["reports"][role])
            require(set(packet["reports"][role]["evidence_refs"]) <= {
                packet["snapshot_sha256"], *(v["raw_sha256"] for v in snapshot["sources"].values())}, "UNRESOLVED_EVIDENCE")
            receipt = packet["receipts"][role]
            closed(receipt, "role profile_id model provider session_id prompt_sha256 output_sha256 status origin")
            require(receipt["role"] == role and receipt["profile_id"] == role and receipt["status"] == "COMPLETED"
                    and receipt["session_id"] and receipt["model"] and receipt["provider"], "FAILED_SPECIALIST")
            require(receipt["origin"] in {"HOST_OBSERVED_NATIVE_HERMES", "LABELED_SYNTHETIC"}, "RECEIPT_ORIGIN")
            require(receipt["output_sha256"] == digest(packet["reports"][role]), "REPORT_HASH")
        require(len({packet["receipts"][r]["session_id"] for r in ROLES}) == 3, "SPECIALIST_IDENTITY")
        require(packet["receipts"][ROLES[0]]["output_sha256"] != packet["receipts"][ROLES[1]]["output_sha256"], "DUPLICATED_SPECIALISTS")
        graph = packet["graph"]
        closed(graph, "status origin state_sha256 nodes model_calls")
        require(graph["status"] == "COMPLETED" and graph["model_calls"] >= 8
                and {"Market Analyst", "Bull Researcher", "Bear Researcher", "Research Manager", "Portfolio Manager"} <= set(graph["nodes"]), "UNAVAILABLE_UPSTREAM")
        require(graph["origin"] in {"NATIVE_AUTHENTICATED", "LABELED_SYNTHETIC"}, "GRAPH_ORIGIN")
        if not snapshot["synthetic"]:
            require(host_observed_packet_sha256 == packet["content_sha256"], "HOST_OBSERVATION_ANCHOR_REQUIRED")
            require(graph["origin"] == "NATIVE_AUTHENTICATED" and all(
                r["origin"] == "HOST_OBSERVED_NATIVE_HERMES" and r["provider"] == "openai-codex"
                for r in packet["receipts"].values()), "MOCK_AS_REAL")
        usage = packet["subscription_usage"]
        closed(usage, "requests_reserved max_requests observed_tokens max_observed_tokens token_usage complete")
        require(0 <= usage["requests_reserved"] <= usage["max_requests"] <= 160
                and 0 <= usage["observed_tokens"] <= usage["max_observed_tokens"] <= 2_000_000,
                "SUBSCRIPTION_BUDGET_EXCEEDED")
        require(isinstance(packet["latency_seconds"], (int, float)) and packet["latency_seconds"] >= 0, "LATENCY")
        safe_text(str(packet["reports"]))
        result["C1"] = packet["reports"]["research-scout"]["action"]
        result["C2"] = packet["reports"]["director"]["action"]
        result["disagreement"] = len({r["action"] for r in packet["reports"].values()}) > 1
        result["duplicate"] = packet["snapshot_sha256"] in prior
        result["subscription_usage"] = usage
        result["latency_seconds"] = packet["latency_seconds"]
        # Dissent changes the independent consumer decision, even when the director recommends research.
        if result["duplicate"]:
            result["reason"] = "DUPLICATE_SNAPSHOT"
        elif packet["reports"]["research-critic"]["action"] == "HOLD":
            result["reason"] = "CRITIC_HOLD"
        elif result["C2"] in {"RESEARCH", "SHADOW_RECOMMEND"}:
            result["decision"], result["reason"] = "REVIEW_QUEUE_ONLY", "DIRECTOR_WITHOUT_CRITIC_VETO"
        else:
            result["reason"] = "DIRECTOR_NO_OPPORTUNITY_OR_HOLD"
    except (Rejected, KeyError, TypeError, ValueError, OverflowError) as exc:
        result["reason"] = str(exc) if isinstance(exc, Rejected) else "MALFORMED_PACKET"
    return result


def main():
    p = argparse.ArgumentParser()
    for name in ("packet", "snapshot", "repo-sha", "config", "clock", "output"):
        p.add_argument("--" + name, required=True)
    p.add_argument("--host-observed-packet-sha256")
    args = p.parse_args()
    snapshot = read_json(args.snapshot)
    from tools.hermes.a1_shadow.snapshots import recheck_raw
    recheck_raw(snapshot, Path(args.snapshot).parent)
    record = consume(read_json(args.packet), snapshot, repo_sha=args.repo_sha,
                     admitted=read_json(args.config)["symbols"], clock=args.clock,
                     host_observed_packet_sha256=args.host_observed_packet_sha256)
    write_json(Path(args.output), record)


if __name__ == "__main__":
    main()
