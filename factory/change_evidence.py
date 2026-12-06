"""Collect the delivery evidence attached to an exact candidate."""
from pathlib import PurePosixPath
import re
import stat
import struct
from tempfile import NamedTemporaryFile
from urllib.parse import quote

from .gitops import git, git_prefix

UI_SUFFIXES = {".astro", ".css", ".html", ".jsx", ".less", ".sass", ".scss", ".svelte", ".tsx", ".vue"}
SERVER_SUFFIXES = {".cs", ".ex", ".go", ".java", ".kt", ".php", ".py", ".rb", ".rs", ".sql"}
UI_DIRS = {"client", "frontend", "ui", "web"}
NATIVE_UI_PATCH = "integrations/omnigent/native/chat-ui.patch"
SERVER_DIRS = {"api", "backend", "server"}
SKIP_DIRS = {".factory", "__tests__", "docs", "e2e", "fixtures", "test", "tests", "vendor"}
SCRIPT_SUFFIXES = {".cjs", ".js", ".mjs", ".ts"}
MERMAID = re.compile(r"^(?:(?:flowchart|graph)\s+(?:TD|TB|BT|RL|LR)\b|sequenceDiagram\b|classDiagram\b|stateDiagram-v2\b|erDiagram\b)")


def classify(paths, *, directories=()):
    kinds = set()
    for path in paths:
        file = PurePosixPath(path.lower())
        is_directory = path in directories
        folders = set(file.parts if is_directory else file.parts[:-1])
        if (folders & SKIP_DIRS or file.name.startswith("test_") or file.stem.endswith((".spec", ".test"))
                or file.name.endswith("_test.go") or file.name.endswith(".d.ts")):
            continue
        if (path == NATIVE_UI_PATCH or file.suffix in UI_SUFFIXES
                or ((is_directory or file.suffix in SCRIPT_SUFFIXES) and folders & UI_DIRS and not folders & SERVER_DIRS)):
            kinds.add("ui")
        elif file.suffix in SERVER_SUFFIXES or (file.suffix in SCRIPT_SUFFIXES and folders & SERVER_DIRS):
            kinds.add("backend")
    return kinds


def builder_scope_includes_ui(work, paths):
    if "ui" in classify(paths):
        return True
    for path in paths:
        if "ui" not in classify([path], directories={path}):
            continue
        relative = PurePosixPath(path)
        target = work
        try:
            for part in relative.parts:
                target = target / part
                if not stat.S_ISDIR(target.lstat().st_mode):
                    break
            else:
                return True
        except FileNotFoundError:
            # A new directory can be approved before it exists in the checkout.
            if not relative.suffix:
                return True
        except OSError:
            continue
    return False


def attachment_paths(run_id):
    directory = f"docs/factory-evidence/{run_id}"
    return {name: f"{directory}/{name}" for name in ("after.png", "before.png", "architecture.mmd")}


def builder_requirements(run_id):
    paths = attachment_paths(run_id)
    return {"attachments": paths, "instructions": [
        f"For UI changes, run the affected view with test data and save a real screenshot to {paths['after.png']}. "
        f"Add {paths['before.png']} when it helps explain the change. Keep credentials and private data out of the capture. "
        "Use a temporary directory outside the workspace for fixture checkouts, dependencies, browser profiles, "
        "and build output. Before handoff, remove any scratch files you created inside the workspace and keep "
        "the screenshots at the listed paths. If you cannot capture the running UI, report the blocker.",
        f"For backend, API, or database changes, save a short Mermaid diagram to {paths['architecture.mmd']}. "
        "Show the changed flow, including the important decision or failure path when it changes.",
        "For mixed changes, provide both attachments. The three listed evidence files are allowed alongside any "
        "approved edit paths. For native overlay edits, use the changed target files inside the patch to choose evidence.",
    ]}


def evidence_blob(repo, commit, path, byte_limit):
    entry = git(repo, "ls-tree", commit, "--", path).split()
    if len(entry) != 4 or entry[:2] != ["100644", "blob"]:
        return b""
    raw, truncated = git_prefix(repo, "cat-file", "blob", entry[2], byte_limit=byte_limit)
    return b"" if truncated else raw


def native_overlay_sections(repo, commit):
    """Map each ordinary Git patch target to its complete section at this commit."""
    raw = evidence_blob(repo, commit, NATIVE_UI_PATCH, 8 * 1024 * 1024)
    if not raw:
        return None if git(repo, "ls-tree", commit, "--", NATIVE_UI_PATCH) else {}
    prefix, *sections = re.split(br"(?m)^diff --git ", raw)
    if prefix or not sections:
        return None
    try:
        with NamedTemporaryFile() as patch:
            patch.write(raw)
            patch.flush()
            stats, truncated = git_prefix(repo, "apply", "--numstat", "-z", "--", patch.name, byte_limit=65_536)
    except (RuntimeError, OSError):
        return None
    targets = [row.split(b"\t", 2)[-1] for row in stats.split(b"\0")[:-1]]
    if truncated or len(targets) != len(sections) or len(set(targets)) != len(targets):
        return None
    result = {}
    for target, section in zip(targets, sections):
        if section.partition(b"\n")[0] != b"a/" + target + b" b/" + target:
            return None
        for line in section.split(b"\n"):
            if line.startswith(b"@@ ") or line == b"GIT binary patch":
                break
            if line.startswith((b"rename from ", b"rename to ", b"copy from ", b"copy to ")):
                return None
            if line.startswith(b"--- ") and line[4:] not in (b"a/" + target, b"/dev/null"):
                return None
            if line.startswith(b"+++ ") and line[4:] not in (b"b/" + target, b"/dev/null"):
                return None
        result[target.decode(errors="surrogateescape")] = section
    return result


def screenshot(raw):
    if (len(raw) < 45 or raw[:16] != b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR"
            or raw[-12:] != b"\0\0\0\0IEND\xaeB`\x82" or b"IDAT" not in raw[33:-12]):
        return False
    width, height = struct.unpack(">II", raw[16:24])
    return 1 < width <= 8192 and 1 < height <= 8192


def mermaid(raw):
    try:
        diagram = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    if (not MERMAID.match(diagram) or len(diagram.splitlines()) < 2 or "```" in diagram or "%%{" in diagram
            or re.search(r"^\s*(?:click|link|href)\s", diagram, re.I | re.M)):
        return None
    return diagram


def inspect_evidence(repo, run, *, legacy=False):
    commit = run["candidate_sha"]
    changed, truncated = git_prefix(repo, "diff", "--name-only", "--no-renames", "-z",
                                    run["base_sha"], commit, "--", byte_limit=65_536)
    if truncated or (changed and not changed.endswith(b"\x00")):
        raise RuntimeError("Factory could not classify all changed paths for PR evidence")
    paths = set(changed.decode(errors="surrogateescape").split("\x00")[:-1])
    kinds = classify(paths if legacy else paths - {NATIVE_UI_PATCH})
    if not legacy and NATIVE_UI_PATCH in paths:
        before = native_overlay_sections(repo, run["base_sha"])
        after = native_overlay_sections(repo, commit)
        if before is None or after is None:
            # Keep the screenshot requirement when Git cannot identify every target.
            kinds.add("ui")
        else:
            kinds.update(classify(target for target in before.keys() | after.keys()
                                  if before.get(target) != after.get(target)))
    if not kinds:
        return None
    attachments = attachment_paths(run["id"])
    images, missing, diagram = [], [], None
    if "ui" in kinds:
        for name in ("before", "after"):
            path = attachments[f"{name}.png"]
            if path in paths and screenshot(evidence_blob(repo, commit, path, 4 * 1024 * 1024)):
                images.append((name, path))
            elif name == "after" or path in paths:
                missing.append(path)
    if "backend" in kinds:
        path = attachments["architecture.mmd"]
        diagram = mermaid(evidence_blob(repo, commit, path, 12_000)) if path in paths else None
        if diagram is None:
            missing.append(path)
    return {"kinds": sorted(kinds), "images": images, "diagram": diagram, "missing": missing}


def pr_evidence(evidence, repository, candidate):
    sections = []
    if evidence["images"]:
        lines = ["### UI screenshots"]
        for name, path in evidence["images"]:
            url = f"https://github.com/{repository}/blob/{candidate}/{quote(path)}"
            label = f"{name.capitalize()} the change"
            lines.append(f"[![{label}]({url}?raw=true)]({url})")
        sections.append("\n\n".join(lines))
    if evidence["diagram"]:
        sections.append("### Backend diagram\n\n```mermaid\n" + evidence["diagram"] + "\n```")
    return "\n\n".join(sections)
