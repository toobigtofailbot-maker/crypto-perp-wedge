# EdgePath ICM, Skill and XL Workflow

Shared procedure for Claude Code and Codex on EdgePath work packages. This file is the only home for three rules:
ordered skill start, skill receipts, and what a coherent XL package is. Everything else is a link. It grants no
authority: repo truth, the active WP and `AGENTS.md` win, in the order `AGENTS.md` states.

## Five context layers

ICM (Interpretable Context Methodology) organizes context here. It adds no folders, orchestrator or second entry file.

| Layer | Question | Existing home | Load |
|---|---|---|---|
| L0 | Where am I? | `AGENTS.md` and the startup anchors it lists | always |
| L1 | Where do I go? | `docs/ai/codex/README.md` tier router, then the WP Context Budget (P0/P1/P2) | on entry |
| L2 | What does this stage do? | active WP, its frozen spec, path list and stop conditions, in external scratch | per stage |
| L3 | Which stable rules apply? | `docs/ai/codex/VALIDATION_POLICY.md`, `docs/ai/codex/PROTECTED_PATHS.md`, `docs/ai/codex/WP_EXECUTION_REPORT.md`, native contracts, pinned skill definitions | when the stage needs them |
| L4 | What am I working on? | external scratch, task inputs, test evidence | this run only |

L4 never enters the repository unless the WP lists the path. It holds no credentials or protected data.
If two files state one rule, keep the home and link from the other.

## Ordered start

1. Read the WP identity and scope. Invoke **Ponytail LITE** before planning, coding or research. It cuts unneeded
   work, never acceptance.
2. **Spec Kit** (`speckit-specify`, then `speckit-plan`): write the bounded spec before the plan, in an external scratch
   project. Its `.specify/` support files go there too. Create no constitution, tracked specs or second governance.
3. **Find Skills**: one bounded search of the trusted installed inventory for a real gap. Search only, no install.
4. **wp-predraft-inspector**, **wp-readiness-preflight**, **wp-minimum-test-plan**: repo truth, call graph, path
   freeze, requirement-to-test trace.
5. Implement and debug inside the frozen paths, then validate by the tier in `docs/ai/codex/VALIDATION_POLICY.md`.
6. **runtime-authority-boundary-review**, **wp-one-shot-review**, **canonical-evidence-audit**, then
   **verification-before-completion** before any completion claim, and **pr-evidence-reconcile** on the posted PR.
   Audit and verification are separate steps.

Conditional: `icm-architect` for a guidance or routing change; `sharp-edges`, `property-based-testing`,
`variant-analysis` or a security or supply-chain skill when the change has that risk; `prompt-optimizer`,
`session-handoff-compact` and `doc-coauthoring` in their own phase. Do not run a skill as ritual.

## Trusted definitions

Use the installed client definition, or the pinned original below. A matching name is not proof: compare the hash.
Hashes are SHA-256 of the LF text. All four sources are MIT.

| Skill | Source and commit | File | SHA-256 |
|---|---|---|---|
| Spec Kit 1.4.9.dev0 | `github/spec-kit` `902ee5facce8791560e8e5a5eafbe9dee37cd2ea` | `templates/commands/specify.md` | `e3e7595ef13e1f05fd8dd72f794f1f46fe6074beb6abb0602c6ab036312c5a02` |
| Spec Kit | same | `templates/commands/plan.md` | `206a0386d20b3eed4c087a4d9de247a3e7b2b59348bf3c801fc74f63ca2726a5` |
| Find Skills | `vercel-labs/skills` `cf40f6eb937e8ec9212250622e95d59b276f6802` | `skills/find-skills/SKILL.md` | `f9b871b279ed2af6400435f7f1ed4168e8e2db9f86b94c4baba0a50a235c09a6` |
| icm-architect | `RinDig/icm-architect` `8bc2f5610d3843b3ffa31a142effe6b6337fef3c` | `SKILL.md` | `f655cd999ab3181ed04e00ad5eaa2733b69481765d5231b6cfe79a9b6222e96a` |
| ICM method | `RinDig/Interpretable-Context-Methodology` `02ba5d85c7871b75c7c702a2d8da6524723d53d4` | `README.md` | `70de436095660ec442d0c897aeebdb75b623952ee0aadd520ab3494e73694442` |

Prefer the native client skill and record the hash it loaded. Spec Kit skills are rendered from these templates by its own
client integration, so their hash differs: check it against the install's `PROVENANCE.json`. Without a native install,
fetch the pinned text into external scratch, read it as data and say so in the receipt. Installing needs the owner's
approval, is additive, and leaves no copy in this repository.

## Receipts

External, one entry per skill, in invocation order:

```text
order, phase, skill, client, session, started_utc, method, definition, sha256, source_pin, license, output, effect
```

- `method` is `SKILL_TOOL` (the client loaded it) or `PINNED_DEFINITION_READ_AND_APPLIED` (read from the pinned text).
- `output` points at a real file or result. `effect` says what changed because of it, or `none`.
- A listed skill that did not run is `NOT_INVOKED` with the reason. A mandatory one that cannot be recovered or
  safely run is `BLOCKED`, and the package cannot claim workflow acceptance.
- Unknown stays `UNKNOWN`. A receipt proves one client only: a Claude Code run is not proof for Codex, or the reverse.

## Coherent XL packages

"Narrow" in `AGENTS.md` means one mergeable objective, a finite frozen path list and stated validation. It does not
mean few files. One XL package may carry an end-to-end capability across code, tests and docs when:

- the WP names the exact paths, with no wildcard, and every changed path is on that list;
- one writer owns one branch and one PR;
- the parts are useless or unverifiable when split;
- the tier follows blast radius. Size neither raises nor lowers it, and no gate or test is weakened.

A needed path outside the list stops that part. Report the smallest amendment and finish the safe rest.

## Close

Compare the full diff, staged, unstaged and untracked files with the frozen list. Report by
`docs/ai/codex/WP_EXECUTION_REPORT.md`. Return one ZIP with a verified `MANIFEST.sha256`, failures included. The writer's
own review is not independent acceptance: Side review checks the exact head and Karl alone merges. After the merge,
check merged main against the report and correct stale status before the next package starts.
