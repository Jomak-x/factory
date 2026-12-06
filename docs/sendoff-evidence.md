# Send off evidence and review

Factory separates evidence preparation from judgment. The approved planner, builder, reviewer, and repair models come from the plan revision and the operator's routing policy. An input helper can point a worker to exact evidence. The reviewer interprets the task and code, and the controller verifies the result and determines eligibility for the next stage.

## Runtime enforcement

| Requirement | What Factory checks |
| --- | --- |
| Skills | The approval binds skill contents by digest. Factory selects instructions by worker role and applies UI review instructions to rendered changes. Worker records identify the selected instructions. |
| Research | A profile with a researcher runs it read-only before building. A decision needs a citation to an existing repository file. An empty repository can proceed with a build decision. The broker records completed public search activity when approved. It currently has no source URL receipt, so links supplied by the researcher are advisory. Accepted evidence is reused for the same run attempt and base. |
| Delegation | Regular Codex workers can run up to five native subagents concurrently. Dedicated read-only helpers cannot spawn Codex agents. Pi delegates use the approved worker model and lease, reject repeated requests within a session, and share the existing delegation budget. |
| Edit scope | The controller acquires the approved edit claim before starting the managed builder. It checks the resulting Git diff before retaining changes or accepting the candidate. |
| Task acceptance | Applicable required regression and exact-output checks come from operator configuration. The independent verifier tests the pinned candidate. Publishing requires a matching passing receipt and an accepted review for that candidate. |

Skill receipts identify the instructions chosen for a worker. The review still evaluates whether the implementation meets the task and whether the evidence supports that judgment.

## External PR review

Factory can track CodeRabbit's native check on the exact draft head through the repository's `required_ci_checks` configuration. For CodeRabbit's GitHub Cloud app on Factory, use the `CodeRabbit` check from app ID `347564`. The repository config enables review on drafts and incremental review on pushes. A successful check can accompany a skipped review or actionable comments. When that exact check is required, Factory keeps the draft awaiting CI until the completed CodeRabbit run identifies the verified PR, head and base and its review has no outstanding actionable findings. Open the linked review to inspect a finding. Resolve an addressed inline thread on GitHub and sync again. A body-only finding keeps this head blocked. It creates no private repair workspace. If code changes are needed and no private workspace is already held, approve a new Send off for the follow-up. Trivial findings receive the same treatment as other severities. An unrecognized findings section, a skipped review, or incomplete evidence leaves the draft waiting. A private repair awaiting an operator answer keeps its workspace while Factory independently checks the published head. Factory retains the check receipts. The default CodeRabbit rule only gates delivery. [CodeRabbit status behavior](https://docs.coderabbit.ai/pr-reviews/status-check)

Any repository can require GitHub checks by their exact name and App ID. To also allow private repair of CodeRabbit findings, configure `{"name":"CodeRabbit","app_id":347564,"repair_findings":true}` in `required_ci_checks` before approving the plan and set explicit task write paths. With all required checks green, Factory can reserve an existing repair round for a complete set of unresolved CodeRabbit inline findings on the current head within those paths. The worker receives their file, line and short visible title as untrusted evidence. Missing reviews, incomplete reads, body-only findings, or findings outside the approved scope keep delivery waiting. A changed candidate goes through verification, independent review, the existing draft publication policy, and fresh external checks. Thread resolution stays on GitHub.

A later formal CodeRabbit approval on the same head supersedes its earlier change request when the submission times establish their order. Open threads and independent body findings still hold the draft. If the required checks pass but Factory cannot confirm the review, it pauses new stacked dependents and preserves work already pinned to that head and base. A confirmed finding or changed revision invalidates those dependents.

Factory examines up to four pages of thirty entries per REST collection and looks up thread roots among the last hundred threads. Incomplete history or a missing root keeps the draft waiting. The last pre-merge read observes thread resolution at that instant. GitHub checks the expected head SHA at merge time, but the merge request cannot pin a thread's resolution state. Enforcement at that instant depends on the repository’s GitHub conversation-resolution rule.

## Changes in this draft

- Long, identical verifier logs share one verbatim entry in the reviewer or repair prompt. Every distinct output stays in the prompt. Short prompts retain their existing representation when references would make them larger. Stored receipts continue to carry the original output, independently of the prompt.
- A challenge that names a check reruns that check on a fresh snapshot of the pinned candidate. The controller resolves the original check position, validates its name and command, and compares its failure against the receipt before allowing repair. In the two-check integration fixture, reproduction goes from two container invocations to one. Live verification runs every approved candidate check and runs checks on the base when the approval names an expected regression. Replay runs deferred base controls on the pinned commit.
- The experimental System One selector runs separately on synthetic fixtures. It suggests exact log windows to preload for a strong reviewer. The reviewer can see which window IDs remain and request the complete original log. Selector and reviewer decisions are measured separately.

## Where to use smaller models

| Stage | Input model or deterministic tool | Judgment |
| --- | --- | --- |
| Intake | Parse explicit PR numbers, paths, and checks locally. A span extractor can locate candidate requirements in long messages and point back to the source. | The planner reconciles scope and constraints. The operator approves the exact plan revision. |
| Dispatch | Use the approved role map and available tools. A decision model can rank several already-allowed evidence sources when the intent is ambiguous. | The controller enforces route, permissions, budgets, and tools. |
| Verification | Execute the approved checks, keep exact output, and reproduce the named check on the same commit when needed. | The verifier determines check results. |
| Review and repair | Deduplicate exact output. An optional selector can rank log windows and surface warnings, silent skips, and partial failures. Keep the task, pinned diff, check identities, and full output available. | The approved reviewer judges the candidate. The repair worker gets concrete reproduction evidence. |

Cloudflare used **Clef Flash** to shortlist tools and **Clairic** to locate a PR number and relevant log evidence. Application code fetched the evidence. One general-purpose model diagnosed the failure. Factory already fetches and pins its own evidence, so the analogous experiment starts at the log-reading step. [Michelle Chen's Code Summit talk](https://ai.engineer/talks/cYcYfM9Mvwo-why-cloudflare-became-neolab)

Jev and OpenJev on Neon can score known options at $0.042 per million input tokens. For unknown spans, Clairic Flash or Perplexity's Decider Flash can return source offsets. A Factory integration would verify ranges against the original text and make the original available on demand. Anthropic describes the same progressive retrieval pattern for long agent contexts. Stripe's Minions and ZoomInfo's reviewer evaluation support keeping deterministic checks and independently labeled evidence in the loop. [Neon Decisions](https://neon.com/docs/ai-gateway/decisions) · [Clairic Flash](https://developers.cloudflare.com/workers-ai/models/clairic-flash/) · [Decider Flash](https://openrouter.ai/perplexity/pplx-decider-flash-v1.3:free/) · [Anthropic context engineering](https://www.anthropic.com/research/effective-context-engineering-for-ai-agents) · [Stripe Minions](https://stripe.dev/blog/minions-stripes-one-shot-end-to-end-coding-agents-part-2) · [ZoomInfo judge calibration](https://ai.engineer/code/2026/talks/brian-kennedy)

## Benchmark

Run from the repository root with Python 3.12. The default is local. The optional Neon flags read `NEON_AI_GATEWAY_BASE_URL` and `NEON_AI_GATEWAY_TOKEN` for a benchmark branch. Only the eight fixed synthetic cases are sent. These cover multiple failures, quiet check skips, successful checks with blocking warnings, benign warnings, missing fixture setup, and untrusted text.

```sh
python -m scripts.benchmark_sendoff_evidence
python -m scripts.benchmark_sendoff_evidence \
  --neon-model typesafeai-jev-1-14-0 --neon-model openjev-qwen35-4b \
  --paired-review-selector typesafeai-jev-1-14-0
```

The paired trial presents the same task, candidate diff, and exit code to GPT-6.1 Sol at medium reasoning effort in both arms. The baseline preloads the full log. The indexed arm preloads source windows identified by Jev, falls back to full input when selection is uncertain, and lets the reviewer request the untouched source. It measures missing required windows, incorrect verdicts, reviewer tokens, combined estimated cost at public uncached rates, and latency including selector and retrieval requests. GPT-6.1 Sol is the fixed benchmark control. The VPS controller's pinned reviewer is GPT-6.2 Sol on its configured route. [Neon GPT-6.1 Sol](https://neon.com/docs/ai-gateway/models/gpt-6-1-sol)

| Exact prompt fragment across eight cases | Original bytes | Compacted bytes | Reduction |
| --- | ---: | ---: | ---: |
| Review | 63,191 | 36,319 | 42.5% |
| Repair | 65,840 | 38,968 | 40.8% |

### Paired Neon results

| Eight synthetic cases, same GPT-6.1 Sol reviewer | Full input | Jev index with full-log fallback |
| --- | ---: | ---: |
| Expected review verdicts | 8/8 | 8/8 |
| Cases missing a required cited window | 0 | 0 |
| Reviewer input tokens | 22,213 | 18,963 |
| Estimated total cost | $0.05128 | $0.04656 |
| End-to-end median | 3.41 s | 3.40 s |
| Slowest request | 4.43 s | 12.09 s |
| Full-log fallbacks | 0 | 6 |

Jev forwarded the full log on five cases. The reviewer asked for the full log on a sixth, where a passing check had a material warning. The extra call explains the slowest indexed run. The indexed path used 14.6% fewer reviewer input tokens and cost an estimated 9.2% less. It preserved the expected verdicts and required citations in this small trial, while the extra round trip made the tail slower. The production draft uses exact compaction and targeted reproduction. Selector results are available for further shadow evaluation.

In the short-log selector comparison, Jev fell back on five of eight cases at a 241 ms median, and OpenJev fell back on eight at a 255 ms median. A local keyword filter missed required evidence from a quiet skip and a setup failure. Those results favor trying span extraction on long outputs with actual diagnostic diversity before adding a serial selection step.

### Compare recorded runs

Pass the Factory SQLite path and run ID for a single report. Add a second pair to compare before and after. Run from the repository root with Python 3.12.

```sh
python -m scripts.benchmark_sendoff_runs before.sqlite 111111111111 after.sqlite 222222222222
```

The read-only report includes plan and check identities, exact commits, worker timing and available usage, verification receipts, draft and recorded CI alignment, and stage timing. Compare runs on the same approved task, base, check configuration, and model route. The worker clock starts at session open. When a matching account selection was recorded, the report measures the interval from selection to session open. This interval can include preparatory research. The delivery clock reports handoffs and time to readiness for the final candidate. The recorded wall clock ends at the latest ledger event, which can include later operator activity.

Input usage is cumulative across model requests. Cached input is a subset of that total. The report derives uncached input only when both buckets are available. Last and peak request size and the context limit are reported separately when the worker supplies them. Token deltas require final usage from each worker and complete request coverage when the gateway supplies report counts. Observed Codex child usage is listed separately. The output contains structured metadata only.

## Production evaluation

Evaluate source-span extraction and decision ranking against exact compaction on held-out, operator-approved examples with the pinned reviewer. Include defects that pass CI, spans from several independent checks, replay and repair after a human correction, and clean candidates. Track added or missed blockers, required evidence recall, successful repair, cost, and end-to-end p50 and p95 including repeated tool calls. Any lost blocker calls for another round of shadow evaluation. Keep external model calls off the production critical path while they are in shadow evaluation. [Neon data retention](https://neon.com/docs/ai-gateway/data-retention)

### Browser acceptance for rendered changes

1. For tasks with viewport or interaction requirements, preload a digest-pinned `live.verifier_image` with headless Chromium, its system libraries, locked build dependencies, and an operator-owned fixture entrypoint. Exercise the candidate with synthetic data and loopback services inside the existing offline verifier. For a Mayhem-style task, assert the selector interaction at 320 px and 390 px, including touch and keyboard input where required. Emit a compact summary from the trusted fixture only after the relevant assertions pass. Keep candidate application logs separate from that summary. Exit nonzero if a required assertion fails or the fixture cannot run. [Verifier boundary](../deploy/README.md#model-gateway-and-verifier-boundary)
2. Append the command to the controller-owned `live.checks` in your private copy of the [example live configuration](../live.example.json). For example, after installing the entrypoint in the verifier image, use `{"name":"Native browser acceptance","command":["/opt/verifier/check-native-browser"],"task_keys":["orbit-mayhem"],"required_output_lines":["Orbit 320px: touch navigation and keyboard cancellation passed","Orbit 390px: touch navigation and keyboard cancellation passed","Orbit desktop: draft approval to verified candidate and Factory Board passed"]}`. Match the task key and the full lines your trusted fixture actually prints. If a profile selects checks by name, add the browser check alongside its existing checks. Factory rejects approval when the selected profile omits an applicable check with required lines. Approve the plan with the new check and image. Factory runs the command on a fresh snapshot of the pinned candidate and sends the actual exit status, required lines, missing lines and output to the reviewer. A zero exit status with missing lines fails verification. Successful evidence appears in the draft PR for that exact checked commit.
3. Equip the selected builder image with compatible browser tooling when the builder is expected to run browser checks or capture screenshots before handback. A builder without that tooling should report the gap. The verifier returns check receipts from its disposable snapshot. For PR screenshots, retain the candidate's designated image attachment through the builder or an operator handback.

Factory's native browser fixture applies the candidate's overlays to a baked Omnigent checkout. Build its verifier image with the same [Omnigent commit](../deploy/release/omnigent.ref) and lockfile as the candidate expects. Refresh that image when the upstream pin changes and run the trusted fixture before approving the new image and check.

For the Mayhem canary, an operator ran the pinned browser fixture independently at both widths, checked that the evidence commit added only the screenshot to the tested product tree, and supplied the resulting exact-head receipt for a fresh review. That was a one-off handback. Report the candidate as browser-verified and ready for draft publication after trusted results cover every required viewport, the final candidate passes the approved checks, and the reviewer accepts that candidate. A screenshot documents the rendered view. The viewport receipt establishes the tested behavior.

Repository `TEST.md` files explain how to reproduce behavior and which scenarios to exercise. Store approved executable checks and required lines in the controller configuration and the pinned verifier image. Edits in a candidate, including changes to `TEST.md` and the repository's own tests, cannot modify that approval. [Factory's test recipe](../TEST.md)
