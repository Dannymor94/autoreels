"""B2A: actual queued offline Autocut proposal generation from a prepared fixture.

Trusted synthetic coordinator only. No HTTP, ASR/provider selection, real
media authority, second job store, arbitrary argv or automatic approval.
The existing Ledger owns admission/status; the existing supervisor owns
the child group. A lost attempt is quarantined, never silently restarted.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import sys
import time

from autoreels.core.models import Manifest
from . import (autocut_policy, execution, ingest, local_intake, pipeline_gateway,
               process_supervisor, review_draft, staged_executor)
from .pathguard import safe_path

PROFILE = "prepared-synthetic-autocut-v1"
STEM = autocut_policy.STEM
WORKER = "local-analysis"
DRAFT = f"reviews/{STEM}_auto_m56.txt"
TIMEOUT_SECONDS = 60


@dataclass(frozen=True)
class BoundAnalysis:
    root: Path
    source_id: str
    source_sha256: str
    request: execution.Request


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                    ensure_ascii=True).encode("ascii")).hexdigest()


def _read(root, name, limit=review_draft.MAX_INPUT_BYTES):
    return review_draft._read(root, root / name, limit)


def bind(root: Path, *, enabled: bool, source_id: str, source_sha256: str) -> BoundAnalysis:
    """Bind the existing prepared fixture, not an arbitrary imported video.

    All supported input paths are fixed; the fixture's single transcript and
    map must describe the full verified original. Optional analysis sidecars
    and owner verdicts are outside this first isolated profile.
    """
    if enabled is not True:
        raise ValueError("synthetic analysis disabled")
    receipt, _ = local_intake.verified_source(root, enabled, source_id=source_id,
                                               source_sha256=source_sha256)
    raw = _read(root, f".ui-source-bindings-v1/{STEM}.json", 4096)
    binding = ingest.SourceBinding.model_validate_json(raw)
    intent = binding.intent
    if (binding.adapter_version != "fixture-v1" or intent.stem != STEM
            or intent.target_id not in ("ci-desktop", "registered-editor")
            or intent.target_kind != "desktop" or intent.mode != "auto"
            or intent.source_size != receipt.binding.intent.source_size
            or intent.source_size > autocut_policy.MAX_SOURCE_BYTES
            or intent.source_sha256 != source_sha256
            or not ingest.verify_fixture_receipt(root, binding)):
        raise ValueError("prepared synthetic binding required")
    staged_sha, signature = pipeline_gateway._staged_file_identity(root, root / "inputs" / binding.source_name)
    if staged_sha != source_sha256 or signature[2] != intent.source_size:
        raise ValueError("prepared source changed")
    for folder in ("config", "cache", "transcripts", "reviews"):
        path = root / folder
        if not safe_path(root, path) or not path.is_dir():
            raise ValueError("prepared workspace unavailable")
    cache = sorted((root / "cache").iterdir())
    if (len(cache) != 1 or not cache[0].name.endswith(".transcript.json")
            or sorted(p.name for p in (root / "transcripts").iterdir()) != [f"{STEM}.map.json"]
            or os.path.lexists(root / "reviews/verdicts.jsonl")
            or os.path.lexists(root / f"data/cache/{STEM}.motion.npz")):
        raise ValueError("unsupported prepared fixture inputs")
    tx_raw = _read(root, str(cache[0].relative_to(root)))
    map_raw = _read(root, f"transcripts/{STEM}.map.json")
    base_raw = _read(root, f"manifests/{STEM}.json")
    base = Manifest.model_validate_json(base_raw)
    tx, thoughtmap = json.loads(tx_raw), json.loads(map_raw)
    if (base.source != binding.source_name or base.source_path or base.source_hash_scheme != "full"
            or base.source_sha256 != source_sha256
            or not isinstance(tx, dict) or tx.get("source_sha256") != source_sha256
            or not isinstance(tx.get("words"), list) or not tx["words"]
            or not isinstance(thoughtmap, dict) or thoughtmap.get("source_sha256") != source_sha256):
        raise ValueError("prepared transcript or map source mismatch")
    configs = sorted((root / "config").iterdir())
    if (not 1 <= len(configs) <= 16 or not any(p.name == "r0.yaml" for p in configs)
            or any(p.suffix != ".yaml" for p in configs)):
        raise ValueError("prepared config unavailable")
    config_hashes = {p.name: review_draft._digest(_read(root, str(p.relative_to(root)))) for p in configs}
    plan_hash = _digest([PROFILE, receipt.binding.model_dump_json(), binding.model_dump_json(),
                        review_draft._digest(base_raw), cache[0].name,
                        review_draft._digest(tx_raw), review_draft._digest(map_raw)])
    request = execution.Request(job_id="analysis-" + source_id, target_id="local-desktop",
        target_kind="desktop", plan_sha256=plan_hash,
        config_sha256=_digest([PROFILE, config_hashes]),
        output_key=_digest([PROFILE, source_id, DRAFT]))
    return BoundAnalysis(root, source_id, source_sha256, request)


def _rebind(bound):
    return bind(bound.root, enabled=True, source_id=bound.source_id,
                source_sha256=bound.source_sha256)


def _no_output(bound):
    for name in (DRAFT, f"reviews/{STEM}_selected.txt", f"reviews/{STEM}.review.json"):
        path = bound.root / name
        if not safe_path(bound.root, path) or os.path.lexists(path):
            raise execution.Conflict("analysis output already exists or is blocked")


def submit(ledger: execution.Ledger, bound: BoundAnalysis) -> execution.Job:
    with staged_executor.fixture_lock(bound.root):
        if _rebind(bound) != bound:
            raise execution.Conflict("analysis inputs changed")
        try:
            existing = ledger.get(bound.request.job_id)
        except execution.Conflict:
            _no_output(bound)
        else:
            if existing.request != bound.request:
                raise execution.Conflict("analysis identifier already bound")
        return ledger.submit(bound.request)


def _snapshot(bound):
    if _rebind(bound) != bound:
        raise execution.Conflict("analysis inputs changed")
    snapshot = review_draft.read_draft(bound.root, STEM)
    if snapshot.recorded_source_id != "full:" + bound.source_sha256:
        raise execution.Conflict("analysis draft source mismatch")
    return snapshot


def result(ledger: execution.Ledger, bound: BoundAnalysis):
    """Only a successful, still-current ledger artifact may supply proposals."""
    job = ledger.get(bound.request.job_id)
    if job.request != bound.request or job.status != "success":
        raise execution.Conflict("analysis result not ready")
    snapshot = _snapshot(bound)
    if not snapshot.candidates or snapshot.draft_sha256 != job.artifact_sha256:
        raise execution.Conflict("analysis draft changed")
    return snapshot


def worker_once(ledger: execution.Ledger, bound: BoundAnalysis, *, stop=None) -> execution.Job:
    """One explicit coordinator tick. Never invoked by an HTTP request."""
    def preflight():
        if _rebind(bound) != bound:
            raise execution.Conflict("analysis inputs changed")
        _no_output(bound)

    def validated_digest():
        snapshot = _snapshot(bound)
        return snapshot.draft_sha256 if snapshot.candidates else None

    return run_analysis_job(ledger, request=bound.request, lock_root=bound.root,
        preflight=preflight, validated_digest=validated_digest,
        argv=(sys.executable, "-m", "autoreels.orchestr.local_analysis",
              str(bound.root), bound.source_id, bound.source_sha256,
              bound.request.plan_sha256, bound.request.config_sha256),
        timeout_sec=TIMEOUT_SECONDS, stop=stop)


def run_analysis_job(ledger, *, request, lock_root, preflight, validated_digest,
                     argv, timeout_sec, stop=None):
    """Shared trusted analysis lifecycle; callbacks/argv are internal only.

    The caller chooses a fixed adapter, validates all inputs and artifacts,
    and uses the appropriate existing workspace lock. Never call from HTTP.
    """
    now = lambda: time.monotonic_ns() // 1_000_000
    with staged_executor.fixture_lock(lock_root):
        job = ledger.get(request.job_id)
        if job.request != request:
            raise execution.Conflict("analysis request mismatch")
        if job.status in ("running", "cancelling"):
            return ledger.apply(job.request.job_id, job.revision, execution.abandon)
        if job.status == "success":
            if validated_digest() != job.artifact_sha256:
                raise execution.Conflict("analysis result changed")
            return job
        if job.status != "queued":
            return job
        if stop is not None and stop.is_set():
            return ledger.apply(job.request.job_id, job.revision, execution.cancel)
        try:
            if job.fence:
                raise execution.Conflict("analysis attempt already started")
            preflight()
        except Exception:
            return ledger.apply(job.request.job_id, job.revision, execution.quarantine_queued)
        job = ledger.apply(job.request.job_id, job.revision, execution.claim,
                           job.request.target_id, WORKER, now(), execution.MAX_LEASE_MS)
        fence = job.fence

        def check():
            current = ledger.get(job.request.job_id)
            t = now()
            if (current.request != request or current.status not in ("running", "cancelling")
                    or current.worker_id != WORKER or current.fence != fence
                    or current.expires_ms is None or t >= current.expires_ms):
                raise execution.Conflict("analysis worker lost lease")
            if current.cancel_requested:
                return True
            if stop is not None and stop.is_set():
                ledger.apply(current.request.job_id, current.revision, execution.cancel)
                return True
            if current.expires_ms - t <= 20_000:
                ledger.apply(current.request.job_id, current.revision, execution.renew,
                             WORKER, fence, t, execution.MAX_LEASE_MS)
            return False

        try:
            child = process_supervisor.supervise(
                argv, cwd=lock_root, timeout_sec=timeout_sec, stop_requested=check)
            check()
            current = ledger.get(job.request.job_id)
            if child.status in ("success", "cancelled") and current.cancel_requested:
                return ledger.apply(current.request.job_id, current.revision, execution.finish,
                                    WORKER, fence, now(), "cancelled")
            if child.status != "success":
                raise execution.Conflict("analysis process not confirmed")
            digest = validated_digest()
            check()
            current = ledger.get(job.request.job_id)
            if current.cancel_requested:
                return ledger.apply(current.request.job_id, current.revision, execution.finish,
                                    WORKER, fence, now(), "cancelled")
            if digest is None:
                return ledger.apply(current.request.job_id, current.revision, execution.finish,
                                    WORKER, fence, now(), "empty")
            return ledger.apply(current.request.job_id, current.revision, execution.finish,
                                WORKER, fence, now(), "success", digest)
        except Exception:
            current = ledger.get(job.request.job_id)
            if current.request == request and current.status in ("running", "cancelling"):
                return ledger.apply(current.request.job_id, current.revision, execution.abandon)
            raise


def _child(argv):
    # Fixed trusted child; no provider, render, archive or pull route.
    root, source_id, source_sha, plan_sha, config_sha = argv
    bound = bind(Path(root), enabled=True, source_id=source_id, source_sha256=source_sha)
    if (bound.request.plan_sha256, bound.request.config_sha256) != (plan_sha, config_sha):
        raise ValueError("analysis child inputs changed")
    _no_output(bound)
    from autoreels import __main__ as cli
    def forbidden(*args, **kwargs):
        raise RuntimeError("provider or side effect unavailable in synthetic analysis")
    for name in ("_make_pool", "build_pool", "get_backend", "_git_pull", "_archive_video", "cmd_render"):
        setattr(cli, name, forbidden)
    os.environ.pop("ARL_AUTOCUT_TRACE", None)
    return cli.cmd_autocut(STEM, root=bound.root, cache_dir=str(bound.root / "cache"),
                           check=False, clips=2, llm="none", scenario=False)


if __name__ == "__main__":
    if len(sys.argv) != 6:
        raise SystemExit(2)
    raise SystemExit(_child(sys.argv[1:]))
