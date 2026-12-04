"""Exclusive write ownership for the controller's one configured repository."""
import time


SCHEMA = """
    CREATE TABLE IF NOT EXISTS repository_writer (
        slot INTEGER PRIMARY KEY CHECK(slot = 1),
        run_id TEXT NOT NULL REFERENCES runs(id),
        attempt INTEGER NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('builder', 'takeover'))
    );
"""


def current_writer(db, *, now=None):
    writer = db.execute("SELECT run_id,attempt,kind FROM repository_writer WHERE slot=1").fetchone()
    if writer:
        return dict(writer)
    # The collaboration board is optional for callers that only use the controller.
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='collaboration_tasks' AND type='table'").fetchone():
        return None
    manual = db.execute("""
        SELECT 1 FROM collaboration_tasks task
        WHERE task.role='builder' AND task.holder IS NOT NULL AND task.expires>?
          AND NOT EXISTS (SELECT 1 FROM collaboration_links link WHERE link.task_id=task.id)
        LIMIT 1
    """, (time.time() if now is None else now,)).fetchone()
    return {"kind": "board_claim", "run_id": None} if manual else None


def reserve(db, run, kind):
    """The caller holds a SQLite write transaction through the check and insert."""
    writer = current_writer(db)
    if writer:
        return (writer["run_id"] == run["id"] and writer.get("attempt") == run["attempt"]
                and writer["kind"] == kind)
    db.execute("INSERT INTO repository_writer(slot,run_id,attempt,kind) VALUES(1,?,?,?)",
               (run["id"], run["attempt"], kind))
    return True


def release(db, run, kind):
    return db.execute("DELETE FROM repository_writer WHERE run_id=? AND attempt=? AND kind=?",
                      (run["id"], run["attempt"], kind)).rowcount == 1


def needs_repository(run):
    return run["state"] in {"queued", "build"} or (
        run["state"] == "stopping" and run["stop_action"] == "takeover"
    )


def run_status(run, writer):
    if not writer:
        return {}
    if writer["run_id"] != run["id"]:
        return {"repository_wait": True} if needs_repository(run) else {}
    if writer["kind"] == "takeover":
        return {"repository_reserved": True}
    return {}
