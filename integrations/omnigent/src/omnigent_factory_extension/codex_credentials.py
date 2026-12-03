"""Metadata-only lease for Codex's persistent file credential store."""

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import errno
import fcntl
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit


CREDENTIALS_DIRECTORY = Path("/run/factory-credentials")
CODEX_BINARY = "/opt/factory-codex/bin/codex"
FILE_STORE_CONFIG = 'cli_auth_credentials_store="file"'
DEVICE_LOGIN_CONFIG = (
    "-c", FILE_STORE_CONFIG,
    "-c", "features.respect_system_proxy=true",
    "-c", 'forced_login_method="chatgpt"',
)
AUTH_FILENAME = "auth.json"
PROXY_HOST = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,78}")


class CodexCredentialsUnavailable(RuntimeError):
    """The private credential store is missing, invalid, or inaccessible."""

    def __init__(self):
        super().__init__("The private Codex credential store is unavailable")


class CodexCredentialsMissing(CodexCredentialsUnavailable):
    """The valid private store has no auth.json yet."""


class CodexCredentialsBusy(RuntimeError):
    """Another trusted process owns this credential store's lease."""

    def __init__(self):
        super().__init__("The Codex account is busy. Retry after the current operation finishes.")


def _private_directory(info):
    return (
        stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
        and stat.S_IMODE(info.st_mode) == 0o700
    )


@contextmanager
def _open_private_directory(directory):
    if not directory.is_absolute():
        raise CodexCredentialsUnavailable()
    try:
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise CodexCredentialsUnavailable() from None
    try:
        if not _private_directory(os.fstat(descriptor)):
            raise CodexCredentialsUnavailable()
        yield descriptor
    finally:
        os.close(descriptor)


@dataclass(frozen=True, repr=False)
class _CredentialLease:
    directory: Path
    descriptor: int

    def _check_auth(self, *, required):
        try:
            opened = os.fstat(self.descriptor)
            named = self.directory.stat(follow_symlinks=False)
        except OSError:
            raise CodexCredentialsUnavailable() from None
        if (
            not _private_directory(named)
            or (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino)
        ):
            raise CodexCredentialsUnavailable()
        try:
            auth = os.stat(AUTH_FILENAME, dir_fd=self.descriptor, follow_symlinks=False)
        except FileNotFoundError:
            if required:
                raise CodexCredentialsMissing() from None
            return
        except OSError:
            raise CodexCredentialsUnavailable() from None
        if (
            not stat.S_ISREG(auth.st_mode) or auth.st_uid != os.geteuid()
            or stat.S_IMODE(auth.st_mode) != 0o600 or auth.st_nlink != 1 or auth.st_size == 0
        ):
            raise CodexCredentialsUnavailable()

    def require_auth(self):
        """Validate the current auth generation without opening its contents."""
        self._check_auth(required=True)

    def link_into(self, codex_home):
        """Give the trusted job's ephemeral home a link to the leased file."""
        target = str(self.directory / AUTH_FILENAME)
        with _open_private_directory(Path(codex_home)) as home:
            try:
                os.symlink(target, AUTH_FILENAME, dir_fd=home)
            except FileExistsError:
                try:
                    info = os.stat(AUTH_FILENAME, dir_fd=home, follow_symlinks=False)
                    if (
                        stat.S_ISLNK(info.st_mode) and info.st_uid == os.geteuid()
                        and os.readlink(AUTH_FILENAME, dir_fd=home) == target
                    ):
                        return
                except OSError:
                    pass
                raise CodexCredentialsUnavailable() from None
            except OSError:
                raise CodexCredentialsUnavailable() from None


@contextmanager
def credential_store_lease(directory=CREDENTIALS_DIRECTORY, *, require_auth=True):
    """Hold an exclusive nonblocking lock on the persistent directory inode.

    Keep this scope through the trusted child exit. Pass descriptor only to that
    child so it keeps the same lock if its Python parent exits unexpectedly.
    """
    directory = Path(directory)
    with _open_private_directory(directory) as descriptor:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno in {errno.EAGAIN, errno.EACCES}:
                raise CodexCredentialsBusy() from None
            raise CodexCredentialsUnavailable() from None
        lease = _CredentialLease(directory, descriptor)
        lease._check_auth(required=require_auth)
        # Releasing the last descriptor releases the lock. LOCK_UN here would
        # also unlock the copy inherited by a trusted child that is still alive.
        yield lease


def validate_egress_proxy(egress_proxy):
    try:
        parsed = urlsplit(egress_proxy)
        accepted = (
            isinstance(egress_proxy, str) and parsed.scheme == "http"
            and not any(character.isspace() for character in egress_proxy)
            and parsed.hostname and PROXY_HOST.fullmatch(parsed.hostname)
            and parsed.port and parsed.username is None and parsed.password is None
            and not (parsed.path or parsed.query or parsed.fragment)
            and egress_proxy == f"http://{parsed.netloc}"
        )
    except (AttributeError, TypeError, ValueError):
        accepted = False
    if not accepted:
        raise ValueError("Invalid approved Codex account egress proxy")


def codex_process_env(codex_home, *, egress_proxy=None):
    """Construct the trusted CLI environment without inheriting account variables."""
    env = {
        "PATH": "/opt/factory-codex/bin:/opt/omnigent/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "CODEX_HOME": str(codex_home),
    }
    if egress_proxy is not None:
        validate_egress_proxy(egress_proxy)
        env.update(HTTP_PROXY=egress_proxy, HTTPS_PROXY=egress_proxy, NO_PROXY="localhost,127.0.0.1")
    return env


def codex_device_login(*, egress_proxy: str, directory=CREDENTIALS_DIRECTORY):
    """Run the pinned official device sign-in in an owner-controlled terminal."""
    validate_egress_proxy(egress_proxy)
    with credential_store_lease(directory, require_auth=False) as lease:
        with TemporaryDirectory(prefix="factory-codex-login-") as temporary:
            # Official login first clears the saved auth pathname. It would
            # unlink a job-style symlink before storing the new credentials.
            subprocess.run(
                [CODEX_BINARY, *DEVICE_LOGIN_CONFIG, "login", "--device-auth"],
                cwd=Path(temporary), env=codex_process_env(lease.directory, egress_proxy=egress_proxy),
                pass_fds=(lease.descriptor,), check=True, timeout=900,
                stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            lease.require_auth()


def main():
    parser = argparse.ArgumentParser(description="Sign in to the mounted Factory Codex account.")
    parser.add_argument("--egress-proxy", required=True)
    args = parser.parse_args()
    try:
        codex_device_login(egress_proxy=args.egress_proxy)
    except (ValueError, CodexCredentialsUnavailable, CodexCredentialsBusy) as error:
        print(str(error), file=sys.stderr)
        return 1
    except (OSError, subprocess.SubprocessError):
        print("Codex device sign-in did not finish.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
