# Send off evidence

Factory attaches the pinned patch, approved task, baseline and candidate check receipts, and relevant challenges to the read-only reviewer prompt. A repair prompt can include the same verifier output again in its feedback and challenge reproduction. The controller now gives long, identical check outputs a shared entry in each prompt, with a zero-based reference where the text was repeated. It uses the original representation when the reference format costs more. The board and replay still read the original receipts. The reviewer's check index still points to the same check and the controller still matches reproduction and publication against the pinned candidate.

## What to borrow from other systems

- Cloudflare used **Clef Flash** to shortlist tool choices and **Clairic** to extract a PR number and relevant log text. Application code fetched the logs and one general-purpose model diagnosed the failure. One recorded example went from 17.2 to 9.2 seconds with 94% fewer general-purpose model tokens. Factory already fetches and pins its own evidence before making one reviewer call, so its comparison starts at the evidence handed to that model. [Michelle Chen's Code Summit talk](https://ai.engineer/talks/cYcYfM9Mvwo-why-cloudflare-became-neolab)
- Stripe puts deterministic checks and bounded repair alongside model steps in its Minions. ZoomInfo tests narrow judgments against actual tool results and human labels before relying on them. For Factory, verifier exit codes, the expected baseline failure, approval, reproduction, and CI belong to controller code. A model can suggest evidence to read or flag an ambiguous receipt. [Stripe Minions](https://stripe.dev/blog/minions-stripes-one-shot-end-to-end-coding-agents-part-2) · [ZoomInfo's judge calibration](https://ai.engineer/code/2026/talks/brian-kennedy)
- Neon offers Jev and OpenJev at $0.042 per million input tokens with no output charge. These models answer bounded questions and can rank pre-enumerated source windows. A small chat model can choose several windows at once. Cloudflare's open-weight Clairic Flash and Perplexity's Decider Flash extraction endpoint are useful comparators when the job is to locate exact spans across a longer log. [Neon Decisions](https://neon.com/docs/ai-gateway/decisions) · [Neon pricing](https://neon.com/ai-gateway) · [Clairic Flash](https://developers.cloudflare.com/workers-ai/models/clairic-flash/) · [Decider Flash](https://openrouter.ai/perplexity/pplx-decider-flash-v1.3:free/)

## Benchmark

Run from the repository root with Python 3.12. The default run is local. The optional flags use `NEON_AI_GATEWAY_BASE_URL` and `NEON_AI_GATEWAY_TOKEN` for a Neon benchmark branch. Each selector uses eight calls, and the paired reviewer uses sixteen. The script sends eight fixed synthetic cases and rejects unknown evidence IDs. It reports provider usage, estimated cost at public uncached rates, and per-case misses and fallbacks.

```sh
python -m scripts.benchmark_sendoff_evidence
python -m scripts.benchmark_sendoff_evidence \
  --neon-model typesafeai-jev-1-14-0 --neon-model openjev-qwen35-4b \
  --neon-model gpt-5-nano --neon-model gpt-6-luna --reviewer gpt-6-luna
```

### Exact compaction

| Prompt fragment across eight cases | Original UTF-8 bytes | Compacted UTF-8 bytes | Reduction |
| --- | ---: | ---: | ---: |
| Review | 63,191 | 36,319 | 42.5% |
| Repair | 65,840 | 38,968 | 40.8% |

On the authenticated Neon benchmark branch, the same GPT-6 Luna reviewer used **13,197 → 8,117 input tokens**, down **38.5%**. Both runs used 150 output tokens. Estimated cost was **$0.00139 → $0.00089**. The compact run returned all eight expected verdicts and their diagnostic windows. The full run returned seven and one invalid response on the successful check with a material warning. Median latency was **1.20 → 1.14 s**, and the slowest call was **1.43 → 1.57 s**. This was one paired run on eight constructed cases with intentionally repeated output. It establishes input savings on those cases. It leaves production review quality and end-to-end latency open.

### Cheap evidence selection

Eight cases covered a clean control, misleading and material warnings, multiple causes, a multiline failure, a silent skip, a failure to start checks, and untrusted text. A model fallback forwards every window. The p95 with eight sequential samples is the slowest request.

| Selector | Cases missing a required window after fallback | Full fallbacks | Cases with extra windows | p50 / p95 | Estimated inference cost |
| --- | ---: | ---: | ---: | ---: | ---: |
| Keywords | 2 | 0 | 2 | Local | $0 |
| Neon Jev 1.14 | 0 | 5 | 5 | 258 / 595 ms | $0.000186 |
| Neon OpenJev | 0 | 8 | 8 | 262 / 531 ms | $0.000149 |
| Neon GPT-5 Nano | 0 | 0 | 7 | 919 / 1,291 ms | $0.000157 |
| Neon GPT-6 Luna | 0 | 0 | 1 | 1,063 / 1,369 ms | $0.000172 |

Jev's raw choices missed evidence on two cases and OpenJev's missed evidence on one. Their fallbacks explain the zero misses after forwarding. Luna was the most selective model in this sample, with a roughly one-second call before the reviewer would start. Factory uses exact compaction in the draft and keeps these model calls in the benchmark.

For a follow-up shadow evaluation, feed each candidate's source windows to the cheapest viable model and retain the raw log. Calibrate on one set of approved examples and measure on a held-out set with the same pinned reviewer. Track required span recall, missed blockers, false blockers on clean controls, disagreements, fallback rates, successful repair, and end-to-end p50 and p95 including the selector. Compare provider-reported cached and uncached usage with exact compaction as the baseline. Use a separately approved data and spend boundary before sending private check output to a provider. [Neon data retention](https://neon.com/docs/ai-gateway/data-retention)
