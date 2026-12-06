"""Process fixture for the Docker commands issued by FactoryLive in the Send off test."""
import json
import os
from pathlib import Path
import sys

from evidence_fixture import write_fixture_evidence


def main(log, command, *args):
    if command == "network" and args[0] == "inspect":
        print("true")
        return
    if command == "rm" and args[0] == "--force":
        return
    if command != "run":
        raise ValueError(f"Unexpected fixture command: {command}")

    mounts = [args[index + 1] for index, arg in enumerate(args) if arg == "--mount"]
    workspace = next(mount for mount in mounts if ",dst=/workspace" in mount)
    os.chdir(workspace.split("src=", 1)[1].split(",dst=", 1)[0])
    assert not Path(".git").exists()
    entry = args.index("--entrypoint")
    executable, _image, *argv = args[entry + 1:]
    if executable == sys.executable:
        assert args[args.index("--network") + 1] == "none"
        # The image normally provides /workspace on the verifier's import path.
        os.environ["PYTHONPATH"] = os.getcwd()
        os.execv(executable, [executable, *argv])

    assert executable == "goose" and argv[0] == "run"
    instruction_mount = next(mount for mount in mounts if ",dst=/factory-instructions.md," in mount)
    prompt = Path(instruction_mount.split("src=", 1)[1].split(",dst=", 1)[0]).read_text()
    if prompt.startswith("Investigate the approved task before any implementation."):
        assert workspace.endswith(",readonly")
        launch = {"role": "researcher"}
        reply = {"approach": "adapt", "summary": "Retain the existing sum and handle missing input.",
                 "paths": ["orders.py"], "sources": []}
    elif workspace.endswith(",readonly"):
        instructions = json.loads(prompt.rsplit("\n\n", 1)[1])
        assert "Independently review" in prompt
        assert all(term in prompt for term in ("AGENTS.md", "CONTRIBUTING", "PR templates", "public_summary"))
        launch = {"role": "reviewer", "candidate": instructions["candidate_sha"],
                  "orders": Path("orders.py").read_text().strip()}
        reply = {"verdict": "accept", "finding": "The missing-order case is handled."}
    else:
        instructions = json.loads(prompt.rsplit("\n\n", 1)[1])
        assert "Implement the approved task" in prompt
        repaired = any(entry.get("finding") for entry in instructions.get("feedback", []))
        expression = "sum(items or [])" if repaired else "len(items or [])"
        Path("orders.py").write_text(f"def total(items):\n    return {expression}\n")
        write_fixture_evidence(Path.cwd(), prompt)
        launch = {"role": "builder"}
        reply = {}
    with Path(log).open("a") as stream:
        print(json.dumps(launch), file=stream)
    print(json.dumps({"type": "message", "message": {"role": "assistant", "content": [
        {"type": "text", "text": json.dumps(reply)},
    ]}}))


if __name__ == "__main__":
    main(*sys.argv[1:])
