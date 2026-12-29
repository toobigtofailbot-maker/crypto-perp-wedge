# U03 controlled quantitative fixtures

Windows fixed local volumes only. Use a dedicated clean checkout and an external scratch folder. This is an engineering preview with zero real trials and unknown qualification. The native path requires the disposable two-database test fixture and a local Prefect 3.8.6 endpoint. U02 real capture and the A2 study remain separately gated.

## Worker setup

Use Python 3.11.9 x64. The lock in tools/research_advisory/edgepath_quantitative_worker.lock.json identifies distributions, source trees and the two compiled Qlib modules. In a dedicated external folder put the fixed worker script and adjacent lock, a worker venv at worker/, and the two MIT source trees. Extract the RD-Agent license and rdagent/scenarios/qlib/developer/factor_runner.py to rsrc/ and Qlib LICENSE, pyproject.toml and qlib/ to qsrc/ from the exact commits in the lock. Use git archive ZIP to retain LF bytes. Install the lock's exact distribution versions into the separate worker venv. From the SHA256-pinned pyqlib wheel extract only the two .pyd files under qlib/data/_libs into qsrc/. Both matching .pyx sources were compared to the checkout. The wheel supplies compiled imports only. Check the installed tree digest before use. No provider or stock data initialization.

The parent starts the base Python interpreter with -I -S -B. It supplies an isolated profile, single-threaded numerical libraries and a job with a one-process limit, 90-second wall and CPU budgets and a 1.5 GiB process memory limit. The fixed worker uses pipes and a Python audit hook. This assumes trusted installed code and a single writer to the runtime directory. It is not an OS filesystem or network sandbox. Native extensions can bypass Python hooks. The runtime uses no downloaded market data, provider credentials or serialized model.

## Manual review

Generate fresh U02 batches using tests/test_edgepath_quantitative_contract.py generated(root). Persist the request with the native encoded function. Each input triple names an original request, capture folder and verified batch for a single sealed tape. Repeat the input option for every batch.

```powershell
python -B -m tools.research_advisory.edgepath_quantitative_review --request C:/scratch/request.json --runtime C:/scratch/runtime --input C:/scratch/req0.json C:/scratch/capture C:/scratch/batch0.json --output C:/scratch/review.json
```

Use the same inputs and add --verify for exact replay. For an A1 pair use the Python Inputs API. The API returns a Review containing the report and raw fixture source rows. No advisory decision is upgraded. The report binds the request, observed grid, labels, worker outputs, trials, counts and content hash. Failed or uncovered cells are retained. The numeric packet excludes validation and inference labels. Per clock it uses 32 training decisions, four purged, 16 validation, four embargoed and eight inference. The target compares the first fully opened future bar close with the last closed price. Validation uses the later verified label only. Two feature sets compare lagged return alone against lagged return and realized funding. The signed RD-Agent Pearson coefficient is a redundancy diagnostic, with absolute correlation at least .99 disqualifying the challenger. Qlib ridge uses separate training and prediction datasets. Lower validation MSE wins, ties favor baseline.

## Native boundary

Use fixture_search_id(verified, candidate) when building the native request. Its digest commits the review and selected candidate to the search, handoff and custody before dispatch. The reader rechecks that identity after consumption. Pass original proofs containing handoff, reader, result and expected feedback to aggregate with the sealed inputs. Supply expected for byte comparison with an existing batch. Verify while the disposable custody records are still valid.

The selected graph chooses a center of 50 bars for the baseline or 100 for the challenger in the existing 0003 fixture. Trend is fixed at 100, leaving 44 hourly bars after the warmup window. Volatility is 30 or 50. Require at least 120 bars, seed 17 and two distinct proposals. The graph does not become an execution signal. Tests/test_edgepath_quantitative_native.py shows the manual call. The consumer requires the verified review, original inputs, a matching frozen handoff and an existing TEST_ONLY lease. The Prefect entry returns feedback, native result and flow ID. Verify each return against the original native result with verify_feedback before using aggregate. The batch identifies missing candidates and counts outcomes separately from requests. Interruption requires HOLD and read-only reconciliation. No automatic retry.

The fixture uses a single capture, multiple bounded U02 requests and two distinct loopback test databases. Unsupported clocks, incomplete windows and unsupported structures are excluded. U04 can consume verified review data only with the stated limitations. Full RD-Agent provider workflows are outside this preview. Reconsider PySR only with a safe expression mapping, isolation and measured incremental benefit. Reconsider Shinka only with a bounded evaluator and useful novelty. Roll back by disabling the opt-in consumer and reverting the reviewed change. Preserve evidence and refusal records.
