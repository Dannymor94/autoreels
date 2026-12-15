"""INT-05C: opt-in registered synthetic editor, never imports from HTTP."""
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict

from . import accepted_editor, editor_revisions as revisions, ingest, render_targets, registered_history
from .pathguard import safe_path
from . import autocut_policy
from .plan_view import ClipPlanView
from .synthetic_editor import DemoCommand, DemoEditorView, DemoWord, _event

PROJECT = "registered-editor-v1"
STEM = "REGISTERED_EDITOR"
TARGET = "registered-editor"
DB = ".ui-registered-editor.sqlite3"
MAX_REVISION = 100


class RegisteredEditorConfig(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    binding: ingest.SourceBinding
    initial_plan_sha256: revisions.Digest
    export_workspace: Path | None = None
    batch_mode: bool = False
    profile: Literal["fixture-v1", "autocut-v1", "local-pipeline-v1"] = "fixture-v1"
    proposal_label: str | None = None
    proposal_sha256: revisions.Digest | None = None


class RegisteredClipIdentity(BaseModel):
    clip_alias: str
    clip_uid: str


class UnknownClip(revisions.Conflict):
    pass


class RegisteredEditorView(DemoEditorView):
    plan: ClipPlanView | None
    word_indices: list[int]
    removable_windows: list[int]
    can_undo: bool
    can_redo: bool
    operations: list[str]
    project_id: str
    clips: list[RegisteredClipIdentity]
    undo_clip_uid: str | None
    redo_clip_uid: str | None
    undo_label: str | None
    redo_label: str | None


def inventory():
    return render_targets.RenderInventory(schema_version=1,modes=[],execution_enabled=True,
        targets=[render_targets.RenderTarget(target_id=TARGET,kind="desktop",
            platform="synthetic",availability="ready",authorized=True,
            adapter_version="fixture-v1",capabilities=["render"])])


def project_id(config):
    if config.profile in ("autocut-v1", "local-pipeline-v1"):
        from .autocut_editor_bridge import project_identity
        return project_identity(config.binding, config.initial_plan_sha256)
    return PROJECT


def stem(config):
    if config.profile == "local-pipeline-v1":
        return config.binding.intent.stem
    return autocut_policy.STEM if config.profile == "autocut-v1" else STEM


def _path(root, config):
    if (not root.is_absolute() or not root.is_dir() or root!=root.resolve()
            or config.binding.intent.stem!=stem(config) or config.binding.intent.target_id!=TARGET
            or config.binding.intent.target_kind!="desktop"
            or config.binding.adapter_version!="fixture-v1"):
        raise ValueError("invalid registered editor configuration")
    if config.profile == "autocut-v1" and (config.batch_mode or config.binding.intent.mode != "auto"
            or config.binding.intent.source_size > autocut_policy.MAX_SOURCE_BYTES
            or not config.proposal_label or config.proposal_sha256 is None):
        raise ValueError("invalid bounded Autocut configuration")
    if config.profile == "local-pipeline-v1":
        import re
        if (not re.fullmatch(r"local-[0-9a-f]{32}",config.binding.intent.stem)
                or config.batch_mode or config.binding.intent.mode!="auto"
                or config.binding.intent.source_size>64*1024**2
                or not config.proposal_label or config.proposal_sha256 is None):
            raise ValueError("invalid bounded local pipeline configuration")
    path=root/DB
    for p in (path,*(path.with_name(path.name+s) for s in ("-journal","-wal","-shm"))):
        if not safe_path(root,p) or (p.exists() and not p.is_file()):
            raise ValueError("registered editor storage unavailable")
    return path


def _valid_clips(rev,config):
    aliases=tuple(alias for alias,_ in rev.clip_uids)
    return (aliases==("r01",) if not config.batch_mode else
            2<=len(aliases)<=16 and aliases==tuple(f"r{i:02d}" for i in range(1,len(aliases)+1)))


def provision(root: Path, config: RegisteredEditorConfig):
    """Import exact prepared bytes; trusted bootstrap or explicit private proposal acceptance."""
    with closing(sqlite3.connect(_path(root,config),timeout=5)) as conn:
        store=revisions.Store(conn)
        rev=accepted_editor.import_registered_plan(root,store,project_id=project_id(config),
            source_binding=config.binding,inventory=inventory(),workspace_target_id=TARGET,
            accepted_plan_sha256=config.initial_plan_sha256)
        if not _valid_clips(rev,config):
            raise revisions.Conflict("unsupported registered clip inventory")
        return rev


@contextmanager
def _store(root,config,*,writable=False):
    path=_path(root,config)
    if not path.is_file() or not ingest.verify_fixture_receipt(root,config.binding):
        raise ValueError("registered editor not provisioned")
    mode="rw" if writable else "ro"
    with closing(sqlite3.connect(path.as_uri()+"?mode="+mode,uri=True,timeout=5)) as conn:
        store=revisions.Store(conn,initialize=False)
        project=project_id(config)
        initial=store._read(project,0)
        manifest=initial.manifest()
        if (initial.plan_sha256!=config.initial_plan_sha256
                or manifest.source!=config.binding.source_name or manifest.source_path
                or manifest.source_hash_scheme!="full"
                or manifest.source_sha256!=config.binding.intent.source_sha256
                or not _valid_clips(initial,config)
                or initial.clip_uids != tuple(
                    (r.id,revisions._sha(f"editor-v1:{project}:{initial.plan_sha256}:{r.id}".encode("ascii")))
                    for r in manifest.reels)):
            raise revisions.Conflict("registered initial identity changed")
        yield store


def _snapshot(store, selected_uid=None, *, project=PROJECT):
    """One read transaction binds inventory, selected plan and global history."""
    with store.conn:
        store.conn.execute("BEGIN")
        head=store.current(project)
        initial=store._read(project,0)
        aliases={uid:alias for alias,uid in initial.clip_uids}
        if (head.clip_uids!=initial.clip_uids or len(aliases)!=len(initial.clip_uids)
                or tuple(r.id for r in head.manifest().reels)!=tuple(a for a,_ in initial.clip_uids)):
            raise revisions.Conflict("registered clip inventory changed")
        uid=dict(initial.clip_uids)["r01"] if selected_uid is None else selected_uid
        if uid not in aliases:
            raise UnknownClip("unknown registered clip")
        history=registered_history.history(store,project)
        if len(history)!=head.number or head.number>MAX_REVISION or any(
                op.clip_uid not in aliases or op.project_id!=project for op in history):
            raise revisions.Conflict("registered history unavailable")
        undo,redo=registered_history.stacks(history)
        def text_event(number):
            op=history[number-1]
            return _event(number,op) if isinstance(op,revisions.Correction) and op.clip_uid==uid else None
        undo_op=history[undo[-1]-1] if len(undo)>1 else None
        redo_op=history[redo[-1]-1] if redo else None
        def label(op):
            return f"{aliases[op.clip_uid]}: {registered_history.label(op)}"
        projected=accepted_editor.project_current(store,project_id=project,clip_uid=uid,
            expected_revision=head.number,expected_plan_sha256=head.plan_sha256)
        reel=next(r for r in head.manifest().reels if r.id==aliases[uid])
        return RegisteredEditorView(enabled=True,revision=head.number,plan_sha256=head.plan_sha256,
            clip_uid=uid,words=[DemoWord(index=i,word=w.word,start=w.t0,end=w.t1)
                                for i,w in enumerate(reel.subtitles)],
            history=[_event(n,op) for n,op in reversed(list(enumerate(history,1)))
                     if isinstance(op,revisions.Correction) and op.clip_uid==uid],
            undo=text_event(undo[-1]) if undo_op else None,
            redo=text_event(redo[-1]) if redo_op else None,
            plan=projected.plan,word_indices=list(projected.word_indices),
            removable_windows=registered_history.removable_windows(head,uid),
            can_undo=undo_op is not None,can_redo=redo_op is not None,
            operations=[label(op) for op in reversed(history)],
            project_id=project,clips=[RegisteredClipIdentity(clip_alias=a,clip_uid=k) for a,k in initial.clip_uids],
            undo_clip_uid=undo_op.clip_uid if undo_op else None,redo_clip_uid=redo_op.clip_uid if redo_op else None,
            undo_label=label(undo_op) if undo_op else None,redo_label=label(redo_op) if redo_op else None)


def awaiting_acceptance(root,config):
    if config is None or config.profile!="autocut-v1":
        return False
    path=_path(root,config)
    if not path.is_file():
        raise ValueError("Autocut proposal store unavailable")
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=5)) as conn:
        return not revisions.Store(conn,initialize=False).has_project(project_id(config))


def view(root,config,selected_uid=None):
    if config is not None and config.profile=="autocut-v1":
        try:
            if awaiting_acceptance(root,config):
                config=None
        except (OSError,ValueError,sqlite3.Error,revisions.Conflict,KeyError):
            raise HTTPException(503,"Autocut proposal unavailable") from None
    if config is None:
        return RegisteredEditorView(enabled=False,revision=0,plan_sha256="",clip_uid="",
            words=[],history=[],undo=None,redo=None,plan=None,word_indices=[],removable_windows=[],
            can_undo=False,can_redo=False,operations=[],project_id="",clips=[],
            undo_clip_uid=None,redo_clip_uid=None,undo_label=None,redo_label=None)
    try:
        with _store(root,config) as store:
            return _snapshot(store,selected_uid,project=project_id(config))
    except UnknownClip:
        raise HTTPException(404,"unknown registered clip") from None
    except (OSError,ValueError,sqlite3.Error,revisions.Conflict,KeyError):
        raise HTTPException(503,"registered editor unavailable") from None


def command(root,config,body: DemoCommand):
    if config is None:
        raise HTTPException(409,"registered editor disabled")
    from .registered_runtime import plain_subtitle
    if body.action in ("edit","redo") and not plain_subtitle(body.replacement):
        raise HTTPException(422,"ASS control characters are not supported in a correction")
    try:
        op=revisions.Correction(project_id=project_id(config),**body.model_dump())
    except ValueError:
        raise HTTPException(422,"invalid editor operation") from None
    try:
        with _store(root,config,writable=True) as store:
            _snapshot(store,op.clip_uid,project=project_id(config))
            registered_history.apply(store,op,max_revision=MAX_REVISION)
            return _snapshot(store,op.clip_uid,project=project_id(config))
    except revisions.Conflict:
        raise HTTPException(409,"registered editor revision conflict") from None
    except ValueError:
        raise HTTPException(422,"invalid registered editor operation") from None
    except (OSError,sqlite3.Error,KeyError):
        raise HTTPException(503,"registered editor unavailable") from None


def timeline_command(root,config,body: registered_history.TimelineCommand):
    if config is None:
        raise HTTPException(409,"registered editor disabled")
    try:
        op=registered_history.TimelineOperation(project_id=project_id(config),**body.model_dump())
        with _store(root,config,writable=True) as store:
            _snapshot(store,op.clip_uid,project=project_id(config))
            registered_history.apply(store,op,max_revision=MAX_REVISION)
            return _snapshot(store,op.clip_uid,project=project_id(config))
    except revisions.Conflict:
        raise HTTPException(409,"registered editor revision conflict") from None
    except ValueError:
        raise HTTPException(422,"invalid registered timeline operation") from None
    except (OSError,sqlite3.Error,KeyError):
        raise HTTPException(503,"registered editor unavailable") from None
