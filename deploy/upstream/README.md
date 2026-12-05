# Weekly Factory upstream maintenance

The [maintenance workflow](../../.github/workflows/factory-upstream.yml) runs Mondays at 9:17 a.m. Eastern. A manual run defaults to report-only. Use the [inventory and manifest](../../docs/upstream-inventory.md) to record every maintained skill, dependency, fork, and source pin.

The check reads the applicable upstream releases, registries, and file revisions. Repository-authored skills are covered by registration and digest checks. The manifest also identifies dependencies refreshed through their upstream lockfiles and tools installed by the operator. Providers such as Neon are observed through their public catalog. This workflow keeps model selections and subscription configuration with the operator.

The workflow can prepare compatible package and lock changes, refresh the pinned Firstmate skill and attribution, and test Omnigent tag candidates against both patches. Factory accepts the combined patch after the unit suites, installed Firstmate checks, and packaged browser smoke pass. The publishing job handles GitHub writes separately and opens or updates the one `factory/upstream-maintenance` PR for owner review. Each run reports coupled pins, major upgrades, blocked candidates, and unavailable sources.

## Enable PR publishing

For private delivery, the weekly workflow verifies the candidate with read-only permissions and uploads its patch. The VPS validates the artifact and publishes through Factory's existing GitHub login. GitHub then starts ordinary PR CI, and the private delivery workflow wakes the Inbox check when it passes. The workflow uses a GitHub OIDC identity on a Tailscale tag whose only grant is the receiver's TCP port. GitHub sends a signed event over that private link, and the Inbox checks the actual current PR revision before posting.

With private delivery disabled, use a repo-scoped GitHub App installation token or a fine-grained token for `FACTORY_UPSTREAM_PR_TOKEN` if automated PR checks need to start immediately. The default Actions token can also publish if the repository allows Actions to create pull requests. GitHub then requests workflow approval on its PRs. [GitHub token behavior](https://docs.github.com/en/actions/concepts/security/github_token#when-github_token-triggers-workflow-runs)

Set `FACTORY_CI_CLIENT_ID`, `FACTORY_CI_AUDIENCE`, and the private `FACTORY_EVENT_URL` as repository variables. Set `FACTORY_EVENT_SECRET` to match the receiver's private secret file. Dispatch **Factory private delivery** on `main` to test the signed ping before setting `FACTORY_PRIVATE_DELIVERY=true` and enabling VPS publication. Keep the Inbox as a separate user service that can be started on demand. Retire the polling timers only after the private test succeeds.

## Enroll the VPS draft relay

1. Use an owner-accessible Omnigent chat dedicated to Factory maintenance. The Factory controller must be configured for the same GitHub repo and base branch as the release reader. Set `FACTORY_UPSTREAM_SOURCE_SESSION` to that chat ID and `FACTORY_UPSTREAM_STAGE_TOKEN` to a dedicated random URL-safe secret. Save the same token in a private mode-0600 file on the VPS.
2. Save a private mode-0600 `~/.config/factory/upstream-stage.json` with the controller's HTTP loopback origin, the owned chat ID, and the absolute token file path.

   ```json
   {
     "factory_url": "http://127.0.0.1:3000",
     "source_session": "0123456789abcdef0123456789abcdef",
     "stage_token_file": "/home/ubuntu/.config/factory/upstream-stage.token"
   }
   ```

3. Install `factory-upstream-stage.service` and `factory-upstream-stage.timer` from the current verified release in the operator's user systemd directory. Enable the timer and run the service once to check its config.

   ```sh
   source_dir="$HOME/.local/share/factory-release/current/factory/deploy/upstream"
   install -m 0644 "$source_dir"/factory-upstream-stage.{service,timer} "$HOME/.config/systemd/user/"
   systemctl --user daemon-reload
   systemctl --user enable --now factory-upstream-stage.timer
   systemctl --user start factory-upstream-stage.service
   ```

The relay fetches a bounded GitHub artifact through the existing read-only release reader and verifies its checksum, workflow, repository, and scan commit. The publisher and relay compare that commit to main. Unrelated commits may land while checks run. An update whose pins or patches changed needs a fresh scan. The relay saves plans against current main with one draft per blocked component and target. Open the maintenance chat and use **Send off** on the draft you want Factory to implement.

## Repair an Omnigent overlay conflict

The **Factory weekly upgrade repairs** Automation runs on the VPS when the weekly scan reports an Omnigent overlay application failure on the current `main`. It gets a clean Factory checkout and local copies of the two exact upstream revisions. The agent can repair the two Factory overlay files and run their preflight. The dispatcher validates the proposal, sends it to the fixed repair input branch, and requests the full weekly GitHub checks. The weekly publisher adds the repair to the same PR only after those checks pass. The Automation publishes no GitHub reviews and performs no merges.

Set the native Automation to use Codex on the connected VPS with **Ask for approval**, a new session per run, and the absolute workspace `~/.local/share/factory-upstream-repair/work`. Keep its schedule paused so the dispatcher can use **Run now** only when a verified scan finds work. Have the prompt read `repair-request.json`, edit only `factory/integrations/omnigent/native/upstream.patch` and `chat-ui.patch`, use `factory/integrations/omnigent/native/check_upgrade.py` against `upstream.git`, and write the request's `key` to `repair-ready.txt` after preflight passes. Keep all GitHub authentication in the dispatcher. Add the task ID and ISO timestamp of enrollment to private `~/.config/factory/upstream-repair.json` as `task_id` and `enabled_since`. The VPS can publish the independently verified upgrades when a repair takes too long or fails the packaged checks.

## Run locally

```sh
python -m deploy.upstream.upkeep check
python -m deploy.upstream.upkeep scan --report-only --report /tmp/factory-upstream-report.json
python -m deploy.upstream.publish summary /tmp/factory-upstream-report.json
```
