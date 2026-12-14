"""B2B: private start/status for a trusted prepared synthetic source only.

HTTP reserves the existing Ledger; only the separately started trusted
coordinator executes it. No path, argv, provider, or workspace from HTTP.
Default unavailable without explicit test bootstrap and private intake.
"""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
import sqlite3

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict

from . import execution, local_analysis, local_intake
from .pathguard import safe_path


class LocalAnalysisStart(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    source_id: str
    source_sha256: str


class LocalAnalysisView(BaseModel):
    source_id: str
    source_sha256: str
    status: str
    titles: list[str]


@dataclass(frozen=True)
class Control:
    bound: local_analysis.BoundAnalysis
    ledger_path: Path


def require(root, enabled, control):
    if (enabled is not True or type(control) is not Control
            or control.bound.root != root):
        raise HTTPException(404, "local analysis disabled")
    return control


@contextmanager
def _ledger(control, *, writable=False):
    path = control.ledger_path
    # Fixed trusted sibling workspace; no HTTP-supplied path. Existing DB
    # only; a read cannot create storage or initialize a job.
    parent = path.parent
    if (not parent.is_absolute() or parent != parent.resolve()
            or parent.parent != control.bound.root.parent or parent == control.bound.root
            or path.name != "jobs.sqlite" or not path.is_file()
            or any(not safe_path(parent, p) or (p.exists() and not p.is_file())
                   for p in (path, *(path.with_name(path.name+s) for s in ("-journal", "-wal", "-shm"))))):
        raise ValueError("analysis ledger unavailable")
    mode = "rw" if writable else "ro"
    with closing(sqlite3.connect(path.as_uri()+"?mode="+mode, uri=True, timeout=5)) as db:
        yield execution.Ledger(db, initialize=False)


def _job(ledger, control):
    request = control.bound.request
    # Distinguish an absent record from a corrupt or conflicting payload.
    row = ledger.conn.execute("SELECT payload FROM execution_jobs_v1 WHERE job_id=?",
                              (request.job_id,)).fetchone()
    if row is None:
        return None
    job = execution.Job.model_validate_json(row[0])
    if job.request != request:
        raise execution.Conflict("analysis job identity changed")
    return job


def _current_source(control):
    bound = control.bound
    state = local_intake.view(bound.root, True)
    if (state.source_id, state.source_sha256) != (bound.source_id, bound.source_sha256):
        raise execution.Conflict("local source changed")


def _view(control, ledger):
    bound = control.bound
    _current_source(control)
    job = _job(ledger, control)
    titles = []
    if job is not None and job.status == "success":
        draft = local_analysis.result(ledger, bound)
        titles = [candidate.title or candidate.label for candidate in draft.candidates]
    return LocalAnalysisView(source_id=bound.source_id, source_sha256=bound.source_sha256,
                             status=job.status if job else "ready", titles=titles)


def view(control):
    try:
        with _ledger(control) as ledger:
            return _view(control, ledger)
    except (OSError, ValueError, sqlite3.Error, execution.Conflict):
        raise HTTPException(409, "analysis state unavailable or changed") from None


def start(control, body):
    bound = control.bound
    if (body.source_id, body.source_sha256) != (bound.source_id, bound.source_sha256):
        raise HTTPException(409, "stale local source")
    try:
        with _ledger(control, writable=True) as ledger:
            _current_source(control)
            existing = _job(ledger, control)
            if existing is None:
                # The adapter verifies inputs and atomically reserves before
                # returning. An exact replay only reads existing state.
                local_analysis.submit(ledger, bound)
            return _view(control, ledger)
    except (OSError, ValueError, sqlite3.Error, execution.Conflict):
        raise HTTPException(409, "analysis start unavailable or changed") from None


def worker_loop(control, stop):
    """Trusted bootstrap only. GET/PUT never start a child or a thread."""
    while not stop.is_set():
        with _ledger(control, writable=True) as ledger:
            if _job(ledger, control) is not None:
                local_analysis.worker_once(ledger, control.bound, stop=stop)
                return
        stop.wait(0.25)
    # A committed but not claimed request at shutdown is cancelled, not
    # silently restarted; the adapter owns the actual state transition.
    with _ledger(control, writable=True) as ledger:
        if _job(ledger, control) is not None:
            local_analysis.worker_once(ledger, control.bound, stop=stop)
