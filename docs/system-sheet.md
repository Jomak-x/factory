# Omnigent Factory system sheet

Put a reviewed plan into background execution from Omnigent chat. Follow the run, open its worker chat and evidence, and review the draft from the same conversation.

## The flow

```mermaid
flowchart LR
    U["Plan in Omnigent chat"] --> P["Review exact plan revision"]
    P --> S["Send off"]
    S --> C["Factory queues the approved work"]
    C --> B["Isolated builder"]
    B --> V["Independent verification"]
    V --> R["Reviewer"]
    R -->|Reproduced objection| B
    R -->|Decision needed| U
    R -->|Verified commit| D["Draft PR and evidence"]
    D --> U
```

The chart follows the same-chat workflow exercised in the compiled Omnigent fixture. The inventory below lists the evidence for each surface and the remaining live checks.

| Mode | What happens after review | What remains with the operator |
| --- | --- | --- |
| **Plan** | Factory records the approved revision. | Decide whether to send an execution plan later. |
| **PR** | Factory runs one approved task or a bounded dependent stack and attaches draft evidence. | Review, request another revision, or merge. |
| **Auto** | Factory starts ready tasks within the approved scope, dependencies, and budget. | Answer blocking questions, adjust the budget, pause, or take over. |

## 1. Chat and background monitor

The normal conversation stays open. Desktop shows the editable plan to the side, and a native drawer gives phones access to the same plan and controls. **Send off** pins the revision, repository, base commit, checks, and budget. The original chat shows the current phase, decision needed, worker link, or verified draft according to the run state.

**What to try:** Change the plan after opening a second view. Attempt to send the stale revision. Send the current revision, keep chatting, reload, and confirm that the same chat still shows the run.

## 2. Worker, verifier, and exact-commit PR

Factory grants a worker one isolated authoring workspace. The verifier gets a separate checkout and trusted check instructions. A challenge produces a check or a question. The builder can repair or rebut, after which the verifier checks the new candidate. Factory freezes or stops the worker before takeover or artifact handback. A stacked child gets fresh evidence when its base changes.

Before writing to the forge, Factory records the verified candidate and the exact branch head it observed. This lets a restarted controller reconcile a draft after an interrupted push or metadata update. Branch writes use force-with-lease, and the draft must carry the same Factory run marker.

Factory checks the work window before each push, PR creation, or PR update. After expiry it can read back a matching open draft that the forge already saved. It verifies the current head and base with read-only GitHub permissions. A draft that still needs a write waits for a renewed window.

On a restart after an unclean exit, Factory checks the recorded Docker daemon and Omnigent worker location before it clears any worker quarantine. A planned migration starts with a clean shutdown on the old runtime so its worker cleanup can finish.

**Pause queue** holds later stages. **Take over** fences the active writer and gives the operator its retained checkout on the Factory host. The operator edits over private SSH, then asks the same chat to reverify the exact commit. Later attempts keep their handbacks in separate checkouts.

| Evidence | Match this before treating it as current |
| --- | --- |
| Approved plan | Revision, proposed scope, planned checks, and pinned base SHA |
| Local checks | Exact base and candidate SHAs, expected failure for a required regression, and passing candidate |
| Review verdict | The candidate SHA and disposition for every blocking objection |
| Draft and CI | Draft head SHA and the applicable GitHub check result for that revision |

**What to try:** Open a challenge that led to a repair. Compare the tested candidate SHA with the draft head. Trigger a restart during publication and confirm the same draft is recovered.

## 3. Collaboration board, Firstmate, and swarm

The board holds one thread for each scoped task, its dependencies, its current claim, and the proof needed by the next role. An investigator supplies a reproduction, a builder proposes a fix, and a reviewer records the verification. A lease identifies the current writer and expiration permits recovery. When you stage an approved swarm finding, Factory reproduces its line digest on the current pinned base and includes that receipt in the builder's task. A moved base calls for a fresh investigation and approval.

Firstmate for Factory is an opt-in Omnigent profile with Firstmate's pinned upstream `diagnostic-reasoning` skill. The operator binds it to one planning chat. It stages reviewed work and accepts an actual user's `/auto` flag for a bounded sequence. Factory owns execution. The same chat can read recent reported activity from an existing Firstmate fleet through its optional private ledger export. A read-only swarm scopes separate investigations and returns deduplicated findings for approval. [Firstmate setup and fixture](../integrations/firstmate/README.md)

**What to try:** Claim one task from two sessions, wait for expiry, and verify a stale holder cannot submit new evidence. Finish the investigator → builder → reviewer handoff and follow the receipts through one thread.

## 4. Model accounts and quota

The authorized Codex subscription is the first configured route. The account view displays the selected route, known usage, limits, and reset time. Unavailable data appears as **Unknown**. Neon credits and capped paid fallbacks have separate approval.

At low quota, capture the exact commit, workspace, completed checks, current obstruction, and next action. Notify the source chat and pause. Expand **Checkpoint details** on desktop or mobile to get the run ID and full workspace commit. If the time window expired, renew it in the original chat, then separately resume the checkpoint after a reset or a manual switch. An existing draft is reconciled.

The original Codex worker's nested sandbox failed the offline preflight on the VPS. The split Factory adapter uses three containers for the native worker chat, Codex account broker, and offline repository workspace. Managed tests in Cloud and on the VPS proved exact chat replies, shell and patch writes confined to the job, and fenced handback. The authenticated Omnigent file API could see its own control file and returned the account directory absent. The subscription route adds a persistent broker-only credential store, serializes sign-in and refresh, and verifies included quota before inference. The account owner still needs to sign in for live acceptance. [Account routes and evidence](accounts.md)

## 5. MLflow and improvement

SQLite and Git retain control state and exact evidence. Optional OpenTelemetry spans connect stages, review rounds, and reported usage to the chat, approved revision, candidate and draft. Replay rechecks retained candidates against an independently rerun clean control and drafts an improvement plan for approval. On the VPS, MLflow 3.18.0 retained nine workflow stages, a planning span and a replay span from one real Codex controller fixture. The fixture used synthetic provider tokens and CI. Both the native chat and the four completed workflow stages reported 250 tokens.

## 6. One-VPS topology

```mermaid
flowchart LR
    P["Phone or browser"] --> H["Private HTTPS"]
    H --> O["Omnigent and account auth"]
    O --> C["Loopback Factory controller"]
    C --> S["SQLite and Git evidence"]
    C --> W["Rootless isolated workers"]
    C --> V["Separate verifier"]
    C --> M["Optional MLflow OTLP"]
    C --> F["Owned GitHub repo and CI"]
```

The VPS fixture runs on private loopback. Its authenticated check exercised Plan, single PR, stack, Auto, and same-chat follow-up. Two managed Goose sessions ran inside rootless Docker. The verifier reproduced a reviewer objection, and the repaired draft and fixture CI returned to the original chat at the exact verified commit. A separate VPS test verified systemd startup for the split Codex and Goose routes and verified private HTTP and WebSocket relaying. Private phone access awaits Tailscale HTTPS Certificates. The live run needs official Codex sign-in, a scoped GitHub App, and an owned repo with a base branch and CI. Private native PR review also needs a GitHub-authorized review host. [VPS pilot notes](../deploy/omnigent/VPS-PILOT.md)

## Evidence and build inventory

| Component | Evidence so far | Next live acceptance |
| --- | --- | --- |
| Controller queue and modes | Cloud and VPS fixture reached Plan, PR, stacked PR, and Auto. | Repeat with the chosen live repository and approved limits. |
| Stack after a parent merge | Native **Send off** ran two tasks in bounded Auto with Codex and a simulated forge. After the simulated owner squash, Factory invalidated the old child receipt and ran a fresh isolated build, verification, and read-only review. The same child draft received the new head and exact-commit simulated CI in the original chat. | Repeat on a repository with the owner's configured merge strategy and CI. |
| Restart during publication | On the VPS, a disposable controller exited after the local forge saved a draft from the real Codex runtime. A fresh process restored the exact draft and its simulated CI in the original chat. The forge recorded one draft creation and recovery started zero model requests. | Validate normal service startup with the chosen live accounts and repository. |
| Draft saved before expiry | The VPS rehearsal restarted with the work window already expired. The original chat recovered the exact existing draft and simulated CI. The deadline stayed expired, and recovery started zero model requests and made zero draft writes. | Confirm the scoped installation can read the chosen live repository and its PRs. |
| Managed builders and isolated verifier | On the VPS, browser **Send off** launched two Codex builder attempts and two read-only review sessions with a synthetic subscription. The independent verifier reproduced the objection, checked the repair, and tied the simulated draft and CI to the repaired commit. The worker left no live spool jobs. | Run the split worker with the owner’s included Codex quota. |
| Draft attach and native PR review | Desktop and mobile opened the native PR panel in the original chat after checking its head and base against the receipt. If native review later sees a changed revision, Factory marks its earlier checks as historical and withdraws the verified badge. | Open an owned repo’s actual PR and verify CI applies to its exact head. |
| Native chat and phone drawer | Compiled Omnigent and local fixture checked plan revisions, send-off, same-chat receipt, and phone-sized Plan approval. | Open the private tailnet URL from the operator’s phone. |
| Pause, takeover, and reverify | The VPS fixture stopped a real Codex worker after its patch and preserved the exact edit. Reverify queued the operator's new commit until resume. Trusted checks and the read-only reviewer accepted one simulated draft. | Edit a handed-back checkout through the operator's private VPS access. |
| Claim threads and swarm | The VPS fixture deduplicated one finding across two read-only scopes. Both real Codex builder attempts received its pinned digest. The native board thread retained the reproduced challenge and exact simulated draft after repair. Local tests covered expiration, fencing, and rejection when a finding's base moved. | Review the board on a representative project. |
| Firstmate and quota recovery | Fixtures exercised staged plans, Auto gates and named routes. The real Codex AppServer on the VPS denied repair at the synthetic quota threshold. An expired time window was renewed in mobile Omnigent, then the same checkpoint resumed to the verified simulated draft. | Configure account and runner credentials on the VPS. |
| MLflow stages and replay | The VPS fixture joined real Codex stages and synthetic usage to the approved chat and exact repaired draft. The same 11 traces survived tracking restart. The replay reran the failed candidate, repair and clean control and left an improvement plan for approval. | Confirm reported usage against the authorized provider route. |
| One-VPS pilot | Pinned SSH, sudo, private startup and relay checks passed. The separate VPS restart rehearsal reused its first simulated draft and finished its three-task stack with one draft per task. Desktop and mobile Chromium reopened the same native chat after restart. | Configure private phone access and execute one real draft with applicable CI. |

[Native Omnigent setup](../integrations/omnigent/native/README.md) · [One-VPS setup](../deploy/README.md) · [Observability](observability.md) · [Design references and Unslop checks](references-chat-factory.md)

The separate HTML system sheet embeds actual Omnigent desktop and phone-width fixture screenshots. The native recording opens a seeded planning conversation, edits and sends its plan, shows the active native composer and reproduced challenge, and returns to the same verified result in the phone drawer. It also exercises Plan-only approval from the phone layout.
