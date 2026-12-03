"""One-shot ACP stdio tunnel to the isolated Factory Codex account broker."""

import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import time

from .split_executor import (
    JOB_MARKER,
    SplitExecutorError,
    _job_bytes,
    _prepare_directory,
    _private_dir,
    _relay,
    _terminate,
    _verify_marker,
    _write_once,
)

ACP_DIRECTORY = "acp"
SOCKET_NAME = "acp.sock"
BROKER_CLAIM = "acp-broker.claimed"
STARTUP_SECONDS = 120
ACP_COMMAND = (sys.executable, "-m", "omnigent_factory_extension.codex_split_acp")


def _socket_path(directory: Path) -> Path:
    path = directory / SOCKET_NAME
    if len(os.fsencode(path)) > 107:
        raise SplitExecutorError("The Factory ACP socket path exceeds the Linux Unix-socket limit")
    return path


def prepare_tunnel(job: Path) -> Path:
    """Prepare a private socket directory without account or repository files."""
    job = _private_dir(job)
    _socket_path(job / ACP_DIRECTORY)
    return _prepare_directory(job, ACP_DIRECTORY)


@contextmanager
def connect_to_broker(directory: Path, job_id: str, *, timeout: float = STARTUP_SECONDS):
    """Connect to the job's single-use socket without writing the shared mount."""
    attestation = _job_bytes(job_id)
    directory = _private_dir(directory)
    _verify_marker(directory, JOB_MARKER, attestation)
    path = _socket_path(directory)

    with socket.socket(socket.AF_UNIX) as connection:
        deadline = time.monotonic() + timeout
        while True:
            try:
                info = path.lstat()
                if not stat.S_ISSOCK(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.geteuid():
                    raise SplitExecutorError("The Factory ACP socket is not a private job socket")
                connection.connect(str(path))
                break
            except (FileNotFoundError, ConnectionRefusedError):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SplitExecutorError("The Factory ACP broker did not accept a connection") from None
                time.sleep(min(0.05, remaining))
        yield connection


def serve(directory: Path, job_id: str, *, timeout: float = STARTUP_SECONDS) -> None:
    """Accept one client, hide the socket, and run the fixed trusted ACP agent."""
    attestation = _job_bytes(job_id)
    directory = _private_dir(directory)
    _verify_marker(directory, JOB_MARKER, attestation)
    _write_once(directory / BROKER_CLAIM, attestation)
    path = _socket_path(directory)

    with socket.socket(socket.AF_UNIX) as listener:
        listener.settimeout(timeout)
        listener.bind(str(path))
        try:
            path.chmod(0o600)
            listener.listen(1)
            connection, _ = listener.accept()
        finally:
            listener.close()
            path.unlink(missing_ok=True)

    with connection, subprocess.Popen(
        ACP_COMMAND, env={"PATH": os.defpath, "LANG": "C.UTF-8"},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        bufsize=0, start_new_session=True,
    ) as child:
        try:
            _relay({connection.fileno(): child.stdin.fileno(),
                    child.stdout.fileno(): connection.fileno()})
        finally:
            _terminate(child)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("serve", "connect"))
    parser.add_argument("--directory", required=True, type=Path)
    parser.add_argument("--job-id", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.action == "serve":
            serve(args.directory, args.job_id)
        else:
            with connect_to_broker(args.directory, args.job_id) as connection:
                _relay({sys.stdin.fileno(): connection.fileno(),
                        connection.fileno(): sys.stdout.fileno()})
    except (OSError, ValueError, SplitExecutorError) as error:
        parser.exit(1, f"Factory ACP tunnel: {error}\n")


if __name__ == "__main__":
    main()
