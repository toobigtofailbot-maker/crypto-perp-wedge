"""Physical request guards in a subprocess; all permitted responses remain labeled mocks."""
import subprocess
import sys


def test_native_request_guard_rejects_exfiltration_private_order_budget_and_model():
    code = '''
import json, os, socket
from unittest.mock import patch
import httpx
from tools.hermes.a1_shadow.native_hermes import guards
os.environ['A1_MODEL'] = 'FIXTURE'
with patch.object(socket, 'getaddrinfo', return_value=[(2, 1, 6, '', ('93.184.216.34', 443))]):
    guards(max_requests=1)
transport = httpx.MockTransport(lambda r: httpx.Response(200, json={'origin':'LABELED_MOCK_TRANSPORT'}))
client = httpx.Client(transport=transport)
body = {'model':'FIXTURE', 'max_completion_tokens':2048, 'messages':[]}
cases = [
 ('http://127.0.0.1/admin', body),
 ('https://fapi.binance.com/fapi/v1/order', body),
 ('https://api.openai.com/v1/files', body),
 ('https://api.openai.com/v1/chat/completions', dict(body, model='UNAPPROVED')),
 ('https://api.openai.com/v1/chat/completions', dict(body, max_completion_tokens=2049)),
 ('https://api.openai.com/v1/chat/completions', dict(body, messages=['x'*180001])),
]
for url, data in cases:
    try: client.post(url, json=data)
    except RuntimeError: pass
    else: raise AssertionError('unsafe request admitted')
assert client.post('https://api.openai.com/v1/chat/completions', json=body).json()['origin']=='LABELED_MOCK_TRANSPORT'
try: client.post('https://api.openai.com/v1/chat/completions', json=body)
except RuntimeError as e: assert str(e)=='A1_REQUEST_COUNT_BOUND'
else: raise AssertionError('retry admitted')
for address in [('127.0.0.1',443), ('93.184.216.34',80)]:
    with socket.socket() as sock:
        try: sock.connect(address)
        except RuntimeError: pass
        else: raise AssertionError('socket admitted')
print('8 unsafe HTTP cases / private and wrong-port sockets denied; zero external calls')
'''
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
