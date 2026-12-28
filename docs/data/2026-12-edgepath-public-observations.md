# EdgePath public market observations

Manual, offline and noncanonical. Two commands turn public Binance USD-M messages that somebody already received into
sealed evidence, and that evidence into one row per requested market, contract, clock and cutoff.

**No real data has been captured with this.** Real capture is `REAL_PASSIVE_CAPTURE_NOT_AUTHORIZED`: the repository has
no native grant verifier, so every mode except `CONTROLLED_FIXTURE` is refused. The code contains no transport. A
supplied rights claim is described (`ABSENT`, `UNVERIFIED`, `REVOKED`, `EXPIRED`, `OUT_OF_SCOPE`, `MALFORMED`) and never
authorizes anything. A malformed claim is not copied.

## Commands

```powershell
python -B -m tools.data_ingestion.edgepath_observation_capture --tape C:\evidence\tape.json --output C:\evidence\capture
python -B -m tools.research_advisory.market_observation_review --request C:\evidence\request.json --capture C:\evidence\capture --output C:\evidence\batch.json
python -B -m tools.research_advisory.market_observation_review --request C:\evidence\request.json --capture C:\evidence\capture --verify C:\evidence\batch.json --output C:\evidence\receipt.json
```

Add `--a1-manifest` and `--a1-observations` together to join a U01 batch. Exit 0 means complete, 3 means written with
counted gaps or refusals, 2 means `HOLD` with a reason and no output.

Paths must be ordinary files on a Windows fixed drive, outside any repository. Network names, links, hidden folders and
online-only files are refused by their form, before the target is touched. Other platforms are refused, not guessed.

## Inputs

- `tape.json` (`cpw_u02_public_tape_v1`) with `frames.bin` beside it. The tape has `capture_id`, `mode`,
  `rights_claim`, `start_ms`, `end_ms` and `frames`. Each frame has an `envelope`, `size` and `sha256`; the bytes are
  concatenated in `frames.bin`. A test or another recorder can hand the same (envelope, bytes) pairs to `capture()`.
- Envelope: `channel symbol interval start_ms end_ms limit send_ms receive_ms session`. `end_ms` is the inclusive end
  time as sent to the exchange. For `funding`, `interval` is the declared settlement schedule, or null when unknown. For
  `depth_snapshot`, `limit` is the requested number of levels, or null when unknown.
- Channels: `exchange_info`, `klines`, `mark_klines`, `index_klines`, `premium_klines`, `funding`, `premium_index`,
  `book_ticker`, `depth_snapshot`, `depth_delta`, `disconnect`.
- Request (`cpw_u02_observation_request_v1`): `request_id`, `capture_sha256`, `a1_observations_sha256` or null,
  `label_as_of_ms`, `coverage` windows and 1 to 64 `cells` of `symbol`, `contract_epoch`, `timeframe`, `as_of_ms`.
  `contract_epoch` is the exchange's `onboardDate`. The hashes are the caller's anchors; keep them apart from the files.

Limits: 10,000 frames, 4 MB per frame, 256 MB and 7 days per capture, 5,000 book levels per side, 4 MB per output.
Anything over a limit is refused, never dropped.

## Sealing and replay

Bytes go into hash-chained segments under `<output>.partial`. The folder is renamed only after everything is sealed. An
interrupted run leaves the `.partial` folder; move it away and rerun. A replay recomputes every hash and every verdict,
and needs the same parsing code that sealed the capture. A malformed message is kept and counted with a reason. A
malformed envelope refuses the tape.

## Rows

| Disposition | Meaning |
|---|---|
| `OBSERVED` | every feature is `KNOWN` |
| `PARTIAL` | at least one feature is `KNOWN` |
| `UNAVAILABLE` | no usable listing at the cutoff, or no `KNOWN` feature |
| `REFUSED` | contract not eligible, other contract epoch, or unsupported clock |
| `MISSING` | symbol not in any listing received so far |

- **Clocks.** Only messages received at or before the cutoff can affect a row. A message with no receipt time is
  counted and changes nothing. Exchange and local clocks are not synchronized; one second of skew is tolerated and
  receipt delay is not latency.
- **Closed bars.** A bar counts as closed only if a later bar follows it in the same answer, or if the request left
  more than one second after its close. So a row exactly on the hour never has the bar that ends there. Its bar
  features are `STALE` or `UNKNOWN`. Ask for a cutoff a few seconds later to get them; only the exact hour can join an
  advisory.
- **Contracts.** Only USDT-quoted, USDT-margined perpetuals in `TRADING` state with valid filters are
  `ELIGIBLE_FOR_REVIEW`. That is not scientific admission or permission to trade. A listing is valid for 24 hours. A
  new epoch or changed filters start empty, and older live messages are refused. Two different listings with one
  server time are both refused. Nothing is claimed about listings before the first one received. The batch holds the
  counts, the hash and the requested entries of each listing used; `eligibility(...)` returns the full snapshot with
  that hash.
- **Features.** Each has a state (`KNOWN`, `UNKNOWN`, `STALE`, `INVALID`), unit, event time, receipt time and source
  hashes. Quotes and books expire after 10 seconds, mark and index after 60. Fee, slippage and fill quality are always
  `UNKNOWN`: public market data does not contain them.
- **Books.** A book is used only while a snapshot, its bridging update and every later update connect. Any gap,
  conflict, crossing, disconnect or new session empties it until a new snapshot. After a contradiction, nothing up to
  that update is used again, so one false, very high update id can keep a book unavailable. A full snapshot page says
  nothing about prices beyond its last level, so levels out there are never used. Depth is the displayed top five
  levels. `book_sequence` records the session, last update, frames and a hash chain over every update applied.
- **Funding.** Settled and indicated rates are separate. A missing settlement mark is `UNKNOWN`, not zero. Schedules
  of 1, 2 and 4 hours are kept as they are and marked `UNSUPPORTED` for the native 8-hour M1 checks.
- **Labels.** They sit apart from the rows on the later `label_as_of_ms` clock: `PENDING`, `UNOBSERVED`, `CENSORED`,
  `INVALID` or `KNOWN`, with the raw close of the next bar. They are not returns or scores.
- **U01 advisory.** Joined only on the exact symbol, epoch, hourly cutoff and evidence class, after the U01 reader has
  recomputed it. The critic's decision is shown as it is, also beside a refused market row; market data never changes a
  `HOLD`. A damaged advisory is counted as `INVALID` and gives no decision.
- **M1 coverage.** The merged M1 probe and coverage check run over sealed responses, for eligible contracts only and
  as of `label_as_of_ms`. Any contradicted bar or settlement inside the window refuses it. This is retrospective
  coverage, not point-in-time evidence or science admission.

## For later packages

- `load_verified(request, capture, batch, a1_paths)` rebuilds the batch from sealed bytes. Do not read `batch.json`
  directly.
- `instrument_definitions(capture, sha256, cutoff_ms, symbols)` returns original listing rows of eligible contracts in
  the shape the native Nautilus parser reads. It refuses the whole request if one symbol is not eligible. It is not an
  execution source.

## Rollback

Stop using the commands, keep the external evidence for lineage and revert the pull request. Nothing imports these modules
except their tests, and no canonical state is written.
