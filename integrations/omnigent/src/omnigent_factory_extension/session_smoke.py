"""Run one explicit, read-only turn on a configured Omnigent runner."""
import argparse
import asyncio
import contextlib
import os
from pathlib import PurePosixPath
from urllib.parse import urlsplit

SMOKE_TEXT = "Reply with only FACTORY_SESSION_READY. Do not run tools or change files."
TERMINAL = {"response.completed", "response.failed", "response.incomplete", "response.cancelled"}


async def smoke(client, args, *, show=print) -> str:
    # The send is deliberately never retried. SDK creation can time out after
    # the server accepted a launch. An operator resolves uncertain outcomes.
    async with asyncio.timeout(args.timeout):
        session = await client.sessions.create_from_agent_id(
            args.agent_id, title="Factory integration smoke",
            host_id=args.host_id, workspace=args.workspace,
        )
    show(f"Session ID {session.id}")
    async with contextlib.aclosing(client.sessions.stream(session.id)) as stream:
        try:
            async with asyncio.timeout(args.timeout):
                first = await anext(stream, None)
                if first is None:
                    raise RuntimeError("Omnigent closed the subscription before dispatch.")
                await client.sessions.post_event(session.id, {
                    "type": "message",
                    "data": {"role": "user", "content": [{"type": "input_text", "text": SMOKE_TEXT}]},
                })
                async for event in stream:
                    if event.type == "response.completed":
                        output = [
                            block.get("text", "")
                            for item in event.response.output if item.get("type") == "message"
                            for block in item.get("content", [])
                            if block.get("type") == "output_text"
                        ]
                        if "".join(output).strip() != "FACTORY_SESSION_READY":
                            raise RuntimeError("The completed turn did not return the expected response.")
                        return session.id
                    if event.type in TERMINAL or (
                        event.type == "session.status" and event.status == "failed"
                    ):
                        raise RuntimeError(f"Omnigent reported {event.type}.")
                raise RuntimeError("Omnigent closed the subscription before confirming completion.")
        except (TimeoutError, asyncio.CancelledError):
            with contextlib.suppress(Exception):
                async with asyncio.timeout(8):
                    await client.sessions.interrupt(session.id)
            raise


async def _run(args) -> None:
    from omnigent_client import OmnigentClient

    token = os.environ.get("OMNIGENT_TOKEN", "")
    url = os.environ.get("OMNIGENT_URL", "")
    parts = urlsplit(url)
    if not (
        parts.hostname and not (parts.username or parts.password or parts.query or parts.fragment)
        and (parts.scheme == "https" or (
            parts.scheme == "http" and parts.hostname in {"127.0.0.1", "::1", "localhost"}
        ))
    ):
        raise SystemExit("Set OMNIGENT_URL to the operator-approved HTTPS server.")
    headers = {"Authorization": f"Bearer {token}"} if token else None
    async with OmnigentClient(url, headers=headers) as client:
        session_id = await smoke(client, args)
    print(f"Omnigent confirmed a completed turn for {session_id}.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent-id", required=True, help="Registered read-only agent")
    parser.add_argument("--host-id", required=True, help="Connected operator-approved host")
    parser.add_argument("--workspace", required=True, help="Absolute path to a disposable workspace on the host")
    parser.add_argument("--timeout", default=45, type=int)
    args = parser.parse_args()
    workspace = PurePosixPath(args.workspace)
    if not workspace.is_absolute() or workspace == PurePosixPath("/") or ".." in workspace.parts:
        parser.error("--workspace must be an absolute disposable workspace path")
    if not 1 <= args.timeout <= 300:
        parser.error("--timeout must be from 1 to 300 seconds")
    try:
        asyncio.run(_run(args))
    except Exception as error:
        # Avoid echoing an upstream response body. It can contain sensitive
        # server metadata. The printed session ID supports operator diagnosis.
        raise SystemExit(f"Smoke did not confirm completion ({type(error).__name__}).") from None


if __name__ == "__main__":
    main()
