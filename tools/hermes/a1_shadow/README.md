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
duplicates, missing inputs, expiry, disagreement, subscription usage and latency. Its only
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
  capability-free, with only the external A1 Hermes home and the read-only
  launcher. Native profiles use Hermes's supported root OAuth fallback within
  this home. TradingAgents owns its separate native OAuth store. There is no
  Docker socket or project runtime mount.
- The launcher checks the effective native provider and tool list. Requests are
  restricted to each provider's native OAuth and subscription endpoints. The
  TradingAgents subscription client omits output caps because its protocol
  refuses them. A1 bounds request starts, body size and observed token usage.
  A single response may cross the token threshold. The runner records the
  overrun and stops before starting another request.

## Engineering commands

From this worktree, with an external evidence directory whose parent exists:

```powershell
git clone https://github.com/TauricResearch/TradingAgents.git C:\A1\TradingAgents
git -C C:\A1\TradingAgents checkout --detach c4544913a14ed3df5f1ed7b9e8483270ce20682a
uv venv C:\A1\worker --python 3.11.9
uv pip sync --python C:\A1\worker\Scripts\python.exe --require-hashes tools/hermes/a1_shadow/requirements.lock
python -m tools.hermes.a1_shadow.profiles --home C:\A1\home --output C:\A1\profiles-proof --model auto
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

## Native account sign-in

Sign in as the owner through both native flows. Use a fresh, dedicated Hermes
home created by the profile command above and a separate TradingAgents account
directory. Execute these commands from a standalone PowerShell terminal:

```powershell
docker run --rm --init -it --read-only --cap-drop=ALL --user 10000:10000 --tmpfs /tmp:size=64m,mode=1777 --env HOME=/tmp --env HERMES_HOME=/opt/data --mount type=bind,src=C:\A1\home,dst=/opt/data --entrypoint /opt/hermes/bin/hermes cpw-extreme-hermes:wp-extreme-hermes-01 auth add openai-codex --type oauth --no-browser
$env:USERPROFILE = 'C:\A1\tradingagents-account'
New-Item -ItemType Directory -Force -Path $env:USERPROFILE | Out-Null
Push-Location C:\A1\TradingAgents
try { & C:\A1\worker\Scripts\python.exe -m cli.main login chatgpt }
finally { Pop-Location }
```

The module invocation is the pinned `tradingagents login chatgpt` entry point.
The first application manages its own Hermes OAuth state. The second writes to
its own application directory under the dedicated USERPROFILE. Leave both
stores in place. Native sign-in codes and callback URLs stay in the interactive
flows. Omit both account directories from evidence archives.

Invoke A1 from the CPW worktree. The owner correction authorizes this bounded
subscription run. Missing sessions produce `OWNER_NATIVE_SIGN_IN_REQUIRED`.
The runner records both authenticated catalogs before selecting GPT-6.2 Sol
with low or Light reasoning. If either provider lacks this combination, the
batch stops before inference for an owner decision.

```powershell
& C:\A1\worker\Scripts\python.exe -m tools.hermes.a1_shadow.run `
  --batch C:\A1\batch.json --snapshots C:\A1\snapshots --source C:\A1\TradingAgents `
  --home C:\A1\home --tradingagents-account C:\A1\tradingagents-account --output C:\A1\one-run
```

The runner starts at most 160 subscription requests, one at a time, with a
30-minute request-start deadline and a 180-second timeout per Hermes turn.
It records native token counts where available, marks missing measurements, and
stops after a provider usage-limit response or after observing 2 million tokens.
There is no retry cycle. A failure preserves sanitized HOLD and partial evidence.
Authentic model reports remain mandatory for acceptance.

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

### Batch replay

`tools/research_advisory/a1_batch_review.py` replays 1 to 64 explicitly listed cells, with any mix of admitted symbols
and cutoffs, through the same snapshot check, raw recheck and reader. It captures nothing and uses no network.

```powershell
python -m tools.research_advisory.a1_batch_review --manifest C:\A1\review.json --output C:\A1\observations.json
python -m tools.research_advisory.a1_batch_review --manifest C:\A1\review.json --verify C:\A1\observations.json --output C:\A1\receipt.json
```

The manifest's folder is the only input root. Every field is required and unknown fields refuse:

```json
{"schema":"cpw_a1_batch_intake_v1","batch_id":"review-1","mode":"ARCHIVED_ADVISORY_REPLAY",
 "anchor_provenance":"HOST_PRINTED_LOG","evaluation_clock":"CELL_AS_OF",
 "admitted_symbols":["BTCUSDT"],"prior_snapshot_sha256":[],
 "cells":[{"symbol":"BTCUSDT","as_of":"2026-11-15T00:00:00Z","timeframe":"1h","venue":"BINANCE_USDM",
  "contract_type":"PERPETUAL","contract_epoch":1569398400000,"producer_repo_sha":"<40 hex, packet producer>",
  "packet_sha256":"<64 hex, host-printed>","snapshot_dir":"snapshots/BTCUSDT-0","packet_dir":"one-run/BTCUSDT-0"}]}
```

- Take `packet_sha256` from the host log, never from the packet. The reader records its stated origin
  (`HOST_PRINTED_LOG`, `OPERATOR_SUPPLIED` or `CONTROLLED_FIXTURE`) and cannot prove custody.
- `SYNTHETIC_FIXTURE_REPLAY` takes only labeled synthetic artifacts, with `anchor_provenance` and `packet_sha256` null.
- `evaluation_clock` is `CELL_AS_OF` or one UTC time. The native reader alone decides expiry.
- List every cell found beside the listed ones. An unlisted sibling, or any unlisted link, refuses the batch.
- Manifest, `--verify` and `--output` paths must be plain local paths outside any repository. Network, device, mapped or
  substituted drive, `..` and dot-folder paths are refused before any file is touched. Links are never followed: a linked
  cell is one refused row. Inputs must be ordinary files on this computer, without extra hard links; online-only cloud
  files are refused.
- On Linux a mounted network share looks like a local folder and is not detected. Do not use one.
- Keep inputs in a folder that nothing else writes to. Another local process could still swap a path between the check
  and the read.
- Each cell ends as `VERIFIED_REVIEW_QUEUE_ONLY`, `VERIFIED_HOLD`, `REFUSED` or `MISSING`. Token counts are cumulative
  over the producer run; do not add them up.
- Exit code 0 means every cell was verified, 3 means the file was written with refused or missing cells, 2 means
  nothing was written.
- `--verify` recomputes from the originals and needs the same reader commit. After the checkout moves, run the
  intake again. Python callers use `load_verified(manifest, observations)`, which returns recomputed rows.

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
unsupported symbols, duplicates, dissent and missing native sign-in. Adjacent Hermes
deployment/turn/receipt/coordinator suites protect existing boundaries.
