"""Transfer a bounded source snapshot to a networkless verifier over SSH."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import selectors
import signal
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory, TemporaryFile
import time

from .capacity import CapacityWait, available_memory
from .gitops import Interrupted, RequiredOutputLines


ARCHIVE_LIMIT = 192 * 1024 * 1024
HEADER_LIMIT = 24_576
FILE_LIMIT = 20_001
OUTPUT_LIMIT = 131_072
HASH = re.compile(r"[0-9a-f]{64}")
TARGET = re.compile(r"[a-z_][a-z0-9_-]*@[a-zA-Z0-9][a-zA-Z0-9.-]*")


class RemoteVerifier:
    def __init__(self, config, pinned_image):
        fields = {"host", "identity_file", "known_hosts", "image", "check_names", "memory_mib"}
        if not isinstance(config, dict) or set(config) != fields:
            raise ValueError("Remote verifier requires host, identity_file, known_hosts, image, check_names and memory_mib")
        host = config["host"]
        if not isinstance(host, str) or not TARGET.fullmatch(host):
            raise ValueError("Remote verifier host must be an SSH user and host")
        for field in ("identity_file", "known_hosts"):
            if not isinstance(config[field], str) or not Path(config[field]).is_absolute():
                raise ValueError("Remote verifier SSH files must have absolute paths")
        names = config["check_names"]
        if not isinstance(names, list) or not names or any(not isinstance(x, str) or not x for x in names):
            raise ValueError("Remote verifier needs at least one explicit check name")
        self.check_names = frozenset(names)
        self.output_line_receipts_available = True
        self.image = pinned_image(config["image"])
        self.memory = config["memory_mib"]
        if type(self.memory) is not int or not 256 <= self.memory <= 8192:
            raise ValueError("Remote verifier memory must be 256 to 8192 MiB")
        self.ssh = [
            "ssh", "-F", "/dev/null", "-T", "-oBatchMode=yes", "-oIdentitiesOnly=yes", "-oConnectTimeout=5",
            "-oServerAliveInterval=5", "-oServerAliveCountMax=2", "-oStrictHostKeyChecking=yes",
            "-oGlobalKnownHostsFile=/dev/null", "-oUserKnownHostsFile=" + config["known_hosts"],
            "-i", config["identity_file"], "--", host,
        ]

    def receipt(self):
        return [self.image, sorted(self.check_names)]

    def check(self, snapshot, commit, check, timeout, pids_limit, interrupted, *, output_lines=None):
        if check["name"] not in self.check_names:
            raise ValueError("Check is not approved for the remote verifier")
        with TemporaryFile(dir=snapshot.parent, buffering=0) as payload:
            # Leave space for the header so we can pass one file directly to SSH.
            payload.seek(HEADER_LIMIT)
            with tarfile.open(fileobj=payload, mode="w|") as archive:
                archive.add(snapshot, arcname=".")
            size = payload.tell() - HEADER_LIMIT
            if size > ARCHIVE_LIMIT:
                raise CapacityWait("The approved snapshot exceeds the overflow worker's size limit")
            payload.seek(HEADER_LIMIT)
            fingerprint = hashlib.file_digest(payload, "sha256").hexdigest()
            request = {"commit": commit, "fingerprint": fingerprint, "image": self.image, "command": check["command"],
                       "size": size, "memory": self.memory, "timeout": timeout, "pids_limit": pids_limit}
            if output_lines is not None:
                request["required_output_lines"] = list(output_lines.lines.values())
            header = json.dumps(request).encode() + b"\n"
            if len(header) > HEADER_LIMIT:
                raise CapacityWait("The approved check exceeds the overflow worker's request header limit")
            start = HEADER_LIMIT - len(header)
            payload.seek(start)
            payload.write(header)
            payload.seek(start)
            raw = capture(self.ssh, timeout + 35, interrupted, payload)
        try:
            answer = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise CapacityWait("Oracle verification worker is unavailable") from exc
        if not isinstance(answer, dict) or answer.get("status") not in ("finished", "memory_limit"):
            raise CapacityWait("Oracle verification worker has no available slot or could not finish")
        if (answer.get("commit") != commit or answer.get("fingerprint") != fingerprint
                or type(answer.get("code")) is not int or not isinstance(answer.get("output"), str)):
            raise RuntimeError("Oracle verifier returned a mismatched receipt")
        if answer["status"] == "memory_limit":
            raise RuntimeError("Oracle verifier reached its configured memory limit")
        if output_lines is not None:
            if "matched_output_lines" not in answer:
                # Older workers only return a bounded tail, which can start mid-line.
                self.output_line_receipts_available = False
                raise CapacityWait("Oracle verifier lacks streamed output receipts. Waiting for local verification.")
            matched = answer["matched_output_lines"]
            if not isinstance(matched, list) or any(line not in output_lines.lines.values() for line in matched):
                raise RuntimeError("Oracle verifier returned a mismatched output receipt")
            output_lines.observed = set(matched)
        return answer["code"], answer["output"]


def capture(command, seconds, interrupted, stdin=None, *, verifier=False, output_lines=None):
    """Keep output bounded, kill disconnected clients, and time out idle workers."""
    if interrupted():
        raise Interrupted()
    with subprocess.Popen(command, stdin=stdin, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT if verifier else subprocess.DEVNULL,
                          start_new_session=True) as proc, selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)
        deadline = time.monotonic() + seconds
        output = bytearray()
        try:
            while time.monotonic() < deadline:
                if interrupted():
                    raise Interrupted()
                if not selector.select(0.2):
                    continue
                chunk = os.read(proc.stdout.fileno(), 8192)
                if output_lines is not None:
                    output_lines.feed(chunk)
                if not chunk:
                    code = proc.wait(timeout=max(0.1, deadline - time.monotonic()))
                    return (code, output[-16000:].decode(errors="replace")) if verifier else (
                        bytes(output) if code == 0 else None)
                output.extend(chunk)
                if len(output) > OUTPUT_LIMIT:
                    if not verifier:
                        break
                    del output[:-16000]
        except subprocess.TimeoutExpired:
            pass
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
    return (124, "Remote check timed out") if verifier else None


def unpack(source, dest):
    with tarfile.open(source, "r:") as archive:
        seen = set()
        total = 0
        for member in archive:
            path = PurePosixPath(member.name)
            if (path.is_absolute() or any(part.casefold() in {"..", ".git"} for part in path.parts)
                    or not (member.isfile() or member.isdir()) or path in seen
                    or len(seen) >= FILE_LIMIT):
                raise ValueError("Invalid snapshot member")
            total += member.size
            if total > ARCHIVE_LIMIT:
                raise ValueError("Snapshot exceeds its extraction limit")
            seen.add(path)
            archive.extract(member, dest, filter="data")


def verify_request(stream, runtime, pinned_image, state):
    line = stream.readline(HEADER_LIMIT + 1)
    if not line.endswith(b"\n") or len(line) > HEADER_LIMIT:
        raise ValueError("Invalid verification request header")
    request = json.loads(line)
    command = request["command"]
    matcher = RequiredOutputLines(request["required_output_lines"]) if "required_output_lines" in request else None
    if (request["image"] != pinned_image or not re.fullmatch(r"[0-9a-f]{40}", request["commit"])
            or not HASH.fullmatch(request["fingerprint"]) or not isinstance(command, list)
            or not 0 < len(command) <= 128 or any(not isinstance(arg, str) or not arg or "\0" in arg for arg in command)):
        raise ValueError("Invalid verification request")
    for key, lower, upper in (("size", 1, ARCHIVE_LIMIT), ("memory", 256, 8192),
                              ("timeout", 5, 1800), ("pids_limit", 1, 4096)):
        if type(request[key]) is not int or not lower <= request[key] <= upper:
            raise ValueError("Invalid verification resource limit")
    if available_memory() < request["memory"] + 2048:
        return {"status": "busy"}
    label = "factory-overflow-verifier"
    cleanup = [runtime, "rm", "-f", "--ignore", label]
    if subprocess.run(cleanup, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=12).returncode:
        return {"status": "unavailable"}
    with TemporaryDirectory(dir=state) as scratch:
        scratch = Path(scratch)
        upload = scratch / "snapshot.tar"
        with upload.open("wb") as file:
            remaining = request["size"]
            while remaining:
                chunk = stream.read(min(remaining, 1024 * 1024))
                if not chunk:
                    raise ValueError("Incomplete snapshot")
                file.write(chunk)
                remaining -= len(chunk)
        with upload.open("rb") as file:
            if hashlib.file_digest(file, "sha256").hexdigest() != request["fingerprint"]:
                raise ValueError("Snapshot checksum mismatch")
        work = scratch / "workspace"
        work.mkdir()
        unpack(upload, work)
        uid = f"{os.getuid()}:{os.getgid()}"
        args = [runtime, "run", "--name", label, "--pull=never", "--network=none", "--cap-drop=ALL", "--read-only",
                "--security-opt=no-new-privileges", "--userns=keep-id", "--user", uid, "--log-driver=none",
                "--memory", f"{request['memory']}m", "--memory-swap", f"{request['memory']}m", "--cpus=1",
                "--pids-limit", str(request["pids_limit"]), "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m,mode=1777",
                "--mount", f"type=bind,source={work},destination=/workspace,ro=true",
                "--workdir", "/workspace", "--env", "HOME=/tmp", "--env", "XDG_CONFIG_HOME=/tmp/config",
                "--env", "XDG_CACHE_HOME=/tmp/cache", "--entrypoint", json.dumps(command[:1]), pinned_image, *command[1:]]
        exhausted = False
        try:
            options = {"output_lines": matcher} if matcher else {}
            code, output = capture(args, request["timeout"], lambda: False, subprocess.DEVNULL, verifier=True, **options)
            if code == 137:
                oom = subprocess.run([runtime, "inspect", "--format", "{{.State.OOMKilled}}", label],
                                     capture_output=True, timeout=8)
                if oom.returncode == 0 and oom.stdout.strip() == b"true":
                    exhausted = True
        finally:
            stopped = subprocess.run(cleanup, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=12)
        if stopped.returncode or code in (124, 125, 126, 127):
            return {"status": "unavailable"}
    return {"status": "memory_limit" if exhausted else "finished",
            "commit": request["commit"], "fingerprint": request["fingerprint"],
            "code": code, "output": output,
            **({"matched_output_lines": sorted(matcher.observed or ())} if matcher else {})}


def worker():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--image", required=True)
    args = parser.parse_args()
    socket_stream = sys.stdin.buffer
    error = {"status": "unavailable"}

    def timeout(_signal, _frame):
        raise TimeoutError("Remote verifier lease expired")

    signal.signal(signal.SIGALRM, timeout)
    with (args.state / "verifier.lock").open("a") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({"status": "busy"}), flush=True)
            return
        signal.alarm(1830)
        try:
            answer = verify_request(socket_stream, "/usr/bin/podman", args.image, args.state)
        except (OSError, ValueError, TypeError, KeyError, tarfile.TarError, subprocess.TimeoutExpired):
            answer = error
        finally:
            signal.alarm(0)
        print(json.dumps(answer), flush=True)


if __name__ == "__main__":
    worker()
