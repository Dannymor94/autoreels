"""Trusted sequential coordinator for explicitly sealed synthetic library controls.

No new queue, database, implicit provisioning, arbitrary commands or HTTP
launch path. Existing Ledger reservations, locks, worker adapters and
supervisors remain authoritative. One coordinator holds the library-root
lock for its lifetime. Unknown execution stops dispatch; no automatic retry.
"""
import os
from pathlib import Path

from . import (execution, local_analysis_http, local_library,
               local_library_control, local_pipeline, registered_render,
               staged_executor)


def _pending(root: Path, model_dir: Path):
    pending = []
    uncertain = []
    # Reconstruct from durable receipts, not an in-memory current project.
    # An unsealed import is not an executable project.
    for project in local_library.projects(root, True):
        if not os.path.lexists(project.control / local_library_control.RECEIPT):
            continue
        control = local_library_control.recover(root, True,
            source_id=project.receipt.binding.intent.stem,
            source_sha256=project.receipt.binding.intent.source_sha256,
            model_dir=model_dir)
        # Serialize with selection/admission so a partially published editor
        # receipt is never treated as a completed configuration. Do not hold
        # this lock during worker execution (the existing adapters acquire it).
        with staged_executor.fixture_lock(project.control):
            with local_analysis_http._ledger(control) as ledger:
                job = local_analysis_http._job(ledger, control)
                if job is None:
                    continue
                if job.status in ("running", "cancelling", "reconcile"):
                    uncertain.append((control, None, job))
                    continue
                if job.status == "queued":
                    pending.append((control, None, job))
                    continue
                if job.status != "success":
                    continue
                config = local_analysis_http._editor_config(control, ledger)
                if config is None:
                    continue
                w = control.bound.control
                _, db, path, plan, output = registered_render._paths(w, config)
                if db != control.ledger_path:
                    raise execution.Conflict("library export ledger mismatch")
                receipt = registered_render._receipt(w, path)
                export = registered_render._job(ledger, receipt)
                if export is None:
                    if receipt is not None or plan.exists() or output.parent.exists():
                        raise execution.Conflict("unconfirmed library export preparation")
                    continue
                if export.status in ("running", "cancelling", "reconcile"):
                    uncertain.append((control, config, export))
                elif export.status == "queued":
                    pending.append((control, config, export))
    return pending, uncertain


def _dispatch(entry, stop):
    control, config, job = entry
    if config is None:
        with local_analysis_http._ledger(control, writable=True) as ledger:
            # The existing worker performs full verification, fencing,
            # abandonment or shutdown cancellation as appropriate.
            return local_pipeline.worker_once(ledger, control.bound, stop=stop)
    registered_render.worker_once(control.editor_root, config, stop)
    with local_analysis_http._ledger(control) as ledger:
        return ledger.get(job.request.job_id)


def _tick(root, model_dir, stop):
    try:
        pending, uncertain = _pending(root, model_dir)
    except execution.Conflict as exc:
        # A concurrent local admission/selection may own a short lock.
        # Do not dispatch any project until a consistent scan succeeds.
        if str(exc) == "fixture executor busy":
            return "busy"
        raise
    if uncertain:
        # Existing adapters quarantine claimed work on restart. Never
        # proceed to another source while an orphan may still be alive.
        for entry in uncertain:
            if entry[2].status != "reconcile":
                _dispatch(entry, stop)
        raise execution.Conflict("library requires execution reconciliation")
    if not pending:
        return "idle"
    result = _dispatch(pending[0], stop)
    if result.status == "reconcile":
        raise execution.Conflict("library requires execution reconciliation")
    return "processed"


def run_once(root: Path, model_dir: Path, stop):
    """Trusted finite tick for integration and explicit shutdown handling."""
    with staged_executor.fixture_lock(root):
        return _tick(root, model_dir, stop)


def worker_loop(root: Path, model_dir: Path, stop):
    """Explicit synthetic bootstrap only; no request starts this loop."""
    with staged_executor.fixture_lock(root):
        while not stop.is_set():
            state = _tick(root, model_dir, stop)
            if state != "processed":
                stop.wait(0.25)
        # Cancel admitted never-claimed work during cooperative shutdown.
        # The existing workers see stop before launching a child.
        while _tick(root, model_dir, stop) == "processed":
            pass
