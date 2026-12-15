"""B2E: supervised full local analysis, still a trusted isolated adapter.

Same Ledger and process supervisor as prepared Autocut. No HTTP, normal
launcher, real-media authority or implicit remote service. Workspace and
installed model are provisioned by a trusted caller, not the browser.
"""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys

from autoreels.core import state
from autoreels.core.models import Manifest, Transcript
from autoreels.cloud.transcribe import transcript_identity
from autoreels.local.align import LOCAL_MMS_WEIGHTS, transcript_identity as alignment_identity
from autoreels.local.prosody import load_prosody
from autoreels.cloud.plan import load_alignment
from . import execution, local_analysis, local_intake, local_transcription, review_draft, staged_executor
from .pathguard import safe_path

PROFILE = "local-offline-analysis-v2"
TIMEOUT_SECONDS = 3600


@dataclass(frozen=True)
class BoundPipeline:
    root: Path
    workspace: Path
    control: Path
    model_dir: Path
    source_id: str
    source_sha256: str
    language: str
    request: execution.Request


def _file_digest(root, path):
    if not safe_path(root, path) or not path.is_file():
        raise ValueError("unsafe analysis input")
    before = path.stat()
    digest = state.file_sha256(path)
    after = path.stat()
    sig = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
    if sig(before) != sig(after) or not safe_path(root, path):
        raise ValueError("analysis input changed")
    return digest


def _identity(root, workspace, control, model_dir, source_id, source_sha256, language):
    if (language not in ("ru", "en") or
            any(not p.is_absolute() or p != p.resolve() or not p.is_dir()
                for p in (root, workspace, control, model_dir)) or
            len({root, workspace, control, model_dir}) != 4 or
            workspace.parent != root.parent or control.parent != root.parent):
        raise ValueError("trusted isolated analysis directories required")
    receipt, original = local_intake.verified_source(root, True, source_id=source_id,
                                                      source_sha256=source_sha256)
    if Path(receipt.filename).suffix.lower() != ".mp4" or local_intake._format(original) != "mov":
        raise ValueError("analysis currently requires MP4")
    configs = workspace / "config"
    if not safe_path(workspace, configs) or not configs.is_dir():
        raise ValueError("trusted config required")
    files = sorted(configs.iterdir())
    if (not 2 <= len(files) <= 16 or
            not {"render.yaml", "r0.yaml"} <= {p.name for p in files} or
            any(p.suffix != ".yaml" for p in files)):
        raise ValueError("unsupported analysis config")
    config_hashes = {p.name: review_draft._digest(
        review_draft._read(workspace, p, review_draft.MAX_INPUT_BYTES)) for p in files}
    models = sorted(model_dir.iterdir())
    if (not 4 <= len(models) <= 32 or
            not {"model.bin", "config.json", "tokenizer.json", LOCAL_MMS_WEIGHTS} <= {p.name for p in models} or
            any(not safe_path(model_dir, p) or not p.is_file() for p in models) or
            sum(p.stat().st_size for p in models) > 16 * 1024**3):
        raise ValueError("complete local model required")
    model_hashes = {p.name: _file_digest(model_dir, p) for p in models}
    digest = local_analysis._digest
    return execution.Request(job_id="pipeline-" + source_id, target_id="local-desktop",
        target_kind="desktop",
        plan_sha256=digest([PROFILE, receipt.binding.model_dump_json(), str(workspace)]),
        config_sha256=digest([PROFILE, language, str(model_dir), config_hashes, model_hashes]),
        output_key=digest([PROFILE, source_id, str(workspace)]))


def bind(root: Path, workspace: Path, control: Path, *, enabled: bool,
         source_id: str, source_sha256: str, model_dir: Path, language: str = "ru"):
    if enabled is not True:
        raise ValueError("full local analysis disabled")
    request = _identity(root, workspace, control, model_dir, source_id, source_sha256, language)
    return BoundPipeline(root, workspace, control, model_dir, source_id, source_sha256, language, request)


def _verify(bound):
    current = bind(bound.root, bound.workspace, bound.control, enabled=True,
                   source_id=bound.source_id, source_sha256=bound.source_sha256,
                   model_dir=bound.model_dir, language=bound.language)
    if current != bound:
        raise execution.Conflict("full analysis identity changed")


def _fresh(bound):
    _verify(bound)
    if sorted(p.name for p in bound.workspace.iterdir()) != ["config"]:
        raise execution.Conflict("full analysis workspace is not fresh")


def submit(ledger, bound):
    with staged_executor.fixture_lock(bound.control):
        _verify(bound)
        try:
            job = ledger.get(bound.request.job_id)
        except execution.Conflict:
            _fresh(bound)
        else:
            if job.request != bound.request:
                raise execution.Conflict("full analysis identifier already bound")
        return ledger.submit(bound.request)


def _validated(bound, *, verify_inputs=True):
    """Validate output records. Full input verification is the default.

    The metadata-only path is solely for displaying an already validated
    Ledger result, never for accepting, executing or consuming media.
    """
    if verify_inputs:
        _verify(bound)
    source_view = local_intake.view(bound.root, True)
    if ((source_view.source_id, source_view.source_sha256) != (bound.source_id, bound.source_sha256)
            or source_view.size_bytes is None):
        raise execution.Conflict("analysis source receipt changed")
    work, stem = bound.workspace, bound.source_id
    staged = work / "inputs" / (stem + ".mp4")
    if (not safe_path(work, staged) or not staged.is_file()
            or staged.stat().st_size != source_view.size_bytes):
        raise execution.Conflict("analysis source copy unavailable")
    def read(path):
        return review_draft._read(work, path, review_draft.MAX_INPUT_BYTES)
    base = read(work / "manifests" / (stem + ".json"))
    manifest = Manifest.model_validate_json(base)
    tx_paths = sorted((work / "cache").glob("*.transcript.json"))
    if len(tx_paths) != 1:
        raise ValueError("analysis transcript ambiguous")
    tx_raw = read(tx_paths[0])
    tx = Transcript.model_validate_json(tx_raw)
    if (manifest.source != stem + ".mp4" or manifest.source_path or manifest.reels
            or manifest.source_hash_scheme != "full"
            or manifest.source_sha256 != bound.source_sha256
            or tx.source_sha256 != bound.source_sha256
            or tx.provider != "faster_whisper" or tx.model != str(bound.model_dir)
            or manifest.transcript_params_key != transcript_identity(tx)
            or (verify_inputs and _file_digest(work, staged) != bound.source_sha256)
            or os.path.lexists(work / "reviews" / (stem + ".review.json"))):
        raise ValueError("analysis output identity mismatch")
    draft_path = work / "reviews" / (stem + "_auto_m56.txt")
    if not tx.words:
        if os.path.lexists(draft_path):
            raise ValueError("silent analysis has unexpected draft")
        return None, None
    speech = read(work / "transcripts" / (stem + ".speechmap.json"))
    alignment_path = work / "transcripts" / (stem + ".align.json")
    prosody_path = work / "transcripts" / (stem + ".prosody.json")
    alignment = read(alignment_path)
    prosody = read(prosody_path)
    al = load_alignment(alignment_path, bound.source_sha256)
    if (al is None or al.get("source_sha256") != bound.source_sha256
            or al.get("transcript") != alignment_identity(tx.words)
            or al.get("failed_chunks")
            or load_prosody(prosody_path, bound.source_sha256, al) is None
            or json.loads(prosody).get("source_sha256") != bound.source_sha256):
        raise ValueError("analysis alignment or prosody mismatch")
    needed = [w for w in tx.words if any(c.isalpha() for c in w.word) and not any(c.isdigit() for c in w.word)]
    keys = {round(w["t0"] * 1000) for w in al["words"] if w.get("start") is not None}
    if needed and sum(round(w.t0 * 1000) in keys for w in needed) / len(needed) < 0.9:
        raise ValueError("analysis alignment coverage below 90%")
    thought = read(work / "transcripts" / (stem + ".map.json"))
    if (json.loads(speech).get("source_sha256") != bound.source_sha256
            or json.loads(thought).get("source_sha256") != bound.source_sha256
            or json.loads(thought).get("transcript_key") != manifest.transcript_params_key):
        raise ValueError("analysis map identity mismatch")
    snapshot = review_draft.read_draft(work, stem)
    if snapshot.recorded_source_id != "full:" + bound.source_sha256:
        raise ValueError("analysis draft source mismatch")
    if not snapshot.candidates:
        return None, snapshot
    digest = local_analysis._digest([bound.request.model_dump_json(),
        *[review_draft._digest(raw) for raw in (base, tx_raw, speech, alignment, prosody, thought)],
        snapshot.draft_sha256])
    return digest, snapshot


def result(ledger, bound):
    job = ledger.get(bound.request.job_id)
    if job.request != bound.request or job.status != "success":
        raise execution.Conflict("full analysis result not ready")
    digest, snapshot = _validated(bound)
    if digest is None or digest != job.artifact_sha256:
        raise execution.Conflict("full analysis result changed")
    return snapshot


def result_for_view(ledger, bound):
    """Read the exact previously accepted artifact, without hashing weights/media.

    This is metadata inspection, not proof that the original, model or
    staged video still has its verified bytes. The local receipt signature,
    staged path/size, bounded output record identities and Ledger digest
    must match. Every consuming action still calls result()/submit() and
    performs full verification; no new authority follows from this view.
    """
    job = ledger.get(bound.request.job_id)
    if job.request != bound.request or job.status != "success":
        raise execution.Conflict("full analysis result not ready")
    digest, snapshot = _validated(bound, verify_inputs=False)
    if digest is None or digest != job.artifact_sha256:
        raise execution.Conflict("full analysis output records changed")
    return snapshot


def worker_once(ledger, bound, *, stop=None):
    # The control lock is separate from the intake lock owned by the child.
    # Otherwise the child would conflict with its own supervisor.
    return local_analysis.run_analysis_job(ledger, request=bound.request,
        lock_root=bound.control, preflight=lambda: _fresh(bound),
        validated_digest=lambda: _validated(bound)[0],
        argv=(sys.executable, "-m", "autoreels.orchestr.local_pipeline",
              str(bound.root), str(bound.workspace), str(bound.control), str(bound.model_dir),
              bound.source_id, bound.source_sha256, bound.language,
              bound.request.plan_sha256, bound.request.config_sha256),
        timeout_sec=TIMEOUT_SECONDS, stop=stop)


def _child(argv):
    root, workspace, control, model, source_id, source_sha256, language, plan_sha, config_sha = argv
    bound = bind(Path(root), Path(workspace), Path(control), enabled=True,
                 source_id=source_id, source_sha256=source_sha256, model_dir=Path(model),
                 language=language)
    if (bound.request.plan_sha256, bound.request.config_sha256) != (plan_sha, config_sha):
        raise ValueError("full analysis child identity changed")
    _fresh(bound)
    from autoreels import __main__ as cli
    def forbidden(*args, **kwargs):
        raise RuntimeError("external provider or side effect unavailable")
    for name in ("_make_pool", "build_pool", "get_backend", "_git_pull", "_archive_video", "cmd_render"):
        setattr(cli, name, forbidden)
    os.environ.pop("ARL_AUTOCUT_TRACE", None)
    local_transcription.prepare_and_propose(bound.root, bound.workspace, enabled=True,
        source_id=bound.source_id, source_sha256=bound.source_sha256,
        model_dir=bound.model_dir, language=bound.language)
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 10:
        raise SystemExit(2)
    raise SystemExit(_child(sys.argv[1:]))
