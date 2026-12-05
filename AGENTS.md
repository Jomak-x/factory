# Factory

Factory runs approved development plans from Omnigent chats. The Python controller is in `factory/`, the native chat and board integration is in `integrations/omnigent/native/`, and the VPS runbooks are in `deploy/`.

## Development checks

Use Python 3.12 and Git. From the repository root, install `requirements-dev.txt` in a virtual environment and run the checks used by Factory CI.

```sh
.venv/bin/python -m ruff check
.venv/bin/python -m unittest discover -s tests -v
PYTHONPATH=integrations/omnigent/native/src .venv/bin/python -m unittest discover -s integrations/omnigent/native/tests -p 'test_*.py' -v
```

For Firstmate changes, use the integration checks in [the Firstmate guide](integrations/firstmate/README.md#test-locally). For verification, PR handoff, Orbit, and Factory Board changes, follow the representative end-to-end checks in [TEST.md](TEST.md).

## Upstream inventory

Update the [upstream inventory](docs/upstream-inventory.md) and [maintenance manifest](deploy/upstream/inventory.json) in the same change whenever you add, replace, update, or remove a third-party project or a skill Factory uses. Register every new `SKILL.md` and every agent bundle or profile that loads it, including Factory-authored and optional skills. Record the source, usage, pin or digest, and upgrade checks. Point to the owning lockfile for resolved dependencies.

Run `python -m deploy.upstream.upkeep check` before submitting changes to a skill, dependency manifest, or upstream pin. Use the [maintenance workflow](deploy/upstream/README.md) to test a candidate update or inspect blocked upgrades.

## Runtime and deployment

Use the demo fixture for local runs. For VPS work, follow the [deployment runbook](deploy/omnigent/README.md). Preserve the link between the approved plan revision, verified Git commit, draft PR, and required checks on its head.
