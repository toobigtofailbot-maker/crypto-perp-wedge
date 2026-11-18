"""Exercise both native subscription routes with synthetic, offline transports."""
import subprocess
import sys

import pytest


@pytest.mark.parametrize(("provider", "route"), [
    ("chatgpt", "https://api.openai.com/v1/responses"),
    ("openai-codex", "https://chatgpt.com/backend-api/codex/responses"),
])
def test_subscription_routes_reject_fallback_and_stop_on_usage_limit(provider, route):
    code = '''
import socket
import sys
from unittest.mock import patch
import httpx
from tools.hermes.a1_shadow.native_hermes import guards
provider, route = sys.argv[1:]
with patch.object(socket, 'getaddrinfo', return_value=[(2, 1, 6, '', ('93.184.216.34', 443))]):
    state = guards(provider, 'FIXTURE', 'low')
responses = []
def fixture(request):
    responses.append(request)
    return httpx.Response(429, json={'origin':'LABELED_MOCK_TRANSPORT'})
client = httpx.Client(transport=httpx.MockTransport(fixture))
body = {'model':'FIXTURE', 'store':False, 'reasoning':{'effort':'low'}}
headers = {'Authorization':'Bearer SYNTHETIC_OAUTH_MARKER'}
for url, data, auth in [
    ('http://127.0.0.1/admin', body, headers),
    ('https://fapi.binance.com/fapi/v1/order', body, headers),
    ('https://api.openai.com/v1/chat/completions', body, headers),
    (route, body, {'Authorization':'Bearer sk-test-fake'}),
    (route, body, {}),
    (route, dict(body, model='UNAPPROVED'), headers),
    (route, dict(body, store=True), headers),
    (route, dict(body, tools=[{'type':'web_search'}]), headers),
    (route, dict(body, reasoning={'effort':'high'}), headers),
    (route, dict(body, input='x'*180001), headers),
]:
    try: client.post(url, json=data, headers=auth)
    except RuntimeError: pass
    else: raise AssertionError('unsafe request admitted')
assert client.post(route, json=body, headers=headers).status_code == 429
try: client.post(route, json=body, headers=headers)
except RuntimeError as e: assert str(e) == 'A1_SUBSCRIPTION_USAGE_LIMIT'
else: raise AssertionError('retry admitted')
assert len(responses) == state['attempts'] == 1
with socket.socket() as sock:
    try: sock.connect(('127.0.0.1',443))
    except RuntimeError: pass
    else: raise AssertionError('private socket admitted')
'''
    result = subprocess.run([sys.executable, "-c", code, provider, route], capture_output=True,
                            text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
