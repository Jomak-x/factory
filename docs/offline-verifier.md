# Offline verifier guide

1. **Prepare the verifier image.** Build and preload an operator-approved image pinned by digest. Bake in the trusted check scripts and all dependencies. Configure each check’s command in the operator-owned configuration and keep its scripts outside the candidate snapshot. For every check and every rerun, create fresh snapshots from both exact pinned commits: the approved base and the candidate under review. Run the check separately against each new snapshot with networking disabled. Do not reuse a prior snapshot or give the verifier provider keys or GitHub access.

2. **Scope checks and prove regressions when required.** Use `task_keys` to select the tasks a check applies to. For a regression check, set `base_failure_contains` to a distinctive marker emitted by the expected failure. Confirm that the check exits nonzero with that marker on the approved base and passes on the candidate.

3. **Verify file scope from both snapshots.** Independently compare the approved main and candidate snapshots by path. Require every existing file to retain its exact Git blob and executable mode. Reject any missing path, content or mode change, or addition other than `docs/offline-verifier.md`. Check the added guide’s content as well. The verifier has no repository history mounted, so use the trusted snapshot comparison as scope evidence.

4. **Review the evidence for the exact candidate.** Match the check receipts to the approved base and candidate commits recorded by the controller. The reviewer can use the independently reproduced comparison of both snapshots to establish file scope. Rerun verification when the base or candidate changes and use the resulting receipts for review.

Require the GitHub Actions `Factory acceptance (head)` check to be green on exactly the verified draft commit SHA. A green result for the base or a generated merge commit does not satisfy this gate.
