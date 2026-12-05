# Factory observability

Use **Health** in the Omnigent board to see stage durations, recent worker activity, queue counts, and verification outcomes. Open a run to see its plan revision, approved skill profile, base and candidate SHAs, individual check receipts, source and builder chats, and PR status. A review may take several rounds. Each candidate keeps its own receipts.

The private API exposes the same aggregate snapshot at `GET /api/metrics`. Timings use the most recent 10,000 stage samples. Verification totals count receipts, including failed candidates. GitHub CI and the independent verifier remain separate evidence sources.

## Export stage spans to MLflow

Install `requirements-observability.txt` in the Python environment that runs Factory. The native Omnigent service uses `~/omnigent/.venv/bin/python`. Standalone Factory uses `~/.local/share/factory/venv/bin/python`. Factory sends traces over standard OTLP HTTP and can also send spans to an OpenTelemetry Collector.

The optional tracking service runs separately on the same VPS. It listens on `127.0.0.1:3101`, and its SQLite database and artifacts live in `factory-mlflow` under the user systemd state directory, normally `~/.local/state`. Keep the service on loopback and use the Factory Health view from Omnigent. Enable user lingering for automatic startup when the VPS boots without a signed-in user. [User service and lingering](../deploy/omnigent/README.md#keep-auto-running-overnight)

```sh
umask 077
# For native Omnigent. Use the standalone Python path above if applicable.
"$HOME/omnigent/.venv/bin/python" -m pip install -r requirements-observability.txt
mlflow_venv="$HOME/.local/share/factory/mlflow-venv"
mkdir -p "$HOME/.config/systemd/user"
python3.12 -m venv "$mlflow_venv"
"$mlflow_venv/bin/python" -m pip install mlflow==3.18.0
"$mlflow_venv/bin/python" -m pip check
install -m 0644 deploy/factory-mlflow.service "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now factory-mlflow.service
curl --fail --silent --show-error --noproxy '*' --max-time 2 \
  --retry 15 --retry-delay 1 --retry-connrefused http://127.0.0.1:3101/health
```

Create or look up an experiment from the VPS, then use the printed ID in the Factory controller environment.

```sh
MLFLOW_DISABLE_TELEMETRY=true MLFLOW_DISABLE_AGENT_HINT=1 "$mlflow_venv/bin/python" - <<'PY'
from mlflow import MlflowClient

client = MlflowClient(tracking_uri="http://127.0.0.1:3101")
experiment = client.get_experiment_by_name("Factory")
print(experiment.experiment_id if experiment else client.create_experiment("Factory"))
PY
```

Add these values to `~/.config/factory/controller.env`. Restart `factory.service` to apply them. MLflow export is best effort and Factory's SQLite and Git records remain available if the service is stopped.

```sh
OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://127.0.0.1:3101/v1/traces
OTEL_EXPORTER_OTLP_TRACES_HEADERS=x-mlflow-experiment-id=YOUR_EXPERIMENT_ID
```

Find `factory.stage` and `factory.replay` spans. Join them to Factory by `factory.run.id` and `factory.project.id`. An approved chat run includes the source session ID, plan revision, and digest of the pinned checks and skill profile. A completed build or publish stage includes the observed candidate SHA. Publication includes the draft number and exact head SHA. The spans carry the stage, attempt, review round, and outcome.

Model stages include the named route when selected. A provider-reported count appears as `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, or `factory.model.usage.total_tokens` when available. An omitted value is unknown. The exporter allows only identified metadata and token counts. Keep the MLflow experiment private like the Factory records.

The original chat shows the reported counters accumulated across the run's completed model turns. The account panel shows provider-reported quota windows separately. A controller planning request has its own `factory.planning` span and carries the repository, base commit, selected skill profile digest, model route and available token counts. A planning suggestion has no approved run yet.

### Back up MLflow

Stop MLflow while archiving the complete state directory. Use the state root from the user service. When the user manager sets `XDG_STATE_HOME`, use that same state root in the backup command. Store the archive with the same access restrictions as Factory traces. The Factory controller can keep running during this backup.

```sh
umask 077
mlflow_state_root="${XDG_STATE_HOME:-$HOME/.local/state}"
systemctl --user stop factory-mlflow.service
tar -C "$mlflow_state_root" -czf "$HOME/factory-mlflow-$(date -u +%Y%m%dT%H%M%SZ).tar.gz" factory-mlflow
systemctl --user start factory-mlflow.service
```

Restore the directory to the same persistent path while MLflow is stopped. Keep the directory owned by the deployment user with mode `0700`. After restarting MLflow, recheck `/health` and confirm the original experiment ID.

## Compare improvements

Use **Replay candidates** on a settled run with multiple independently checked commits. Factory compares an earlier failing candidate, when one was recorded, and the final retained candidate. It checks that the verifier still returns the same cases. A separate checkout of the pinned base reruns checks recorded as green on that base. Its result appears as **Clean control** beside the comparison, and the stored replay links the run, exact commits, and plan revision.

**Draft improvement plan** opens an approval-required plan. A comparison that gains passing checks, retains the prior passes, and has a passing control proposes a regression fixture. Missing or failed controls, regressions, or no newly passing checks lead to an investigation. Applying changes to a skill requires an updated operator-approved digest. Existing approved runs pause if their profile changes.

Run `python3 -m unittest discover -s tests -p 'test_replay_telemetry.py' -v` from the Factory root to check replay, migration of existing records, and trace fields. In an MLflow experiment, the comparison's `factory.replay.id` joins it to the stored Factory replay. Git and SQLite continue to hold the traceable work even when export is disabled.

In a VPS fixture using the real Codex AppServer and a simulated provider and forge, MLflow 3.18.0 persisted nine workflow stages, one planning trace, and one replay trace. The original chat and four completed model stages agreed on 200 reported input tokens, 50 output tokens, and 250 total. The separate planning trace reported 50. The pre-inference quota pause carried no token count. Replay kept the failed and repaired commits, passed the pinned-base control, and left the improvement plan awaiting approval. The trace set survived a tracking server restart.

[OpenTelemetry OTLP](https://opentelemetry.io/docs/specs/otlp/) · [MLflow tracking server](https://mlflow.org/docs/latest/self-hosting/architecture/tracking-server/) · [Harbor independent verification](https://github.com/laude-institute/harbor/blob/main/docs-mintlify/tasks/separate-verifier.mdx)

## Learn from feedback

Open **Learning** in an Orbit chat and write a short correction. To include review evidence, enter a pull request number from the configured repository and choose a comment or submitted review. Factory shows findings for the current head by default. Turn on **Include feedback from earlier commits** to view older findings labeled with the exact reviewed commit. Factory checks the selected review text again when you stage a draft or save a lesson. GitHub reviews and inline comments appear with links to the original. A CodeRabbit check status alone supplies no review evidence. [GitHub reviews](https://docs.github.com/en/rest/pulls/reviews#list-reviews-for-a-pull-request) · [CodeRabbit review status](https://docs.coderabbit.ai/pr-reviews/status-check)

- For a code fix or regression check, enter the paths workers may edit and stage a follow-up. You can also describe the correction and its edit paths to Orbit in the chat. Review and approve the draft through the usual Sendoff controls. The follow-up starts from the configured base. Findings specific to an unmerged PR can still be saved as lessons or addressed in the original PR. Factory runs the approved checks against the resulting candidate before it can publish a draft PR.
- For a procedure future builders and reviewers should follow, name the lesson and save it. Choose the lesson in **Factory Board → Policies** for the applicable project or globally. New approvals pin the selected version. Use the skill editor to revise a lesson or select an earlier version.

Factory stores lesson instructions in its private skill catalog. A follow-up note can appear in the published PR description. Both paths record a reference to the selected evidence, and the imported review prose stays in the evidence view. This follows Hermes's approach of keeping reusable procedures in versioned skills. Use **Replay candidates** when you have earlier and later candidates and want to measure whether a change fixed the regression. [Hermes skills](https://hermes-agent.nousresearch.com/docs/user-guide/features/skills) · [Hermes curator](https://hermes-agent.nousresearch.com/docs/user-guide/features/curator)
