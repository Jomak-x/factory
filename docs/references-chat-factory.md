# Research for the chat-first Factory

## Start in a normal Omnigent chat

The original handoff describes the Orbit demo at 14:05–14:23. The engineer asks for a plan, edits or annotates the plan beside chat, and sends it to a Minion with the approved plan and extra instructions. The Minion works in a fresh remote workspace and can ask for input. The Cloud proxy returned CONNECT 403 for the video and the Minions article during this check. The timing and interaction come from the firsthand notes in the uploaded handoff. [Orbit at 14:05](https://www.youtube.com/watch?v=0Rqoe5qyCJQ&t=845s) · [Orbit at 14:23](https://www.youtube.com/watch?v=0Rqoe5qyCJQ&t=863s) · [Stripe Minions](https://stripe.dev/blog/minions-stripes-one-shot-end-to-end-coding-agents-part-2)

Keep the editable plan beside the conversation on desktop. Use the host's session drawer on phones. One **Send off** action approves a specific revision and returns the background run link. The author can continue the conversation immediately. The original chat shows structured progress, pending decisions, and the draft result even after a reload. Clear stale approval when the plan changes. Keep the Factory board available for cross-task collaboration and let the native chat remain the normal entry point.

## Omnigent owns the interaction

The pinned integration uses Omnigent commit `b4d8705dd968b128a50344d66ca866643fd9ef5b`. The freshly checked public HEAD was `56bf952739186226383e5083958471fbca3ea046`. Both extension contracts expose sandboxed pages, summaries, and native session navigation. The documented V1 API has no chat-side contribution and supplies neither raw authenticated fetch nor a session WebSocket. Keep the extension iframe's existing boundary. A small native shell integration can carry the conversation ID, open the desktop panel and mobile drawer, and call a fixed authenticated route with action-specific request types. The host must enforce conversation ownership and the same-origin write check independently of the UI. [Pinned browser extension contract](https://github.com/omnigent-ai/omnigent/blob/b4d8705dd968b128a50344d66ca866643fd9ef5b/docs/extending/browser_extensions.md) · [Current checked contract](https://github.com/omnigent-ai/omnigent/blob/56bf952739186226383e5083958471fbca3ea046/docs/extending/browser_extensions.md)

The source already provides desktop push panels, a mobile `MobilePanelDrawer`, native buttons and task states. The native Tasks panel's Continue and Stop controls apply to its own main session. Give Factory's remote send-off and run controls their own distinct operations. Reuse native PR and session navigation. Bind a progress event to its source session and Factory run; a delayed worker event must not change a different chat's panel. [Workspace panels](https://github.com/omnigent-ai/omnigent/blob/b4d8705dd968b128a50344d66ca866643fd9ef5b/web/src/shell/AppShellWorkspacePanels.tsx) · [Mobile drawer](https://github.com/omnigent-ai/omnigent/blob/b4d8705dd968b128a50344d66ca866643fd9ef5b/web/src/shell/MobilePanelDrawer.tsx) · [Native plan controls](https://github.com/omnigent-ai/omnigent/blob/b4d8705dd968b128a50344d66ca866643fd9ef5b/web/src/shell/PlanRunButton.tsx)

## Reviewer feedback is a loop

Spotify's feedback-loop article could not be loaded through the managed proxy. The public Omnigent resolver documents the independent pieces needed here. Preserve the original reproduction, distinguish a behavioral failure from a broken setup, run the bug check on the exact base and candidate, and rerun broader coverage. Harbor uses a separate verifier environment and an explicit artifact handoff. GitHub ties required checks to a particular commit. [Spotify](https://engineering.atspotify.com/2025/12/feedback-loops-background-coding-agents-part-3) · [Omnigent resolve agent](https://github.com/omnigent-ai/omnigent/blob/56bf952739186226383e5083958471fbca3ea046/dev/resolve-agent/README.md) · [Harbor separate verifier](https://github.com/laude-institute/harbor/blob/cf4bd0043f4e3a91847edf1b799343caf74cf182/docs-mintlify/tasks/separate-verifier.mdx) · [GitHub required checks](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/troubleshooting-required-status-checks)

| Stage | Handoff record |
| --- | --- |
| Builder | Candidate SHA and a short explanation of the change. |
| Reviewer | Concrete objection naming the accepted intent, observed behavior, and a reproducible check. |
| Independent verifier | Trusted check identifier, exact tested SHA, exit status, and evidence. A required regression check fails for the expected reason on the pinned base and passes on the candidate. |
| Builder response | Repair with a fresh candidate or rebuttal with reproducible evidence. Recheck each candidate and preserve the reason a blocker closes. |
| Decision | Pause for the operator if intent is disputed or the approved round budget ends. Publish a draft at the tested commit and show applicable CI separately. |

## Cross-task coordination

Vercel Board's current source defines a task as a thread with a lease, dependencies, and a recorded outcome. Its agent guide asks participants to read the existing discussion and attach proof. Use the same ownership invariant in Factory. A task is ready after its dependencies finish. One claim protects writes, stale handles fail after expiration, and one thread retains evidence for the next role. Open-Inspect separates sandbox lifecycle from the session users reconnect to. Use that pattern to keep chat reloads independent from worker execution. [Vercel Board](https://github.com/vercel/board/blob/dac920a50b9f8857da7e678a1d1ad2b3e1648c30/README.md#hand-work-to-agents) · [Open-Inspect architecture](https://github.com/open-inspect/background-agents/blob/7cbbb7033c0d2774a9289548795aa3d6a934e92e/docs/HOW_IT_WORKS.md)

## Unslop review of the native surfaces

The public Unslop Design source checked for this work reports version 1.14.2 at commit `2195acdafd0e7a51280c5e1e552aceb3ca5df0a3`. Its web playbook verifies rendered hierarchy, token reuse, contrast, focus, target sizes, and horizontal scrolling. Use the host's own tokens, text sizes, and controls. Review the authenticated native page, since a measurement of its login screen says little about Factory. [Unslop skill](https://github.com/marcosnovo/unslop-design/blob/2195acdafd0e7a51280c5e1e552aceb3ca5df0a3/SKILL.md) · [Web playbook](https://github.com/marcosnovo/unslop-design/blob/2195acdafd0e7a51280c5e1e552aceb3ca5df0a3/web.md)

| Review | Proof to collect in the rendered shell |
| --- | --- |
| Hierarchy | At 1280 px with plan open, the conversation remains readable and **Send off** is the single primary handoff action. Run status uses words and native role colors. |
| Focus | Tab reaches the editor and send action predictably. Opening and closing the phone drawer restores focus. Every interactive control has a visible focus state. |
| Responsive | At 390, 768, and 1280 px, the page and panel fit without horizontal scrolling. On a phone the conversation resumes when the plan drawer closes. |
| Contrast | Measure text against its actual dark and light rendered backgrounds. Target WCAG AA 4.5:1 for ordinary text and 3:1 for large text or meaningful icons. |
| Content | Show one next action for a paused or challenged run. Keep exact commit evidence and the native PR action available from the result. Unavailable usage reads “Unknown.” |

A source scan on the three files of the earlier standalone board flagged 137 spacing, type, or radius values outside the scanner's default scale and 26 raw colors in components. The native Factory scan covered seven files and flagged the plan editor's viewport-relative height cap. The cap keeps a long input from displacing the surrounding controls on a phone.

An authenticated Chromium pass measured the actual Factory panel at 390, 768, 1280, and 1440 px in the default theme. The document and active panel fit each width. The visible text and buttons sampled in those states met the 4.5:1 contrast and 24 px target-size thresholds respectively. The 390 and 768 px layouts used the host drawer. The evidence directory contains the source and rendered audit JSON.

## Private review access

On December 1, the running Cloud instance reported only an SSH portal on port 22. No HTTP preview or callable SSH-forwarding tool was available to this thread during the check. Headless Chromium can still exercise the actual Cloud app and capture desktop and phone layouts. For an owner-account link usable from a phone, add the verified Omnigent listener port in **Edit Environment → HTTP Previews → Apply to this chat**, then link the returned authenticated URL. The existing native demo uses port 3010. Confirm the actual listener before choosing a port for the redesigned preview.
