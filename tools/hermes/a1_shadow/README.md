# A1 manual shadow intelligence

`CPW-EDGEPATH-A1-HERMES-TRADINGAGENTS-SHADOW-01`. This is a manually invoked,
noncanonical research advisory path. No caller connects this reader to scientific
admission, candidate qualification, scheduling, execution, or capital.

The host supplies frozen public Binance USD-M evidence independently to native
Hermes `research-scout` and `research-critic` profiles. The unchanged upstream
`TradingAgentsGraph(...).propagate(..., asset_type="crypto")` runs the market
analyst, bull/bear researchers, research manager, trader, risk debaters and
portfolio manager. Hermes `director` synthesizes those original reports. The
independent CPW reader in `tools/research_advisory/a1_consumer.py` verifies the
versioned artifact and writes a C0/C1/C2 comparison, including critic veto,
duplicates, missing inputs, expiry, disagreement, costs and latency. Its only
positive disposition is `REVIEW_QUEUE_ONLY`; it grants no execution authority.

## Isolation and pins

- CPW A1 uses its own worktree, external home and output directories. Existing
  Hermes deployments, M1, Lane B, databases and volumes are not reused.
- Hermes source `f97608f178d1ffeca59860195ab7da295f7c8e5f`, with the merged
  `59559` tool-scope patch SHA-256 `1294e8e88663691f49e4b78d074460f91f9097afbd23a0e005a161f20fe78a6e`.
  Verify both image labels, then invoke its immutable local image ID. `profiles`
  runs offline with no auth mount and proves profile identity across fresh
  container processes. Profile config allows zero tools/MCP/plugins; role
  identity, SOUL, memory and native sessions persist externally.
- TradingAgents v0.7.1 source SHA `c4544913a14ed3df5f1ed7b9e8483270ce20682a`,
  Apache-2.0. The adapter checks the clean source checkout and imported module
  path. No upstream graph/node/class/method implementation is changed. Three
  data edges are process-local: vendor routing, verified snapshot, instrument
  identity. Unknown indicators and unsupported source categories stay UNKNOWN.
  A fresh upstream memory log for each as-of excludes later settlement lessons.
- Use a separate Python 3.11.9 worker. `requirements.lock` freezes registry
  dependencies with hashes; `worker-constraints.txt` excludes the vulnerable
  Soup Sieve 2.10 line. Do not install into CPW or Nautilus environments.
- A1 container labels use project `cpw-edgepath-a1-hermes-shadow-01`. There are
  no services, exposed ports, Compose daemon, Redis volumes, or background
  cycles. Each process is synchronous, disposable, non-root, read-only-root,
  capability-free, with only external A1 state and one separately supplied
  read-only A1 model-key file. There is no Docker socket or project runtime mount.
- `native_hermes.py` runs the native CLI/profile machinery. Its reviewed
  constructor shim caps native output at 2,048 tokens; its HTTP and socket
  guards deny destinations other than OpenAI model endpoints, cap request bytes,
  and deny a second request in a Hermes turn. Graph SDK retries are zero.
  No alternate agent runtime or generic orchestrator is introduced.

## Engineering commands

From this worktree, with an external evidence directory whose parent exists:

```powershell
git clone https://github.com/TauricResearch/TradingAgents.git C:\A1\TradingAgents
git -C C:\A1\TradingAgents checkout --detach c4544913a14ed3df5f1ed7b9e8483270ce20682a
uv venv C:\A1\worker --python 3.11.9
uv pip sync --python C:\A1\worker\Scripts\python.exe --require-hashes tools/hermes/a1_shadow/requirements.lock
python -m tools.hermes.a1_shadow.profiles --home C:\A1\home --output C:\A1\profiles-proof --model gpt-5.4-mini-2026-03-17
python -m tools.hermes.a1_shadow.snapshots --config C:\A1\batch.json --output C:\A1\snapshots
```

Example external batch configuration (symbols are config admitted, and each must
independently resolve to an existing Binance USDT-margined perpetual epoch):

```json
{"symbols":["BTCUSDT","ETHUSDT","SOLUSDT"],"as_of":["2026-11-15T00:00:00Z","2026-11-16T00:00:00Z"]}
```

Capture fixes the cutoff before querying, removes unclosed bars, retains funding
only through cutoff, requires hourly freshness and source hashes, and preserves
raw endpoint responses. Rechecking re-derives normalized fields from those bytes.
Historical exchange metadata establishes contract epoch/identity, not a claim
that all later observed metadata was available at the historical cutoff. Mark,
OI, book, news, strategy eligibility and confidence remain UNKNOWN. This is not
a protected historical-data read or scientific study.

## Provider gate

No credentials or spending permission are included. `run` without `--grant` and
`--auth` writes `BLOCKED_PROVIDER_ONLY`, returns 2, and performs zero model calls.
Only after Karl's explicit approval, put the separate A1 OpenAI project key in an
external owner-controlled file. Do not copy another Hermes auth store or use a
ChatGPT entitlement. The only credential recipients are the isolated A1 worker
and the three named native A1 profiles during their bounded processes. No key is
copied into profile state, Git, output or evidence ZIP.

The external approved grant must match the exact model and entire symbol/as-of
batch. Fields: `schema: cpw_a1_owner_provider_grant_v1`, `approved_by: Karl`,
`approval_reference` (the actual owner decision), `provider: openai`, `model`,
`symbols`, `as_of`, `max_calls`, `max_tokens`, `max_usd`,
`input_usd_per_million`, `output_usd_per_million`, and UTC `expires_utc`.
An example is deliberately not supplied as an approval artifact.

Proposed envelope: `gpt-5.4-mini-2026-03-17`, at most 160 requests, 30 million
conservatively reserved tokens, USD 25, concurrency 1, 2,048 output tokens per
request, 180 seconds per Hermes turn. Reserve 180,000 input UTF-8 bytes as a
conservative token upper bound before each call; the actual request is separately
byte-limited. Native graph model events are retained; unavailable billing is null,
never zero. The host stops on a failed profile, unavailable graph or exhausted
reservation; there is no automatic retry or next batch.

```powershell
& C:\A1\worker\Scripts\python.exe -m tools.hermes.a1_shadow.run `
  --batch C:\A1\batch.json --snapshots C:\A1\snapshots --source C:\A1\TradingAgents `
  --home C:\A1\home --output C:\A1\one-run --model gpt-5.4-mini-2026-03-17 `
  --grant C:\A1\owner-grant.json --auth C:\A1-private\openai-key.txt
```

The complete flow requires actual authenticated model reports before A1 can be
accepted. Synthetic tests never satisfy that requirement. Model failures retain
sanitized HOLD and partial evidence. Native raw events are inspected for secrets
before publication; do not archive the home or key file.

## Replay and tests

The independent CLI reader rechecks the snapshot's original endpoint bytes:

```powershell
python -m tools.research_advisory.a1_consumer --packet C:\A1\one-run\BTCUSDT-0\advisory.json `
  --snapshot C:\A1\snapshots\BTCUSDT-0\snapshot.json --repo-sha <exact-head> `
  --config C:\A1\batch.json --clock 2026-11-15T00:00:00Z --output C:\A1\comparison.json `
  --host-observed-packet-sha256 <host-printed-packet-hash>
```

`--clock` explicitly selects the historical replay evaluation time; it never
makes expired advice current. Current-time evaluation of these archived inputs
must HOLD. No realized return or edge metric is inferred; score is null.
For real source data the reader also requires the packet hash printed by the host
invocation, supplied independently of the artifact. Hashes establish identity;
they do not create model authorship or provider approval.

```powershell
$env:A1_NATIVE_PYTHON='C:\A1\worker\Scripts\python.exe'
$env:A1_UPSTREAM_SOURCE='C:\A1\TradingAgents'
python -m pytest tests/test_a1_shadow.py tests/test_a1_native_graph.py tests/test_a1_containment.py -q
```

The native test executes original graph nodes and causal tool edges with labeled
synthetic LLM responses and socket access denied. It produces original native
state and checkpoint-namespace receipts. Separate contract and physical transport
tests cover identity, TTL, changed hashes, time contamination, secret text,
injection, private/order URLs, budgets, failed roles, unavailable graph,
unsupported symbols, duplicates, dissent and missing grant. Adjacent Hermes
deployment/turn/receipt/coordinator suites protect existing boundaries.
