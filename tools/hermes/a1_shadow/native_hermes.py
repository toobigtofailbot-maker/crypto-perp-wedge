"""Network boundaries for native subscription clients and the pinned Hermes CLI."""
import importlib
import ipaddress
import json
import os
import socket
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

ROUTES = {
    "openai-codex": ("chatgpt.com", "/backend-api/codex/responses"),
    "chatgpt": ("api.openai.com", "/v1/responses"),
}
SUPPORT = {
    "openai-codex": {
        ("GET", "chatgpt.com", "/backend-api/codex/models"),
        ("GET", "chatgpt.com", "/backend-api/wham/usage"),
        ("POST", "auth.openai.com", "/oauth/token"),
    },
    "chatgpt": {
        ("GET", "api.openai.com", "/v1/models"),
        ("GET", "auth.openai.com", "/.well-known/jwks.json"),
        ("POST", "auth.openai.com", "/api/accounts/oauth/token"),
    },
}


def catalog_rows(entries, offered=None):
    rows = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        slug = item.get("slug")
        if not isinstance(slug, str) or (offered is not None and slug not in offered):
            continue
        if offered is None and str(item.get("visibility")).lower() in {"hide", "hidden"}:
            continue
        levels = item.get("supported_reasoning_levels") or item.get("supported_reasoning_efforts") or []
        if not isinstance(levels, list):
            levels = []
        efforts = [v.get("effort") if isinstance(v, dict) else v for v in levels]
        rows.append({"id": slug, "name": str(item.get("display_name") or slug),
                     "efforts": [v for v in efforts if isinstance(v, str)]})
    return rows


def guards(provider, model=None, reasoning=None, before_request=None):
    import httpx
    import requests

    host, path = ROUTES[provider]
    support = SUPPORT[provider]
    state = {"attempts": 0, "status": None, "catalog": []}

    def check(method, url, headers, body):
        parsed = urlsplit(str(url))
        if parsed.scheme != "https" or parsed.port not in (None, 443) or parsed.username:
            raise RuntimeError("A1_PROVIDER_EGRESS_DENIED")
        route = (method, parsed.hostname, parsed.path)
        authorization = headers.get("Authorization", "")
        if authorization.lower().startswith("bearer sk-"):
            raise RuntimeError("A1_NON_SUBSCRIPTION_CREDENTIAL")
        if route in support:
            return False
        selected_model = model.get("model") if isinstance(model, dict) else model
        selected_effort = model.get("reasoning") if isinstance(model, dict) else reasoning
        if route != ("POST", host, path) or selected_model is None:
            raise RuntimeError("A1_PROVIDER_PATH_DENIED")
        if state["status"] in (402, 429):
            raise RuntimeError("A1_SUBSCRIPTION_USAGE_LIMIT")
        if not authorization.startswith("Bearer "):
            raise RuntimeError("A1_SUBSCRIPTION_AUTH_REQUIRED")
        if len(body) > 180000:
            raise RuntimeError("A1_INPUT_BOUND")
        payload = json.loads(body)
        if payload.get("model") != selected_model or payload.get("store") is not False:
            raise RuntimeError("A1_MODEL_OR_STORAGE")
        if selected_effort and (payload.get("reasoning") or {}).get("effort") != selected_effort:
            raise RuntimeError("A1_REASONING_MISMATCH")
        tools = payload.get("tools") or []
        if (provider == "openai-codex" and tools) or any(t.get("type") != "function" for t in tools):
            raise RuntimeError("A1_HOSTED_TOOLS_DENIED")
        if before_request:
            before_request()
        state["attempts"] += 1
        return True

    requests_send = requests.Session.send

    def httpx_check(request):
        billable = check(request.method, request.url, request.headers, request.content)
        request.extensions["timeout"] = {"connect": 10, "read": 90, "write": 30, "pool": 10}
        return billable

    def protect_clients(module):
        sync_send, async_send = module.Client.send, module.AsyncClient.send

        def send(client, request, *args, **kwargs):
            inference = httpx_check(request)
            response = sync_send(client, request, *args, **{**kwargs, "follow_redirects": False})
            if inference:
                state["status"] = response.status_code
            return response

        async def async_wrapper(client, request, *args, **kwargs):
            inference = httpx_check(request)
            response = await async_send(client, request, *args, **{**kwargs, "follow_redirects": False})
            if inference:
                state["status"] = response.status_code
            return response

        module.Client.send, module.AsyncClient.send = send, async_wrapper

    def request_wrapper(client, request, **kwargs):
        billable = check(request.method, request.url, request.headers, request.body or b"")
        response = requests_send(client, request, **{**kwargs, "allow_redirects": False})
        if billable:
            state["status"] = response.status_code
        if request.method == "GET" and urlsplit(request.url).path == "/v1/models" and response.ok:
            state["catalog"] = response.json().get("models", [])
        return response

    protect_clients(httpx)
    # The pinned worker's OpenAI SDK uses httpx2, while Hermes uses httpx.
    if "httpx2" in sys.modules:
        protect_clients(sys.modules["httpx2"])
    requests.Session.send = request_wrapper
    hosts = {host, *(route[1] for route in support)}
    allowed = set()
    for domain in sorted(hosts):
        for attempt in range(3):
            try:
                answers = socket.getaddrinfo(domain, 443, type=socket.SOCK_STREAM)
                break
            except socket.gaierror:
                if attempt == 2:
                    raise
                time.sleep(1)
        allowed.update(item[4][0] for item in answers)
    if not allowed or not all(ipaddress.ip_address(ip).is_global for ip in allowed):
        raise RuntimeError("A1_PROVIDER_DNS_DENIED")

    def audit(event, args):
        if event == "socket.connect":
            address = args[1]
            if not isinstance(address, tuple) or address[0] not in allowed or address[1] != 443:
                raise RuntimeError("A1_SOCKET_DENIED")
    sys.addaudithook(audit)
    return state


def hermes_main():
    if Path("/opt/hermes/.hermes_build_sha").read_text().strip() != "f97608f178d1ffeca59860195ab7da295f7c8e5f":
        raise RuntimeError("A1_HERMES_PIN")
    sys.path.insert(0, "/opt/hermes")
    from hermes_cli.auth_codex import resolve_codex_runtime_credentials

    # Authenticate only from the mounted Hermes root before any profile is selected.
    creds = resolve_codex_runtime_credentials(read_only=True)
    if not creds.get("api_key"):
        raise RuntimeError("A1_HERMES_NATIVE_SIGN_IN_REQUIRED")
    if sys.argv[1:] == ["catalog"]:
        import requests
        from agent.codex_headers import codex_account_headers
        from agent.model_metadata import fetch_codex_catalog_entries

        guards("openai-codex")
        token = resolve_codex_runtime_credentials()["api_key"]
        headers = {"Authorization": f"Bearer {token}", **codex_account_headers(token)}
        entries, status = fetch_codex_catalog_entries(lambda url: requests.get(url, headers=headers, timeout=15))
        if status != 200 or not entries:
            raise RuntimeError("A1_HERMES_AUTHENTICATED_CATALOG_UNAVAILABLE")
        print(json.dumps({"catalog": catalog_rows(entries)}))
        return

    role = sys.argv[2]
    if sys.argv[1] != "-p" or role not in {"research-scout", "research-critic", "director"}:
        raise RuntimeError("A1_HERMES_PROFILE_REQUIRED")
    # The native entry module selects the profile at import time.
    main = importlib.import_module("hermes_cli.main").main
    if os.environ["HERMES_HOME"] != f"/opt/data/profiles/{role}":
        raise RuntimeError("A1_HERMES_PROFILE_MISMATCH")

    def one_request():
        if observed["attempts"]:
            raise RuntimeError("A1_REQUEST_COUNT_BOUND")

    observed = guards("openai-codex", os.environ["A1_MODEL"], os.getenv("A1_REASONING"), one_request)
    runtime = importlib.import_module("run_agent")
    native_init = runtime.AIAgent.__init__

    def bounded_agent(agent, *args, **kwargs):
        print(json.dumps({"type": "a1_agent_scope", "provider": kwargs.get("provider"),
                          "toolsets": kwargs.get("enabled_toolsets"), "fallback": bool(kwargs.get("fallback_model"))}))
        if (kwargs.get("enabled_toolsets") != [] or kwargs.get("fallback_model")
                or kwargs.get("provider") != "openai-codex"):
            raise RuntimeError("A1_NATIVE_TOOL_OR_FALLBACK_SCOPE")
        native_init(agent, *args, **kwargs)
        if agent.tools:
            raise RuntimeError("A1_NATIVE_TOOLS_DENIED")

    runtime.AIAgent.__init__ = bounded_agent
    try:
        main()
    finally:
        print(json.dumps({"type": "a1_subscription_transport", "attempts": observed["attempts"],
                          "status": observed["status"]}), flush=True)


if __name__ == "__main__":
    hermes_main()
