"""Check both Factory host overlays against a locally available Omnigent revision."""

import argparse
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory


PATCH_NAMES = ("upstream.patch", "chat-ui.patch")


def git(directory, *args):
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    result = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(directory), *map(str, args)],
        env=env, check=True, capture_output=True, text=True,
    )
    return result.stdout.strip()


def check(checkout, revision, overlay):
    patches = [overlay.resolve() / name for name in PATCH_NAMES]
    for patch in patches:
        if not patch.is_file():
            raise ValueError(f"Missing overlay file: {patch}")
    commit = git(checkout, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}")
    git_dir = Path(git(checkout, "rev-parse", "--absolute-git-dir"))
    object_format = git(checkout, "rev-parse", "--show-object-format")
    print(f"Omnigent commit {commit}", flush=True)
    with TemporaryDirectory(prefix="factory-upgrade-") as scratch:
        git(scratch, "init", "--quiet", "--bare", "--template=", f"--object-format={object_format}")
        git(scratch, "-c", "protocol.allow=never", "-c", "protocol.file.allow=always", "fetch",
            "--quiet", "--no-tags", "--depth=1", "--", git_dir.as_uri(), commit)
        git(scratch, "read-tree", commit)
        for patch in patches:
            print(f"Checking {patch.name}", flush=True)
            git(scratch, "apply", "--cached", "--check", patch)
            git(scratch, "apply", "--cached", patch)
        print(f"Both overlays applied. Patched tree {git(scratch, 'write-tree')}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path, help="local Omnigent checkout or bare repository")
    parser.add_argument("revision", help="locally available commit, tag, or branch")
    parser.add_argument("--overlay", type=Path, default=Path(__file__).resolve().parent,
                        help="directory containing upstream.patch and chat-ui.patch")
    args = parser.parse_args()
    try:
        check(args.checkout, args.revision, args.overlay)
    except subprocess.CalledProcessError as error:
        detail = error.stderr.strip() or "Git failed without a diagnostic"
        print(f"Preflight failed.\n{detail}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(f"Preflight failed. {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
