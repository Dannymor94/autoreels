"""Private generated proposal and saved source preview; no browser path or CLI invocation."""
import sqlite3

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict

from . import (autocut_editor_bridge, autocut_policy, editor_revisions, ingest,
               registered_editor, review_draft, reviews)
from .plan_view import MAX_PLAN_BYTES, project_plan
from .pathguard import safe_path


class AutocutProposal(BaseModel):
    accepted: bool
    label: str
    title: str
    score: int
    duration_s: float
    proposal_sha256: str
    source_sha256: str
    plan_sha256: str


class AutocutSelection(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    label: str
    proposal_sha256: str


def _require(root, config):
    if config is None or config.profile!="autocut-v1":
        raise HTTPException(404,"Autocut pilot disabled")
    registered_editor._path(root,config)


def _proposal(root, config):
    _require(root,config)
    binding=config.binding
    if not ingest.verify_fixture_receipt(root,binding):
        raise ValueError("source binding unavailable")
    autocut_policy.require_render_plan(root)
    snapshot=review_draft.read_draft(root,binding.intent.stem)
    selection=review_draft.prepare_selection(root,snapshot,(config.proposal_label,))
    if (snapshot.recorded_source_id!="full:"+binding.intent.source_sha256
            or autocut_editor_bridge.proposal_identity(selection,config.initial_plan_sha256)!=config.proposal_sha256
            or review_draft._digest(review_draft._read(root,root/"reviews/v_selected.txt",
                  review_draft.MAX_DRAFT_BYTES))!=selection.sha256):
        raise ValueError("proposal changed")
    raw=review_draft._read(root,root/"reviews/v.review.json",MAX_PLAN_BYTES)
    if review_draft._digest(raw)!=config.initial_plan_sha256:
        raise ValueError("prepared plan changed")
    candidate=next(c for c in snapshot.candidates if c.label==config.proposal_label)
    plan,_=project_plan(raw,binding.intent.stem,"r01")
    return AutocutProposal(accepted=not registered_editor.awaiting_acceptance(root,config),
        label=candidate.label,title=candidate.title or candidate.label,score=candidate.score,
        duration_s=plan.planned_duration_s,proposal_sha256=config.proposal_sha256,
        source_sha256=binding.intent.source_sha256,plan_sha256=config.initial_plan_sha256)


def view(root,config):
    try:
        return _proposal(root,config)
    except (OSError,ValueError,sqlite3.Error,editor_revisions.Conflict,KeyError,StopIteration):
        raise HTTPException(409,"Autocut proposal unavailable or changed") from None


def accept(root,config,body):
    current=view(root,config)
    if (body.label,body.proposal_sha256)!=(current.label,current.proposal_sha256):
        raise HTTPException(409,"stale or unknown Autocut proposal")
    try:
        registered_editor.provision(root,config)
        return registered_editor.view(root,config)
    except (OSError,ValueError,sqlite3.Error,editor_revisions.Conflict,KeyError):
        raise HTTPException(409,"Autocut acceptance unavailable") from None


def source(root,config,revision,plan_sha256,clip_uid,request):
    try:
        if config is not None and config.profile=="local-pipeline-v1":
            registered_editor._path(root,config)
        else:
            _require(root,config)
        with registered_editor._store(root,config) as store:
            snap=registered_editor._snapshot(store,clip_uid,project=registered_editor.project_id(config))
            if (snap.revision,snap.plan_sha256,snap.clip_uid)!=(revision,plan_sha256,clip_uid):
                raise ValueError("stale preview")
        binding=config.binding
        path=root/"inputs"/binding.source_name
        if not safe_path(root,path) or not path.is_file() or path.stat().st_size!=binding.intent.source_size:
            raise ValueError("source unavailable")
        return reviews.versioned_media(path,binding.intent.source_sha256,request)
    except (OSError,ValueError,sqlite3.Error,editor_revisions.Conflict,KeyError):
        raise HTTPException(409,"saved preview unavailable or changed") from None
