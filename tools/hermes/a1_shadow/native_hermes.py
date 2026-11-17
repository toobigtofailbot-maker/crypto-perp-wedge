"""Runs inside the sealed Hermes image; native CLI/profile/session ownership remains upstream.

The constructor shim only caps output tokens. Socket and HTTP guards deny all
non-provider egress; no provider runtime, tools, graph or agent is implemented here.
"""
import ipaddress
import json
import os
import socket
import sys
import time
from pathlib import Path


def guards(max_requests=None):
    import httpx
    original_send = httpx.Client.send
    original_async_send = httpx.AsyncClient.send

    requests_sent = 0
    deadline = time.monotonic() + 1800
    def check(request):
        nonlocal requests_sent
        if time.monotonic() >= deadline:
            raise RuntimeError("A1_BATCH_DEADLINE")
        if request.url.host != "api.openai.com" or request.url.scheme != "https" or request.url.port not in (None, 443):
            raise RuntimeError("A1_PROVIDER_EGRESS_DENIED")
        if request.method != "POST" or request.url.path not in ("/v1/chat/completions", "/v1/responses"):
            raise RuntimeError("A1_PROVIDER_PATH_DENIED")
        body = json.loads(request.content)
        if body.get("model") != os.environ["A1_MODEL"] or len(request.content) > 180000:
            raise RuntimeError("A1_MODEL_OR_INPUT_BOUND")
        if body.get("stream"):
            # Native streaming is allowed; native usage may remain UNKNOWN on interruption.
            pass
        cap = body.get("max_completion_tokens", body.get("max_output_tokens", body.get("max_tokens")))
        if not isinstance(cap, int) or not 0 < cap <= 2048:
            raise RuntimeError("A1_OUTPUT_BOUND")
        if max_requests is not None and requests_sent >= max_requests:
            raise RuntimeError("A1_REQUEST_COUNT_BOUND")
        requests_sent += 1
        request.extensions["timeout"] = {"connect": 10, "read": 90, "write": 30, "pool": 10}

    def send(client, request, *args, **kwargs):
        check(request)
        return original_send(client, request, *args, **kwargs)

    async def async_send(client, request, *args, **kwargs):
        check(request)
        return await original_async_send(client, request, *args, **kwargs)

    httpx.Client.send, httpx.AsyncClient.send = send, async_send
    allowed = {item[4][0] for item in socket.getaddrinfo("api.openai.com", 443, type=socket.SOCK_STREAM)}
    if not all(ipaddress.ip_address(ip).is_global for ip in allowed):
        raise RuntimeError("A1_PROVIDER_DNS_DENIED")

    def audit(event, args):
        if event == "socket.connect":
            address = args[1]
            if not isinstance(address, tuple) or address[0] not in allowed or address[1] != 443:
                raise RuntimeError("A1_SOCKET_DENIED")
    sys.addaudithook(audit)


if __name__ == "__main__":
    if Path("/opt/hermes/.hermes_build_sha").read_text().strip() != "f97608f178d1ffeca59860195ab7da295f7c8e5f":
        raise RuntimeError("A1_HERMES_PIN")
    sys.path.insert(0, "/opt/hermes")
    guards(max_requests=1)
    import cli
    native_agent = cli.AIAgent
    def bounded_agent(*args, **kwargs):
        if kwargs.get("enabled_toolsets") != [] or kwargs.get("fallback_model"):
            raise RuntimeError("A1_NATIVE_TOOL_OR_FALLBACK_SCOPE")
        kwargs["max_tokens"] = 2048
        agent = native_agent(*args, **kwargs)
        if agent.tools:
            raise RuntimeError("A1_NATIVE_TOOLS_DENIED")
        return agent
    cli.AIAgent = bounded_agent
    from hermes_cli.main import main
    main()
