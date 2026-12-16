"""Owner-profile render candidate, exercised only on generated media.

Trusted offline caller; no HTTP registration or owner-media authorization.
Reuse the existing Ledger lifecycle and fixed CLI rendering entry point.
"""
from pathlib import Path
import hashlib
import json
import os
import re
import shutil
import sys

from autoreels.core.models import Manifest
from . import (autocut_policy, execution, local_analysis, owner_context,
               owner_export_plan, owner_export_source, owner_resource_policy as policy,
               pipeline_gateway, registered_render, registered_runtime, review_draft,
               staged_executor)
from .pathguard import safe_path
from .plan_view import MAX_PLAN_BYTES, project_plan

GATE = "ui-owner-export"


def bind(root: Path, stem: str):
    if not root.is_absolute() or root != root.resolve() or not root.is_dir():
        raise ValueError("canonical owner export workspace required")
    if not re.fullmatch(r"local-[0-9a-f]{32}", stem):
        raise ValueError("invalid owner source ID")
    if any(os.path.lexists(root/name) for name in
           (".ui-source-bindings-v1", ".local-control-v1.json")):
        raise ValueError("synthetic execution binding prohibited")
    def record(name):
        data = json.loads(review_draft._read(root,root/name,8192))
        if (data["profile"] != policy.PROFILE or data["source_id"] != stem
                or data["execution_enabled"] is not False):
            raise ValueError("owner receipt mismatch")
        return data
    source = record(owner_export_source.RECEIPT)
    plan = record(owner_export_plan.RECEIPT)
    context = record(owner_context.RECEIPT)
    digest = source["source_sha256"]
    size = source["size_bytes"]
    if (type(size) is not int or not 0 < size <= policy.MAX_SOURCE_BYTES
            or plan["source_sha256"] != digest or context["source_sha256"] != digest):
        raise ValueError("owner source identity mismatch")
    actual, signature = pipeline_gateway._staged_file_identity(root,root/"inputs"/(stem+".mp4"))
    if actual != digest or signature[2] != size:
        raise ValueError("owner source changed")
    hashes = {name: hashlib.sha256(raw).hexdigest()
              for name,raw in owner_context._configs(root/"config").items()}
    if hashes != plan["config_sha256"] or hashes != context["config_sha256"]:
        raise ValueError("owner render configuration changed")
    raw = review_draft._read(root,root/"reviews"/(stem+".review.json"),MAX_PLAN_BYTES)
    if hashlib.sha256(raw).hexdigest() != plan["plan_sha256"]:
        raise ValueError("owner plan changed")
    manifest = Manifest.model_validate_json(raw)
    if (manifest.source != stem+".mp4" or manifest.source_path
            or manifest.source_hash_scheme != "full" or manifest.source_sha256 != digest
            or len(manifest.reels)!=1 or manifest.reels[0].id!="r01"
            or not manifest.reels[0].planned):
        raise ValueError("unsupported owner render plan")
    reel = manifest.reels[0]
    if (reel.background_track is not None or reel.visual_layers()
            or any(not registered_runtime.plain_subtitle(w.word) for w in reel.subtitles)):
        raise ValueError("external assets or ASS controls not supported")
    view,_ = project_plan(raw,stem,"r01")
    if not 0 < view.planned_duration_s <= autocut_policy.MAX_CLIP_SECONDS:
        raise ValueError("owner clip duration out of bounds")
    runtime,ffmpeg,ffprobe = registered_runtime.snapshot(root)
    destination = root/"reels-out"/stem/"_gate"/GATE
    if not safe_path(root,destination):
        raise ValueError("unsafe owner output")
    config_sha = hashlib.sha256(json.dumps([source,plan,context,runtime,
        policy.RENDER_TIMEOUT_SECONDS,policy.MAX_OUTPUT_BYTES],sort_keys=True).encode()).hexdigest()
    request = execution.Request(job_id="owner-render-"+stem,target_id="local-desktop",
        target_kind="desktop",plan_sha256=plan["plan_sha256"],config_sha256=config_sha,
        output_key=hashlib.sha256(os.fsencode(str(destination))).hexdigest())
    return request,view.planned_duration_s,ffmpeg,ffprobe,destination/"r01.mp4"


def run_generated(ledger,root: Path,stem: str,*,enabled=False,stop=None):
    """Explicit test harness only; never called by the normal launcher."""
    if enabled is not True:
        raise ValueError("owner render candidate disabled")
    request,duration,ffmpeg,ffprobe,output = bind(root,stem)
    with staged_executor.fixture_lock(root):
        if bind(root,stem)[0]!=request or os.path.lexists(output.parent):
            raise execution.Conflict("owner stage already used or changed")
        ledger.submit(request)
    def preflight():
        if (bind(root,stem)[0]!=request or os.path.lexists(output.parent)
                or shutil.disk_usage(root).free < policy.FREE_FLOOR+policy.MAX_OUTPUT_BYTES):
            raise ValueError("owner render preflight failed")
    def validate():
        if bind(root,stem)[0]!=request:
            raise ValueError("owner render input changed")
        before=pipeline_gateway._staged_file_identity(root,output)
        # Keep the existing stricter 64 MiB/360x640 verification for first pilot.
        registered_render._validate_artifact(output,duration,ffmpeg,ffprobe,
            max_duration=autocut_policy.MAX_CLIP_SECONDS)
        if pipeline_gateway._staged_file_identity(root,output)!=before:
            raise ValueError("owner artifact changed")
        return before[0]
    return local_analysis.run_analysis_job(ledger,request=request,lock_root=root,
        preflight=preflight,validated_digest=validate,
        argv=(sys.executable,"-m","autoreels.orchestr.owner_render",str(root),stem,
              request.plan_sha256,request.config_sha256),
        timeout_sec=policy.RENDER_TIMEOUT_SECONDS,stop=stop)


def _child(root,stem,plan_sha,config_sha):
    request,_,ffmpeg,_,output=bind(root,stem)
    if (request.plan_sha256,request.config_sha256)!=(plan_sha,config_sha) or os.path.lexists(output.parent):
        raise ValueError("owner child inputs changed")
    from autoreels import __main__ as cli
    from autoreels.core.media_input import restrict_bound_source
    def forbidden(*args,**kwargs):
        raise RuntimeError("external provider or side effect unavailable")
    for name in ("_make_pool","build_pool","get_backend","_git_pull","_archive_video"):
        setattr(cli,name,forbidden)
    with restrict_bound_source(root/"inputs"/(stem+".mp4")):
        outputs=cli.cmd_render(root=root,ffmpeg=ffmpeg,
            _manifest_paths=[root/"reviews"/(stem+".review.json")],
            reels_filter="r01",gate_name=GATE,profile="h264",encoder="libx264",
            pull_first=False,archive_source=False,fallback=False,allow_stale=False,
            auto_recrop=False,_raise_on_failure=True,_registered_window_projection=True)
    if list(outputs)!=[output]:
        raise RuntimeError("unexpected owner output")


if __name__=="__main__":
    if len(sys.argv)!=5:
        raise SystemExit(2)
    _child(Path(sys.argv[1]),*sys.argv[2:])
