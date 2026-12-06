"""Track editable paths for the controller's configured repository."""
import json
import time
import unicodedata

from .gitops import git_prefix


SCHEMA = """
    CREATE TABLE IF NOT EXISTS repository_reservations (
        run_id TEXT PRIMARY KEY REFERENCES runs(id),
        attempt INTEGER NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('builder', 'takeover')),
        paths TEXT NOT NULL
    );
"""
MAX_PATHS = 16
ALL_PATHS = ["."]


class EditScopeError(ValueError):
    def __init__(self, paths):
        self.paths = paths
        excerpt = ", ".join(ascii(name) for name in paths[:4])
        super().__init__(f"Changes outside approved edit paths: {excerpt}")


def path_key(path):
    return unicodedata.normalize("NFC", path).casefold()


def contains(parent, path):
    return parent == "." or path == parent or path.startswith(parent + "/")


def protected_publication_scope(tasks, protected):
    scopes = [task.get("write_paths") or ALL_PATHS for task in tasks]
    matches = {}
    for scope in scopes:
        for path in scope:
            if path == ".":
                continue
            key = path_key(path)
            for prefix in protected:
                prefix_key = path_key(prefix)
                if contains(prefix_key, key):
                    matches.setdefault(key, path)
                elif contains(key, prefix_key):
                    matches.setdefault(prefix_key, prefix)
    unknown = any(scope == ALL_PATHS for scope in scopes)
    return {"paths": list(matches.values()), "unknown": unknown} if matches or unknown else None


def approved_paths(paths):
    if paths is None or paths == []:
        return []
    if not isinstance(paths, list) or len(paths) > MAX_PATHS:
        raise ValueError(f"Choose up to {MAX_PATHS} file or directory paths")
    normalized = {}
    for entry in paths:
        if not isinstance(entry, str):
            raise ValueError("Editable paths must be text")
        path = entry.strip().rstrip("/")
        if path == ".":
            normalized["."] = "."
            continue
        if (len(path) > 400 or any(part.casefold() in {"", ".", "..", ".git"} for part in path.split("/"))
                or any(char in "\\*?[]{}" or ord(char) < 32 for char in path)):
            raise ValueError("Use literal repository-relative file or directory paths")
        normalized.setdefault(path_key(path), path)
    return [path for key, path in normalized.items()
            if not any(other != key and contains(other, key) for other in normalized)]


def current_writers(db, *, now=None):
    writers = [{"run_id": row["run_id"], "attempt": row["attempt"], "kind": row["kind"],
                "paths": json.loads(row["paths"])}
               for row in db.execute("SELECT run_id,attempt,kind,paths FROM repository_reservations ORDER BY rowid")]
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='collaboration_tasks' AND type='table'").fetchone():
        manual = db.execute("""
            SELECT 1 FROM collaboration_tasks task
            WHERE task.role='builder' AND task.holder IS NOT NULL AND task.expires>?
              AND NOT EXISTS (SELECT 1 FROM collaboration_links link WHERE link.task_id=task.id)
            LIMIT 1
        """, (time.time() if now is None else now,)).fetchone()
        if manual:
            writers.append({"kind": "board_claim", "run_id": None, "paths": ALL_PATHS})
    return writers


def conflicting_claims(paths, writers, run_id):
    requested = {path: path_key(path) for path in (paths or ALL_PATHS)}
    blocked, blockers = set(), []
    for writer in writers:
        if writer["run_id"] == run_id:
            continue
        held = [path_key(path) for path in writer["paths"]]
        overlaps = [path for path, key in requested.items()
                    if any(contains(other, key) or contains(key, other) for other in held)]
        if overlaps:
            blocked.update(overlaps)
            blockers.append(writer["run_id"])
    return [path for path in requested if path in blocked], blockers


def reserve(db, run, kind, paths):
    """The caller holds a SQLite write transaction through the check and insert."""
    writers = current_writers(db)
    existing = next((entry for entry in writers if entry["run_id"] == run["id"]), None)
    if existing:
        return (existing["attempt"] == run["attempt"] and existing["kind"] == kind
                and existing["paths"] == (paths or ALL_PATHS))
    blocked, _ = conflicting_claims(paths, writers, run["id"])
    if blocked:
        return False
    db.execute("INSERT INTO repository_reservations(run_id,attempt,kind,paths) VALUES(?,?,?,?)",
               (run["id"], run["attempt"], kind, json.dumps(paths or ALL_PATHS)))
    return True


def release(db, run, kind):
    return db.execute("DELETE FROM repository_reservations WHERE run_id=? AND attempt=? AND kind=?",
                      (run["id"], run["attempt"], kind)).rowcount == 1


def smaller_scope(current, requested):
    kept = approved_paths(requested)
    if not kept:
        raise ValueError("Keep at least one file or directory to continue the build")
    current_keys = [path_key(path) for path in (current or ALL_PATHS)]
    kept_keys = [path_key(path) for path in kept]
    if any(not any(contains(parent, path) for parent in current_keys) for path in kept_keys):
        raise ValueError("A worker can only release paths from its current claim")
    if all(any(contains(parent, path) for parent in kept_keys) for path in current_keys):
        raise ValueError("Choose a smaller set of edit paths before continuing")
    return kept


def claim_entry(path, held_paths):
    """Use an approved ancestor if the actual Git name is ineligible as a claim."""
    try:
        if approved_paths([path]) == [path]:
            return path
    except ValueError:
        pass
    for held in held_paths or ALL_PATHS:
        if contains(path_key(held), path_key(path)):
            return held
    raise EditScopeError([path])


def run_status(run, paths, writers, *, include_blockers=False):
    result = {}
    if paths:
        result["write_paths"] = paths
    if run["edit_paths"] is not None:
        result["repository_narrowed"] = True
    if any(writer["run_id"] == run["id"] and writer["kind"] == "takeover" for writer in writers):
        result["repository_reserved"] = True
    if (run["state"] in {"queued", "build"} or
            (run["state"] == "stopping" and run["stop_action"] == "takeover")):
        blocked, blockers = conflicting_claims(paths, writers, run["id"])
        if blocked:
            result.update(repository_wait=True, repository_blocked_paths=blocked)
            if include_blockers:
                result["repository_blocker_run_ids"] = blockers
    return result


def check_changes(work, base, paths, candidate=None, *, evidence_paths=()):
    if not paths or paths == ALL_PATHS:
        return
    outside = outside_paths(changed_paths(work, base, candidate), paths, evidence_paths)
    if outside:
        raise EditScopeError(outside)


def changed_paths(work, base, candidate=None):
    revisions = [base, candidate] if candidate else ["--cached", base]
    names, truncated = git_prefix(work, "diff", "--name-only", "--no-renames", "-z",
                                  *revisions, "--", byte_limit=1_000_000)
    if truncated or (names and not names.endswith(b"\x00")):
        raise ValueError("Factory could not check every changed path against the approved edit scope")
    return names.decode(errors="surrogateescape").split("\x00")[:-1]


def outside_paths(names, paths, evidence_paths=()):
    allowed = [path_key(path) for path in (paths or ALL_PATHS)]
    return [name for name in names
               if name not in evidence_paths and not any(contains(parent, path_key(name)) for parent in allowed)]
