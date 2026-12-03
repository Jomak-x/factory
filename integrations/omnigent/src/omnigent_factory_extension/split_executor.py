"""One-shot Unix transport for a disposable, credential-free Codex exec-server.

The worker mount contains only its transport directory. The trusted client
claim lives in a separate directory that must never be mounted in the worker.
The controller still fences the whole disposable host before accepting output.
"""
import argparse
from base64 import b64encode
from contextlib import contextmanager, suppress
import json
import os
from pathlib import Path
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time

from .worker_control import HOST_ID

EXEC_DIRECTORY = "exec"
CLAIM_DIRECTORY = "account"
JOB_MARKER = "job-id"
SOCKET_NAME = "executor.sock"
CLIENT_CLAIM = "exec-client.claimed"
WORKER_CLAIM = "exec-worker.claimed"
FIXTURE_MARKER = "exec-fixture"
MAX_BUFFER = 1_048_576
DEFAULT_STARTUP_SECONDS = 45


class SplitExecutorError(RuntimeError):
    """The disposable executor transport rejected a job or disconnected."""


def _validate_job_id(job_id):
    if not isinstance(job_id, str) or not HOST_ID.fullmatch(job_id):
        raise SplitExecutorError("Invalid split Codex job ID")


def _private_dir(path):
    path = Path(path).absolute()
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077
            or info.st_uid != os.geteuid() or path.resolve(strict=True) != path):
        raise SplitExecutorError("Split Codex requires a private, owner-controlled directory")
    return path


def _socket_path(directory):
    path = directory / SOCKET_NAME
    if len(os.fsencode(path)) > 107:
        raise SplitExecutorError("Split Codex socket path exceeds the Linux Unix-socket limit")
    return path


def _write_once(path, value):
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError as error:
        raise SplitExecutorError("This split Codex job has already been claimed") from error
    with os.fdopen(descriptor, "wb") as marker:
        marker.write(value)


def _verify_marker(directory, name, expected):
    descriptor = os.open(directory / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as marker:
        info = os.fstat(marker.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
                or info.st_uid != os.geteuid() or marker.read(len(expected) + 1) != expected):
            raise SplitExecutorError("Split Codex job attestation does not match")


def _job_bytes(job_id):
    _validate_job_id(job_id)
    return (job_id + "\n").encode("ascii")


def _prepare_directory(job, name):
    job = _private_dir(job)
    job_id = _job_bytes(job.name)
    directory = job / name
    with suppress(FileExistsError):
        directory.mkdir(mode=0o700)
    directory = _private_dir(directory)
    _write_once(directory / JOB_MARKER, job_id)
    return directory


def prepare_claim_directory(job):
    """Create or attest the fresh private account mount for this job."""
    return _prepare_directory(job, CLAIM_DIRECTORY)


def prepare_bridge(job, *, fixture=False):
    """Prepare the new executor bind source without exposing the account mount."""
    job = _private_dir(job)
    _socket_path(job / EXEC_DIRECTORY)
    directory = _prepare_directory(job, EXEC_DIRECTORY)
    if fixture:
        claims = prepare_claim_directory(job)
        _write_once(claims / FIXTURE_MARKER, _job_bytes(job.name))
    return directory


@contextmanager
def connect_job(directory, claim_directory, job_id, *, timeout=DEFAULT_STARTUP_SECONDS):
    """Claim the one trusted client and connect only to its fixed Unix socket."""
    attestation = _job_bytes(job_id)
    directory = _private_dir(directory)
    claim_directory = _private_dir(claim_directory)
    if directory.is_relative_to(claim_directory) or claim_directory.is_relative_to(directory):
        raise SplitExecutorError("Keep the trusted claim directory outside the executor mount")
    _verify_marker(directory, JOB_MARKER, attestation)
    _verify_marker(claim_directory, JOB_MARKER, attestation)
    path = _socket_path(directory)
    _write_once(claim_directory / CLIENT_CLAIM, attestation)

    with socket.socket(socket.AF_UNIX) as connection:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SplitExecutorError("Split Codex job did not open its executor socket")
            connection.settimeout(remaining)
            try:
                info = path.lstat()
                if not stat.S_ISSOCK(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.geteuid():
                    raise SplitExecutorError("Split Codex socket is not a private job socket")
                connection.connect(str(path))
                connection.settimeout(None)
                break
            except (FileNotFoundError, ConnectionRefusedError, TimeoutError):
                time.sleep(min(0.05, remaining))
        yield connection


def _relay(routes):
    """Transfer both directions with bounded queues for slow peers."""
    buffers = {target: bytearray() for target in routes.values()}
    for descriptor in set(routes) | set(buffers):
        os.set_blocking(descriptor, False)
    closing = False
    while not closing or any(buffers.values()):
        readers = [] if closing else [
            source for source, target in routes.items() if len(buffers[target]) < MAX_BUFFER
        ]
        writes = [descriptor for descriptor, queue in buffers.items() if queue]
        ready, writable, _ = select.select(readers, writes, [])
        for source in ready:
            queue = buffers[routes[source]]
            try:
                block = os.read(source, min(65_536, MAX_BUFFER - len(queue)))
            except BlockingIOError:
                continue
            if not block:
                closing = True
                continue
            queue.extend(block)
        for target in writable:
            queue = buffers[target]
            try:
                del queue[:os.write(target, queue)]
            except BlockingIOError:
                continue
            except BrokenPipeError:
                return


def _terminate(child):
    if child.poll() is None:
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGTERM)
    try:
        child.wait(timeout=2)
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        child.wait()


def serve(directory, job_id, *, workspace=Path("/workspace"), codex=None,
          timeout=DEFAULT_STARTUP_SECONDS):
    """Serve exactly one connection from inside the disposable worker."""
    attestation = _job_bytes(job_id)
    directory = _private_dir(directory)
    path = _socket_path(directory)
    _verify_marker(directory, JOB_MARKER, attestation)
    _write_once(directory / WORKER_CLAIM, attestation)
    program = codex or shutil.which("codex")
    if not program or not Path(program).is_absolute():
        raise SplitExecutorError("The disposable worker has no installed Codex CLI")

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

        with connection:
            with subprocess.Popen(
                [program, "exec-server", "--listen", "stdio"], cwd=workspace,
                env={"PATH": os.environ.get("PATH", os.defpath), "LANG": "C.UTF-8"},
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0, start_new_session=True,
            ) as child:
                try:
                    _relay({connection.fileno(): child.stdin.fileno(),
                            child.stdout.fileno(): connection.fileno()})
                finally:
                    _terminate(child)


def probe(directory, claim_directory, job_id, *, timeout=DEFAULT_STARTUP_SECONDS):
    """Round-trip a synthetic file through the official exec-server protocol."""
    claim_directory = _private_dir(claim_directory)
    _verify_marker(claim_directory, FIXTURE_MARKER, _job_bytes(job_id))
    marker = f"file:///workspace/.factory-exec-probe-{job_id}"
    data = b64encode(b"Factory credential-free executor probe\n").decode("ascii")
    with connect_job(directory, claim_directory, job_id, timeout=timeout) as connection:
        connection.settimeout(10)
        with connection.makefile("rwb") as stream:
            def send(message):
                stream.write(json.dumps(message).encode() + b"\n")
                stream.flush()

            def request(number, method, params):
                send({"id": number, "method": method, "params": params})
                while True:
                    raw = stream.readline(MAX_BUFFER + 1)
                    if not raw or len(raw) > MAX_BUFFER:
                        raise SplitExecutorError("Split Codex executor did not return a bounded probe reply")
                    response = json.loads(raw)
                    if response.get("id") == number:
                        if "error" in response or not isinstance(response.get("result"), dict):
                            raise SplitExecutorError(f"Split Codex executor probe rejected {method}")
                        return response["result"]

            request(1, "initialize", {"clientName": "factory-split-probe"})
            send({"method": "initialized"})
            request(2, "fs/writeFile", {"path": marker, "dataBase64": data, "followSymlinks": False})
            try:
                if request(3, "fs/readFile", {"path": marker, "followSymlinks": False}).get("dataBase64") != data:
                    raise SplitExecutorError("Split Codex executor changed its synthetic probe contents")
            finally:
                request(4, "fs/remove", {
                    "path": marker, "recursive": False, "force": False, "followSymlinks": False,
                })
    return {"job_id": job_id, "official_exec_server": True, "fixture_write_read_remove": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    worker = actions.add_parser("serve")
    worker.add_argument("--directory", required=True, type=Path)
    worker.add_argument("--job-id", required=True)
    for action in ("connect", "probe"):
        client = actions.add_parser(action)
        client.add_argument("--job", type=Path)
        client.add_argument("--directory", type=Path)
        client.add_argument("--claim-directory", type=Path)
        client.add_argument("--job-id")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.action == "serve":
            serve(args.directory, args.job_id)
            return
        if args.job and not any((args.directory, args.claim_directory, args.job_id)):
            job = _private_dir(args.job)
            directory, claims, job_id = job / EXEC_DIRECTORY, job / CLAIM_DIRECTORY, job.name
        elif args.directory and args.claim_directory and args.job_id and not args.job:
            directory, claims, job_id = args.directory, args.claim_directory, args.job_id
        else:
            parser.error("supply --job or all of --directory, --claim-directory, and --job-id")
        if args.action == "probe":
            print(json.dumps(probe(directory, claims, job_id)))
        else:
            with connect_job(directory, claims, job_id) as connection:
                _relay({sys.stdin.fileno(): connection.fileno(),
                        connection.fileno(): sys.stdout.fileno()})
    except (OSError, ValueError, SplitExecutorError) as error:
        parser.exit(1, f"Split Codex executor: {error}\n")


if __name__ == "__main__":
    main()
