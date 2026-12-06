# Deploy Factory from reviewed GitHub main

Keep one stack and one selected release on the VPS. The existing acceptance job still tests the exact push commit and the PR merge commit. After acceptance passes for a push to `main`, CI builds a release with Factory's source, its pinned Omnigent overlay, compiled UI, SDKs, extension wheels and offline dependencies. CI reinstalls the packed release and checks the installed native PR panel with Chromium before uploading the artifact.

The VPS checks the current GitHub main SHA and its successful push workflow, then verifies the GitHub artifact digest before staging the release. A release includes a manifest with the Factory SHA, upstream Omnigent SHA and patched tree. The production model route, worker and verifier image IDs, secrets and accounts stay in the operator configuration. Changing `omnigent.ref` requires matching overlays and another accepted main build. [GitHub Actions artifact metadata](https://docs.github.com/en/rest/actions/artifacts)

The timer uses a private GitHub CLI configuration with read access to the selected repo and its Actions artifacts. The publisher login is a separate credential. GitHub-hosted CI uses repository read permissions and never receives VPS credentials. [Fine-grained permissions for artifact reads](https://docs.github.com/en/rest/actions/artifacts#list-workflow-run-artifacts)

## Enroll a stack

Use Linux x86-64, CPython 3.12, and a persistent systemd user manager. The artifact contains its installer wheel for an offline virtual environment setup. Build and verify a releasable commit on main before enrolling a running stack.

1. Use the [config example](config.example.json) to create a mode-0600 `~/.config/factory/main-release.json`. Create the release root and GitHub CLI configuration directories with mode 0700. Set the exact repository ID, units, loopback health URLs and existing data directories. Include every service that loads the current release in `units`, including the Neon Send off gateway when configured. Include every mutable state directory required for a matched rollback. Use paths outside the release root.
2. Install the reviewed `main_release.py` in the release root. Stage the current main with the command below. It fetches, verifies and installs the complete runtime into `releases/<Factory SHA>` without restarting the running stack. Test that runtime in an isolated staging stack first.
3. For a running deployment, record the exact current code and packages, cleanly stop and back up both existing databases, then enroll the service launcher during a maintenance window on the same origins, Docker runtime and data paths. Preserve a runnable copy of its prior launcher and its matched backups for the first cutover. Later updates keep the previous release pointer and snapshot automatically.
4. Point the canonical service launcher at `current/factory` and `current/venv` under the release root. For the documented default 3000/3010 units, install `factory-controller.conf`, `omnigent-server.conf` and `omnigent-relay.conf` as `90-main-release.conf` drop-ins for `factory.service`, `factory-omnigent.service` and `factory-omnigent-relay.service`. For an existing single combined unit or different ports, preserve its specific environment files, runtime, user and listener addresses, and make the same source and interpreter substitutions in its operator-owned launcher.
5. Run `update` without `--prepare-only` after verifying the unit config. Check both health URLs and connect from the existing interactive host. Then install the timer and service in `~/.config/systemd/user/` and enable the timer. The installer, login, and promotion are VPS operations.

```sh
python3.12 "$HOME/.local/share/factory-release/main_release.py" \
  update --config "$HOME/.config/factory/main-release.json" --prepare-only
systemctl --user daemon-reload
systemctl --user enable --now factory-main-release.timer
```

The timer waits for a successful build and rechecks main before switching. It also waits for active work to settle. A failed health check stops the candidate, restores the stopped snapshot at the same state paths and starts the previous runtime. The attempted migration is retained alongside the data. An interrupted promotion leaves `promotion.json` and blocks further updates. Inspect its candidate, previous and backup paths with the stack stopped before resuming. The updater keeps releases and snapshots for manual retention after verification.

Restore the runtime with its matching stopped snapshot when downgrading. For a manual downgrade that must reuse the current database, first exit Mayhem in every active Orbit chat and let admitted work settle or stop it. Confirm there are no active, paused, or queued Mayhem projects before starting a release that predates Mayhem. Keep execution disabled on the older controller until any remaining work is reconciled.

Finish editing and copy out any work you need before releasing a saved private checkout, including after the published PR merges. An open private repair checkout blocks promotion and automatic rollback even when repository path reservations are disabled. Releasing access finishes that handback and keeps the checkout on disk.

Before enabling private CI repair workspaces on an enrolled stack, update the standalone `main_release.py` in the release root. The updater waits for owners to release editing access to private repairs before taking the stopped snapshot. The packaged controller also defers new private handbacks while the release root contains `promotion.json`, including during the first health check under an older updater. An owner who still holds a checkout can reopen or release it. If a candidate grants a private repair workspace and then fails its health check, the updater keeps the stack stopped with its candidate data, matched backup and `promotion.json` intact. Preserve the checkout and reconcile its claim with the owning operator before restoring the previous runtime and its matching snapshot.

For a manual downgrade that reuses the current ledger, stop editing and release every private repair workspace from the current controller first. An older controller can discard its edit reservation at startup, even for a paused or merged run. Preserve any edits needed for a follow-up.

Restore the matching pre-upgrade snapshot when downgrading to a release that predates Neon checkpoint recovery. The older controller cannot enforce included-only reviewer selections stored in the newer ledger.
