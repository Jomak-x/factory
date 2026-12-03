# Send off model routing

A managed split Codex deployment can pin a planner, builder, reviewer, and repair model to included ChatGPT subscription routes. The planner selection applies to Factory's **Suggest** action. The interactive Omnigent chat keeps its own agent configuration.

Configure two trusted settings before enabling routing. Each model name below is a placeholder. Choose exact model IDs visible to the approved ChatGPT account, and choose the more capable repair model yourself.

1. In the Omnigent `factorycodex.subscriptions` entry for each selected route, set `model` to its normal default and add the other permitted model IDs to `allowed_models`. The trusted provider accepts the configured default and the explicit list. A single registered split agent and one credential directory can serve all roles.
2. In the controller’s existing `accounts` object, add the following `send_off_routing` entry. Each route must already have a registered agent, a pinned broker image, workspace and user, and disabled overage.

```json
{
  "send_off_routing": {
    "planner":  {"route": "codex", "model": "approved-planning-model"},
    "builder":  {"route": "codex", "model": "approved-building-model"},
    "reviewer": {"route": "codex", "model": "approved-review-model"},
    "repair":   {"route": "codex", "model": "approved-repair-model"}
  }
}
```

Update the controller, native panel, Omnigent provider extension and pinned split broker worker image together. Omitting `send_off_routing` preserves the existing account selection for newly staged work. Enabling, changing or disabling the policy requires saving a fresh draft revision for pending work. Already-sent work with a changed approval requires a new plan. The approval records the role map, subscription bindings, provider endpoint, quota threshold and selected skill profile digest. Only the route/model names and approval hash appear in public routing receipts.

With that policy enabled, an operator can add a builder choice to a Factory profile. Select the profile in the chat plan editor and save the revision to see the resolved route and model at approval. The three other roles inherit the deployment settings.

```json
{
  "profiles": {
    "alternate": {
      "title": "Alternate subscription",
      "builder": {"route": "codex-alternate", "model": "approved-alternate-model"}
    }
  }
}
```

Register the alternate included broker route and allow its model in the split provider before using the profile. Changing the selection or its broker binding invalidates receipts that used it. Quota recovery stays on the account and model recorded in the plan. Route aliases for the same pinned workspace and user share one broker lease.

The approval screen shows all four choices. Before each model session, Factory checks the pinned account’s authorization and reported included-use limits. The provider checks the model allowlist and writes an isolated job config with OpenAI and ChatGPT sign-in. The broker checks the actual user, workspace and included allowance, looks up the exact visible model in the account’s Codex catalog, and requires the thread to confirm that model and the OpenAI provider before sending the task. Low quota or unknown usage pauses the run. Resume uses the same account and model. A missing model or incompatible worker stops dispatch for operator attention.

A challenged candidate may receive **one repair round per task**, within its existing review and time budgets. For a failing check, the reviewer reruns the same command on a fresh checkout of the exact candidate. A matching check and failure exit code qualify for repair. A failed replication pauses the run. A reviewer challenge on passing checks can also request repair. The selection survives checkpoints, controller restarts and retries. A second challenge after the repair round needs the operator. Separate tasks each have their own limit.

When required GitHub checks are enabled, one failed run on the pinned draft can authorize the normal builder to repair it within the approved round budget. Before dispatch Factory reads the approved check again. If a second, distinct check-run ID from the same approved GitHub App has also failed on the same commit and base, the controller may allocate the one repair-model round. It records both check-run IDs and reconfirms the receipt before starting the model. A stale, incomplete, pending or superseded receipt withholds dispatch. CI repairs use the failed draft’s check evidence and the project’s selected local verifier. A changed local verifier or routing policy stops the work for fresh approval. Earlier reviewer comments from other attempts cannot authorize a CI escalation.

When a newer CI observation supersedes a repair before builder admission, Factory returns the reserved round and waits for current CI. Once the controller records admission, the round remains assigned to that repair across restarts. A confirmed account checkpoint or answered worker question can continue it. An interrupted controller with no confirmed worker outcome requires an operator-approved follow-up.

The run records the role, route, model, attempt and round for each admitted dispatch. Worker and reviewer sessions and provider-reported usage remain accessible from the run. Runtime model availability and comparative quality require validation with the operator’s actual subscription.
