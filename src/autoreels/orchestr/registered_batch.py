"""INT-08B/C: durable registered synthetic batch, one existing Ledger.

One explicitly configured batch slot, exclusive with the single-slot route.
No browser paths, gate names, arbitrary argv, source transfer or auto retry.
The frozen receipt records only identities, not a second job status store.
"""
from pathlib import Path
import sqlite3
import sys
import time

from fastapi import HTTPException
from pydantic import BaseModel,ConfigDict
from . import accepted_editor,editor_revisions,execution,registered_editor,registered_render as single,staged_executor
from . import pipeline_gateway
from .pathguard import safe_path
from .plan_view import project_plan,MAX_PLAN_BYTES
from .review_draft import _read
from .registered_runtime import snapshot

class BatchMemberView(single.ExportView):
    clip_alias: str | None


class Member(BaseModel):
    model_config=ConfigDict(strict=True,extra="forbid",frozen=True)
    clip: str
    command: single.ExportCommand
    request: execution.Request

class BatchReceipt(BaseModel):
    model_config=ConfigDict(strict=True,extra="forbid",frozen=True)
    members: tuple[Member,...]

def enabled(config):
    return config is not None and config.batch_mode and config.export_workspace is not None

def gate(clip):
    if clip not in tuple(f"r{i:02d}" for i in range(1,17)):
        raise ValueError("unsupported batch clip")
    return "ui-registered-batch-"+clip

def output(w,clip):
    p=w/"reels-out"/registered_editor.STEM/"_gate"/gate(clip)/(clip+".mp4")
    if not safe_path(w,p) or (p.exists() and not p.is_file()):
        raise ValueError("batch artifact path unavailable")
    return p

def _receipt(w,path):
    if not path.exists():
        return None
    r=BatchReceipt.model_validate_json(_read(w,path,32768))
    ms=r.members
    if not 2<=len(ms)<=16:
        raise ValueError("invalid batch size")
    for m in ms:
        single._validate(m.command)
        gate(m.clip)
        if (m.command.action!="start" or m.request.job_id!=m.command.op_id
                or m.request.plan_sha256!=m.command.plan_sha256
                or m.request.target_id!=registered_editor.TARGET or m.request.target_kind!="desktop"
                or (m.command.editor_revision,m.command.plan_sha256)!=(ms[0].command.editor_revision,ms[0].command.plan_sha256)):
            raise ValueError("invalid batch member identity")
    for values in ([m.clip for m in ms],[m.command.clip_uid for m in ms],[m.request.job_id for m in ms],
                   [m.request.output_key for m in ms]):
        if len(set(values))!=len(ms):
            raise ValueError("duplicate batch identity")
    return r

def _jobs(ledger,r):
    if r is None:
        return ()
    jobs=tuple(single._job(ledger,m) for m in r.members)
    if any(j is None for j in jobs) and not all(j is None for j in jobs):
        raise execution.Conflict("partial batch reservation")
    return jobs

def _row(command,status,job=None,ready=False,clip=None):
    return BatchMemberView(enabled=True,status=status,clip_alias=clip,op_id=command.op_id if command else None,
        editor_revision=command.editor_revision if command else None,
        plan_sha256=command.plan_sha256 if command else None,clip_uid=command.clip_uid if command else None,
        job_revision=job.revision if job else None,artifact_sha256=job.artifact_sha256 if job else None,
        artifact_ready=ready)

def _ready(w,m,j,config):
    if j is None or j.status!="success" or not single._source_valid(w,config):
        return False
    try:
        return pipeline_gateway._staged_file_identity(w,output(w,m.clip))[0]==j.artifact_sha256
    except (OSError,ValueError):
        return False

def _views(root,config,w,ledger,receipt_path,plan):
    r=_receipt(w,receipt_path)
    if r is None:
        if plan.exists() or (w/"reels-out"/registered_editor.STEM).exists() or not single._source_valid(w,config):
            return [_row(None,"preparation_unconfirmed")]
        with registered_editor._store(root,config) as store:
            rev=store.current(registered_editor.PROJECT)
            if not registered_editor._valid_clips(rev,config):
                raise ValueError("unsupported batch inventory")
            return [BatchMemberView(enabled=True,status="idle",clip_alias=alias,op_id=None,editor_revision=rev.number,
                plan_sha256=rev.plan_sha256,clip_uid=uid,job_revision=None,artifact_sha256=None,artifact_ready=False)
                for alias,uid in rev.clip_uids]
    return [_row(m.command,j.status if j else "preparation_unconfirmed",j,_ready(w,m,j,config),m.clip)
            for m,j in zip(r.members,_jobs(ledger,r))]

def view(root,config):
    if not enabled(config):
        return []
    try:
        w=single._workspace(root,config)
        _,db,receipt,plan,_=single._paths(w)
        with single._ledger(db) as ledger:
            return _views(root,config,w,ledger,receipt,plan)
    except (OSError,ValueError,sqlite3.Error,execution.Conflict,editor_revisions.Conflict):
        raise HTTPException(503,"registered batch unavailable") from None

def command(root,config,bodies):
    if not enabled(config):
        raise HTTPException(409,"registered batch disabled")
    try:
        if not 1<=len(bodies)<=16:
            raise ValueError("invalid batch size")
        for b in bodies:
            single._validate(b)
        w=single._workspace(root,config)
        control,db,receipt,plan,_=single._paths(w)
        with single._ledger(db,writable=True) as ledger:
            if all(b.action=="start" for b in bodies):
                if not 2<=len(bodies)<=16 or len({b.op_id for b in bodies})!=len(bodies) or len({b.clip_uid for b in bodies})!=len(bodies):
                    raise ValueError("distinct batch selections required")
                with staged_executor.fixture_lock(control):
                    r=_receipt(w,receipt)
                    if r is not None:
                        if tuple(bodies)!=tuple(m.command for m in r.members):
                            raise execution.Conflict("batch already reserved")
                        return _views(root,config,w,ledger,receipt,plan)
                    single._require_source(w,config)
                    if plan.exists() or (w/"reels-out"/registered_editor.STEM).exists():
                        raise execution.Conflict("batch preparation unconfirmed")
                    first=bodies[0]
                    if any((b.editor_revision,b.plan_sha256)!=(first.editor_revision,first.plan_sha256) for b in bodies):
                        raise ValueError("batch requires one revision")
                    with registered_editor._store(root,config,writable=True) as store:
                        rev=store.current(registered_editor.PROJECT)
                        if (rev.number,rev.plan_sha256)!=(first.editor_revision,first.plan_sha256) or not registered_editor._valid_clips(rev,config):
                            raise editor_revisions.Conflict("stale batch revision")
                        aliases={uid:alias for alias,uid in rev.clip_uids}
                        if any(b.clip_uid not in aliases for b in bodies):
                            raise editor_revisions.Conflict("unknown batch clip")
                        for b in bodies:
                            projected,_=project_plan(rev.plan_bytes,registered_editor.STEM,aliases[b.clip_uid])
                            if not 0<projected.planned_duration_s<=10:
                                raise ValueError("unsupported batch duration")
                        batch=accepted_editor.prepare_registered_batch(root,w,store,
                            project_id=registered_editor.PROJECT,source_binding=config.binding,
                            inventory=registered_editor.inventory(),workspace_target_id=registered_editor.TARGET,
                            initial_plan_sha256=config.initial_plan_sha256,expected_revision=first.editor_revision,
                            expected_plan_sha256=first.plan_sha256,
                            selections=tuple((b.clip_uid,b.op_id,gate(aliases[b.clip_uid])) for b in bodies))
                    r=BatchReceipt(members=tuple(Member(clip=it.bound.clip,command=b,request=it.bound.request)
                        for b,it in zip(bodies,batch.items)))
                    single._publish(w,receipt,r)
                    jobs=staged_executor.admit_fixture_batch(ledger,batch.bounds)
                    return [_row(m.command,j.status,j,clip=m.clip) for m,j in zip(r.members,jobs)]
            if len(bodies)!=1 or bodies[0].action!="cancel":
                raise ValueError("only individual cancellation supported")
            b=bodies[0]
            r=_receipt(w,receipt)
            pairs=list(zip(r.members,_jobs(ledger,r))) if r else []
            matches=[(m,j) for m,j in pairs if m.command.op_id==b.op_id]
            if len(matches)!=1:
                raise execution.Conflict("unknown batch member")
            m,j=matches[0]
            if (j is None or j.revision!=b.job_revision or
                (b.editor_revision,b.plan_sha256,b.clip_uid)!=(m.command.editor_revision,m.command.plan_sha256,m.command.clip_uid)):
                raise execution.Conflict("stale batch member")
            ledger.apply(j.request.job_id,j.revision,execution.cancel)
            return _views(root,config,w,ledger,receipt,plan)
    except (execution.Conflict,editor_revisions.Conflict):
        raise HTTPException(409,"registered batch conflict") from None
    except ValueError:
        raise HTTPException(422,"invalid or unavailable batch") from None
    except (OSError,sqlite3.Error):
        raise HTTPException(503,"registered batch unavailable") from None

def _quarantine(ledger,j):
    current=ledger.get(j.request.job_id)
    if current.status=="queued":
        ledger.apply(current.request.job_id,current.revision,execution.quarantine_queued)
    elif current.status in ("running","cancelling"):
        ledger.apply(current.request.job_id,current.revision,execution.abandon)

def worker_once(root,config,stop=None):
    w=single._workspace(root,config)
    control,db,receipt,plan,_=single._paths(w)
    lock=control/"worker"
    if not safe_path(w,lock) or not lock.is_dir():
        raise ValueError("worker lock not provisioned")
    with staged_executor.fixture_lock(lock),single._ledger(db,writable=True) as ledger:
        r=_receipt(w,receipt)
        jobs=_jobs(ledger,r)
        if r is None or all(j is None for j in jobs):
            return False
        blocked=False
        for m,j in zip(r.members,jobs):
            j=ledger.get(j.request.job_id)
            if stop is not None and stop.is_set():
                # Never claim another member during explicit shutdown.
                if j.status=="queued" and j.fence==0:
                    ledger.apply(j.request.job_id,j.revision,execution.cancel)
                elif j.status in ("running","cancelling","queued"):
                    with staged_executor.fixture_lock(w):
                        _quarantine(ledger,j)
                continue
            if not blocked and _ready(w,m,j,config):
                continue
            if blocked or j.status!="queued" or j.fence!=0:
                with staged_executor.fixture_lock(w):
                    _quarantine(ledger,j)
                blocked=True
                continue
            try:
                single._require_source(w,config)
                raw=_read(w,plan,MAX_PLAN_BYTES)
                projected,_=project_plan(raw,registered_editor.STEM,m.clip)
                if projected.revision_sha256!=m.request.plan_sha256 or not 0<projected.planned_duration_s<=10:
                    raise ValueError("frozen batch plan changed")
                bound=staged_executor.bind_registered_fixture(w,source_binding=config.binding,
                    inventory=registered_editor.inventory(),workspace_target_id=registered_editor.TARGET,
                    accepted_plan_sha256=m.request.plan_sha256,job_id=m.request.job_id,clip=m.clip,gate=gate(m.clip))
                if bound.request!=m.request:
                    raise execution.Conflict("frozen batch request changed")
                _,ffmpeg,ffprobe=snapshot(w)
                if stop is not None and stop.is_set():
                    current=ledger.get(j.request.job_id)
                    if current.status=="queued" and current.fence==0:
                        ledger.apply(current.request.job_id,current.revision,execution.cancel)
                    continue
                result=staged_executor.run_supervised_bound(ledger,bound,worker_id="registered-batch-worker",
                    clock_ms=lambda:time.monotonic_ns()//1_000_000,
                    fixture_argv=(sys.executable,"-m","autoreels.orchestr.registered_render_child",str(w),m.clip),
                    verify=lambda p:single._validate_artifact(p,projected.planned_duration_s,ffmpeg,ffprobe),timeout_sec=60,
                    shutdown_requested=stop.is_set if stop is not None else None)
                blocked=not _ready(w,m,result,config)
            except Exception:
                with staged_executor.fixture_lock(w):
                    _quarantine(ledger,j)
                blocked=True
        return True

def worker_loop(root,config,stop):
    if not enabled(config):
        return
    while True:
        if worker_once(root,config,stop):
            return
        if stop.wait(0.25):
            # Recheck once after the server has stopped accepting requests.
            worker_once(root,config,stop)
            return

def artifact(root,config,op_id,expected,request):
    if not enabled(config):
        raise HTTPException(409,"registered batch disabled")
    try:
        w=single._workspace(root,config)
        _,db,receipt,_,_=single._paths(w)
        with single._ledger(db) as ledger:
            r=_receipt(w,receipt)
            matches=[(m,j) for m,j in zip(r.members,_jobs(ledger,r)) if m.command.op_id==op_id] if r else []
            if len(matches)!=1:
                raise HTTPException(409,"batch artifact unavailable")
            m,j=matches[0]
            if j is None or j.artifact_sha256!=expected or not _ready(w,m,j,config):
                raise HTTPException(409,"batch artifact unavailable")
            p=output(w,m.clip)
        from .reviews import versioned_media
        return versioned_media(p,expected,request)
    except (OSError,ValueError,sqlite3.Error,execution.Conflict):
        raise HTTPException(503,"registered batch unavailable") from None
