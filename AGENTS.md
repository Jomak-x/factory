# Factory

Factory runs approved development plans from Omnigent chats. The Python controller is in `factory/`, the native chat and board integration is in `integrations/omnigent/native/`, and the VPS runbooks are in `deploy/`.

## Development checks

Use Python 3.12 and Git. From the repository root, install `requirements-dev.txt` in a virtual environment and run the checks used by Factory CI.

```sh
.venv/bin/python -m unittest discover -s tests -v
PYTHONPATH=integrations/omnigent/native/src .venv/bin/python -m unittest discover -s integrations/omnigent/native/tests -p 'test_*.py' -v
```

For Firstmate changes, use the integration checks in [the Firstmate guide](integrations/firstmate/README.md#test-locally). For browser checks, use the fixture workflow in [the README](README.md#checks).

## Runtime and deployment

Use the demo fixture for local runs. For VPS work, follow the [deployment runbook](deploy/omnigent/README.md). Preserve the link between the approved plan revision, verified Git commit, draft PR, and required checks on its head.
