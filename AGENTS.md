# Factory

Factory runs approved development plans from Omnigent chats. The Python controller is in `factory/`, the native chat and board integration is in `integrations/omnigent/native/`, and the VPS runbooks are in `deploy/`.

## Development checks

Use Python 3.12 and Git. From the repository root, install `requirements-dev.txt` in a virtual environment and run the checks used by Factory CI.

```sh
.venv/bin/python -m unittest discover -s tests -v
PYTHONPATH=integrations/omnigent/native/src .venv/bin/python -m unittest discover -s integrations/omnigent/native/tests -p 'test_*.py' -v
```

For Firstmate changes, use the integration checks in [the Firstmate guide](integrations/firstmate/README.md#test-locally). For browser checks, use the fixture workflow in [the README](README.md#checks).

## Upstream inventory

Update the [upstream inventory](docs/upstream-inventory.md) in the same change whenever you add, replace, update, or remove a third-party project Factory uses. This includes forks, patched upstreams, copied code or skills, packages, tools, and container images, including optional integrations. Record the upstream source, what Factory uses it for, where its version or revision is controlled, and how to verify an upgrade. Point to the owning lockfile for dependencies it resolves.

## Runtime and deployment

Use the demo fixture for local runs. For VPS work, follow the [deployment runbook](deploy/omnigent/README.md). Preserve the link between the approved plan revision, verified Git commit, draft PR, and required checks on its head.
