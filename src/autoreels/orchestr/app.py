import json
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from starlette.responses import FileResponse

from .media import media_response, resolve_media_path
from . import catalog, clipinfo, manifests, module_settings, pipeline_gateway, pipeline_settings, plan_view, queue, render_targets, reviews, sourcemeta, synthetic_cut, synthetic_editor, synthetic_whole
from . import registered_editor, registered_render, registered_batch, registered_history, autocut_proposal, local_intake, local_analysis_http, local_library, local_library_control
from . import settings as _cfg  # read _cfg.settings at call time (tests swap it)
from .security import AccessBoundary
from .pathguard import safe_path

app = FastAPI(title="Авто-Рилс UI", version="1")
app.add_middleware(AccessBoundary)


# --- Response models ---

class HealthResponse(BaseModel):
    status: str
    root: str
    schema_version: int


class CapabilitiesResponse(BaseModel):
    source: str
    verdict_tags: list[str]


class SourceItem(BaseModel):
    stem: str
    display_name: str | None  # owner-given name; the folder keeps its stem
    clip_count: int  # distinct clips across main and all variants
    variant_names: list[str]
    poster_clip: str | None  # first clip — its poster is the source thumbnail
    poster_variant: str


class ProjectItem(SourceItem):
    status: Literal["unprocessed", "draft", "empty", "failed", "ready", "unknown"]
    detail: str
    can_review: bool


class SourceMetaIn(BaseModel):
    display_name: str | None


class SourceMetaOut(BaseModel):
    stem: str
    display_name: str | None


class ClipItem(BaseModel):
    clip: str
    variant: str
    size_bytes: int
    has_render_json: bool
    fingerprint: str | None
    duration_s: float | None
    title: str | None  # title plate (manifest title_overlay) or manifest reel title
    caption: str | None  # first line of r05.txt — publish caption with hashtags


# --- Helpers ---

def _thumbs_dir() -> Path:
    return _cfg.settings.root / "data" / "cache" / "ui" / "thumbs"


def _reels_dir() -> Path:
    return _cfg.settings.root / "reels-out"


def _iter_clips(stem: str) -> list[tuple[Path, str]]:
    """(resolved mp4, variant) for every valid clip of a stem.

    Uses resolve_media_path for EVERY file, so listing obeys exactly the same rules as playback:
    stem whitelist, clip-name regex (skips r01.ERROR.mp4), variant regex, symlink guard.
    Raises HTTPException(404) if the stem itself is not a valid source.
    """
    reels = _reels_dir()
    root = _cfg.settings.root
    if not safe_path(root, reels):
        raise HTTPException(404, "source unavailable")
    valid_stems = {d.name for d in reels.iterdir() if d.is_dir() and not d.is_symlink()} if reels.is_dir() else set()
    if stem not in valid_stems:
        raise HTTPException(status_code=404, detail="stem not found")
    stem_dir = reels / stem
    folders: list[tuple[Path, str]] = [(stem_dir, "")]
    gate_dir = stem_dir / "_gate"
    if gate_dir.is_dir() and not gate_dir.is_symlink():
        folders += [(vd, f"_gate/{vd.name}") for vd in sorted(gate_dir.iterdir()) if vd.is_dir() and not vd.is_symlink()]
    out: list[tuple[Path, str]] = []
    for folder, variant in folders:
        for mp4 in sorted(folder.glob("r*.mp4")):
            try:
                out.append((resolve_media_path(_cfg.settings.root, stem, mp4.stem, variant), variant))
            except HTTPException:
                continue
    return out


def _list_sources() -> list[SourceItem]:
    reels = _reels_dir()
    if not safe_path(_cfg.settings.root, reels) or not reels.is_dir():
        return []
    items = []
    for stem_dir in sorted(reels.iterdir()):
        if not stem_dir.is_dir() or stem_dir.is_symlink():
            continue
        found = _iter_clips(stem_dir.name)
        if found:
            # poster: the first clip id, main render if it exists, else its first variant
            first = min(found, key=lambda pv: (pv[0].stem, pv[1] != "", pv[1]))
            items.append(SourceItem(
                stem=stem_dir.name,
                display_name=sourcemeta.display_name(_cfg.settings.root, stem_dir.name),
                clip_count=len({p.stem for p, _ in found}),
                variant_names=sorted({v for _, v in found if v}),
                poster_clip=first[0].stem,
                poster_variant=first[1],
            ))
    return items


def _list_clips(stem: str) -> list[ClipItem]:
    items: list[ClipItem] = []
    found = _iter_clips(stem)  # validates the stem before anything else is read
    titles = manifests.reel_titles(_cfg.settings.root, stem)
    for mp4, variant in found:
        rj = mp4.with_suffix(".render.json")
        fp = None
        has_rj = rj.is_file() and not rj.is_symlink()
        if has_rj:
            try:
                fp = json.loads(rj.read_text(encoding="utf-8")).get("fingerprint")
            except Exception:
                pass
        items.append(ClipItem(
            clip=mp4.stem,
            variant=variant,
            size_bytes=mp4.stat().st_size,
            has_render_json=has_rj,
            fingerprint=fp,
            duration_s=clipinfo.duration_s(mp4),
            title=titles.get(mp4.stem),
            caption=clipinfo.caption(mp4),
        ))
    return items


# --- Routes ---

@app.get("/api/health", response_model=HealthResponse)
def health():
    return HealthResponse(status="ok", root="private" if _cfg.settings.private_origin else str(_cfg.settings.root), schema_version=1)


@app.get("/api/capabilities", response_model=CapabilitiesResponse)
def capabilities():
    return pipeline_gateway.capabilities()


def _library_scope(request: Request, source_id: str | None = None,
                   source_sha256: str | None = None):
    """Resolve each request independently; never use the last selected video."""
    s = _cfg.settings
    # Reject duplicate or partial selectors, including an empty value.
    if any(len(request.query_params.getlist(k)) > 1 for k in ("source_id", "source_sha256")):
        raise HTTPException(422, "ambiguous source identity")
    if source_id is None and source_sha256 is None:
        if s.local_library and request.method == "PUT":
            raise HTTPException(404, "explicit library source required")
        return None
    if not source_id or not source_sha256:
        raise HTTPException(422, "complete source identity required")
    if not s.local_library or s.local_library_model_dir is None:
        raise HTTPException(404, "library processing disabled")
    return local_library_control.recover(s.root, True, source_id=source_id,
        source_sha256=source_sha256, model_dir=s.local_library_model_dir)


def _analysis_context(scope):
    s = _cfg.settings
    if s.local_library:
        if scope is None:
            raise HTTPException(404, "explicit library source required")
        return scope
    return local_analysis_http.require(s.root, s.local_intake,
                                       getattr(app.state, "local_analysis", None))


@app.get("/api/local-analysis", response_model=local_analysis_http.LocalAnalysisView)
def local_analysis_view(scope=Depends(_library_scope)):
    return local_analysis_http.view(_analysis_context(scope))


@app.put("/api/local-analysis", response_model=local_analysis_http.LocalAnalysisView)
def local_analysis_start(body: local_analysis_http.LocalAnalysisStart, scope=Depends(_library_scope)):
    return local_analysis_http.start(_analysis_context(scope), body)


@app.get("/api/local-intake", response_model=local_intake.LocalIntakeView)
def local_intake_view():
    s = _cfg.settings
    if s.local_library:
        local_intake._tools()
        return local_intake._empty(True)
    return local_intake.view(s.root, s.local_intake)


@app.put("/api/local-intake", response_model=local_intake.LocalIntakeView)
async def local_intake_admit(name: str, request_id: str, request: Request):
    s = _cfg.settings
    if s.local_library:
        return (await local_library.admit(s.root, True, name, request_id, request)).view
    return await local_intake.admit(s.root, s.local_intake, name, request_id, request)


@app.get("/api/local-intake/preview")
def local_intake_preview(sha256: str, request: Request):
    s = _cfg.settings
    if s.local_library:
        raise HTTPException(404, "library preview requires source identity")
    return local_intake.preview(s.root, s.local_intake, sha256, request)


@app.get("/api/local-library", response_model=list[local_intake.LocalIntakeView])
def local_library_view(request_id: str | None = None):
    s = _cfg.settings
    if not s.local_library:
        raise HTTPException(404, "local library disabled")
    if request_id is not None and not local_intake._request_id(request_id):
        raise HTTPException(422, "invalid request identity")
    return [p.view for p in local_library.projects(s.root, True)
            if request_id is None or p.request_id == request_id]


@app.get("/api/local-library/preview")
def local_library_preview(source_id: str, source_sha256: str, sha256: str, request: Request):
    s = _cfg.settings
    project = local_library.lookup(s.root, s.local_library, source_id=source_id,
                                   source_sha256=source_sha256)
    return local_intake.preview(project.intake, True, sha256, request)


@app.get("/api/jobs", response_model=queue.JobInventory)
def jobs():
    s = _cfg.settings
    return queue.inventory(s.root, s.synthetic_jobs)


@app.put("/api/jobs/{job_id}", response_model=queue.SyntheticJob)
def job_command(job_id: str, body: queue.JobCommand):
    s = _cfg.settings
    return queue.command(s.root, s.synthetic_jobs, job_id, body)


@app.get("/api/module-settings", response_model=module_settings.ModuleSettingsView)
def configured_modules(
    hook_rescue: module_settings.Choice | None = Query(default=None),
    filler_cut: module_settings.Choice | None = Query(default=None),
    two_shot: module_settings.Choice | None = Query(default=None),
    loudnorm: module_settings.Choice | None = Query(default=None),
    denoise: module_settings.Choice | None = Query(default=None),
    music: module_settings.Choice | None = Query(default=None),
):
    return pipeline_gateway.module_settings(_cfg.settings.root, {
        "hook_rescue": hook_rescue, "filler_cut": filler_cut, "two_shot": two_shot,
        "loudnorm": loudnorm, "denoise": denoise, "music": music,
    })


@app.get("/api/pipeline-settings", response_model=pipeline_settings.PipelineSettings)
def configured_settings(clips: int | None = Query(default=None, ge=1, le=1000),
                        profile: pipeline_settings.Profile | None = Query(default=None)):
    return pipeline_gateway.pipeline_settings(_cfg.settings.root, clips, profile)


@app.get("/api/render-targets", response_model=render_targets.RenderInventory)
def render_inventory():
    return pipeline_gateway.render_inventory()


@app.get("/api/projects", response_model=list[ProjectItem])
def projects():
    root = _cfg.settings.root
    rendered = [] if _reels_dir().is_symlink() else [item.model_dump() for item in _list_sources()]
    return catalog.list_projects(root, rendered)


@app.get("/api/sources", response_model=list[SourceItem])
def sources():
    return _list_sources()


@app.get("/api/sources/{stem}/clips", response_model=list[ClipItem])
def clips(stem: str):
    return _list_clips(stem)


@app.get("/api/clip-plan/{stem}/{clip}", response_model=plan_view.ClipPlanView)
def clip_plan(stem: str, clip: str):
    return plan_view.read_plan(_cfg.settings.root, stem, clip)


@app.get("/api/comparisons/{stem}/{clip}", response_model=reviews.ComparisonState)
def comparison_state(stem: str, clip: str, left: str, right: str):
    return reviews.compare(_cfg.settings.root, stem, clip, left, right)


@app.put("/api/comparisons/{stem}/{clip}", response_model=reviews.ComparisonState)
def save_comparison(stem: str, clip: str, left: str, right: str, body: reviews.ComparisonInput):
    return reviews.compare(_cfg.settings.root, stem, clip, left, right, body)


@app.get("/api/reviews/{stem}/{clip}", response_model=reviews.ReviewState)
def review_state(stem: str, clip: str, variant: str = Query(default="")):
    root = _cfg.settings.root
    path = resolve_media_path(root, stem, clip, variant)
    return reviews.get_state(root, path, stem, clip, variant)


@app.put("/api/reviews/{stem}/{clip}", response_model=reviews.ReviewState)
def save_review(stem: str, clip: str, body: reviews.ReviewInput, variant: str = Query(default="")):
    root = _cfg.settings.root
    path = resolve_media_path(root, stem, clip, variant)
    return reviews.save(root, path, stem, clip, variant, body)


@app.get("/api/media/{stem}/{clip}")
def media(stem: str, clip: str, request: Request, variant: str = Query(default=""),
          artifact: str | None = Query(default=None)):
    path = resolve_media_path(_cfg.settings.root, stem, clip, variant)
    if artifact is not None:
        return reviews.versioned_media(path, artifact, request)
    return media_response(path)


@app.get("/api/thumb/{stem}/{clip}")
def thumb(stem: str, clip: str, variant: str = Query(default="")):
    path = resolve_media_path(_cfg.settings.root, stem, clip, variant)
    cache = _thumbs_dir()
    if not safe_path(_cfg.settings.root, cache):
        raise HTTPException(404, "poster unavailable")
    jpg = clipinfo.poster(path, cache)
    if jpg is None:
        raise HTTPException(status_code=404, detail="poster unavailable")
    return FileResponse(jpg, media_type="image/jpeg", headers={"Cache-Control": "max-age=3600"})


@app.put("/api/sources/{stem}/meta", response_model=SourceMetaOut)
def set_source_meta(stem: str, body: SourceMetaIn) -> SourceMetaOut:
    if not _iter_clips(stem):
        raise HTTPException(404, "source unavailable")
    stored = sourcemeta.set_display_name(_cfg.settings.root, stem, body.display_name)
    return SourceMetaOut(stem=stem, display_name=stored)


def _full_control(scope=None):
    s=_cfg.settings
    if s.local_library:
        return scope
    control=getattr(app.state,"local_analysis",None)
    if s.registered_editor is None and type(control) is local_analysis_http.FullControl:
        return local_analysis_http.require(s.root,s.local_intake,control)
    return None


def _registered_context(scope=None):
    s=_cfg.settings
    control=_full_control(scope)
    return local_analysis_http.editor_context(control) if control is not None else (s.root,s.registered_editor)


@app.get("/api/registered-batch", response_model=list[registered_batch.BatchMemberView])
def registered_batch_view(scope=Depends(_library_scope)):
    root,config=_registered_context(scope)
    return registered_batch.view(root,config)


@app.put("/api/registered-batch", response_model=list[registered_batch.BatchMemberView])
def registered_batch_command(body: list[registered_render.ExportCommand], scope=Depends(_library_scope)):
    root,config=_registered_context(scope)
    return registered_batch.command(root,config,body)


@app.get("/api/registered-batch/artifact")
def registered_batch_artifact(artifact: str, op_id: str, request: Request, scope=Depends(_library_scope)):
    root,config=_registered_context(scope)
    return registered_batch.artifact(root,config,op_id,artifact,request)


@app.get("/api/registered-export", response_model=registered_render.ExportView)
def registered_export_view(scope=Depends(_library_scope)):
    root,config=_registered_context(scope)
    return registered_render.view(root,config)


@app.put("/api/registered-export", response_model=registered_render.ExportView)
def registered_export_command(body: registered_render.ExportCommand, scope=Depends(_library_scope)):
    root,config=_registered_context(scope)
    return registered_render.command(root,config,body)


@app.get("/api/registered-export/artifact")
def registered_export_artifact(artifact: str, request: Request, scope=Depends(_library_scope)):
    root,config=_registered_context(scope)
    return registered_render.artifact(root,config,artifact,request)


@app.get("/api/autocut-proposal", response_model=autocut_proposal.AutocutProposal)
def autocut_proposal_view(scope=Depends(_library_scope)):
    root,config=_registered_context(scope)
    return autocut_proposal.view(root,config)


@app.put("/api/autocut-proposal", response_model=registered_editor.RegisteredEditorView)
def autocut_proposal_accept(body: autocut_proposal.AutocutSelection, scope=Depends(_library_scope)):
    control=_full_control(scope)
    if control is not None:
        return local_analysis_http.accept_full(control,body)
    s = _cfg.settings
    return autocut_proposal.accept(s.root,s.registered_editor,body)


@app.get("/api/registered-editor/source")
def registered_source_preview(revision: int, plan_sha256: str, clip_uid: str, request: Request, scope=Depends(_library_scope)):
    root,config=_registered_context(scope)
    return autocut_proposal.source(root,config,revision,plan_sha256,clip_uid,request)


@app.get("/api/registered-editor", response_model=registered_editor.RegisteredEditorView)
def registered_editor_view(clip_uid: str | None = Query(None, max_length=64), scope=Depends(_library_scope)):
    root,config=_registered_context(scope)
    return registered_editor.view(root, config, clip_uid)


@app.put("/api/registered-editor", response_model=registered_editor.RegisteredEditorView)
def registered_editor_command(body: synthetic_editor.DemoCommand, scope=Depends(_library_scope)):
    root,config=_registered_context(scope)
    return registered_editor.command(root, config, body)


@app.put("/api/registered-editor/timeline", response_model=registered_editor.RegisteredEditorView)
def registered_timeline_command(body: registered_history.TimelineCommand, scope=Depends(_library_scope)):
    root,config=_registered_context(scope)
    return registered_editor.timeline_command(root,config,body)


@app.get("/api/synthetic-editor", response_model=synthetic_editor.DemoEditorView)
def synthetic_editor_view():
    s = _cfg.settings
    return synthetic_editor.view(s.root, s.synthetic_editor)


@app.put("/api/synthetic-editor", response_model=synthetic_editor.DemoEditorView)
def synthetic_editor_command(body: synthetic_editor.DemoCommand):
    s = _cfg.settings
    return synthetic_editor.command(s.root, s.synthetic_editor, body)


@app.get("/api/synthetic-cut", response_model=synthetic_cut.CutDemoView)
def synthetic_cut_view():
    s = _cfg.settings
    return synthetic_cut.view(s.root,s.synthetic_editor)


@app.get("/api/synthetic-cut/graphic-preview", response_model=synthetic_cut.CutPreview)
def synthetic_graphic_preview(base_revision: int, base_plan_sha256: str, clip_uid: str, graphic: str):
    s = _cfg.settings
    return synthetic_cut.preview_graphic(s.root,s.synthetic_editor,base_revision,base_plan_sha256,clip_uid,graphic)


@app.get("/api/synthetic-cut/style-preview", response_model=synthetic_cut.CutPreview)
def synthetic_style_preview(base_revision: int, base_plan_sha256: str, clip_uid: str, style: str):
    s = _cfg.settings
    return synthetic_cut.preview_style(s.root,s.synthetic_editor,base_revision,base_plan_sha256,clip_uid,style)


@app.get("/api/synthetic-cut/subtitle-preview", response_model=synthetic_cut.CutPreview)
def synthetic_subtitle_preview(base_revision: int, base_plan_sha256: str, clip_uid: str,
                               number: int, replacement: str):
    s = _cfg.settings
    return synthetic_cut.preview_subtitle(s.root,s.synthetic_editor,base_revision,base_plan_sha256,clip_uid,number,replacement)


@app.put("/api/synthetic-cut", response_model=synthetic_cut.CutDemoView)
def synthetic_cut_command(body: synthetic_cut.CutCommand):
    s = _cfg.settings
    return synthetic_cut.command(s.root,s.synthetic_editor,body)

@app.get("/api/synthetic-whole", response_model=synthetic_whole.WholeView)
def synthetic_whole_view():
    s = _cfg.settings
    return synthetic_whole.view(s.root,s.synthetic_editor)


@app.put("/api/synthetic-whole", response_model=synthetic_whole.WholeView)
def synthetic_whole_command(body: synthetic_whole.WholeCommand):
    s = _cfg.settings
    return synthetic_whole.command(s.root,s.synthetic_editor,body)
