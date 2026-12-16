import hashlib
import json
import sqlite3
from types import SimpleNamespace
import pytest
from autoreels.orchestr import owner_export_plan as p


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    root=tmp_path/"library"
    directory=root/"project"
    control=directory/"control"
    editor=directory/"editor"
    control.mkdir(parents=True)
    editor.mkdir()
    (control/"inputs").mkdir()
    (control/"config").mkdir()
    raw=b"generated source"
    digest=hashlib.sha256(raw).hexdigest()
    sid="local-"+"a"*32
    (control/"inputs"/(sid+".mp4")).write_bytes(raw)
    hashes={}
    for name in ("render.yaml","r0.yaml"):
        cfg=b"{}"
        (control/"config"/name).write_bytes(cfg)
        hashes[name]=hashlib.sha256(cfg).hexdigest()
    binding=dict(profile=p.policy.PROFILE,source_id=sid,source_sha256=digest,
                 size_bytes=len(raw),execution_enabled=False)
    (control/p.owner_export_source.RECEIPT).write_text(json.dumps(binding))
    (control/p.owner_context.RECEIPT).write_text(json.dumps(binding|{"config_sha256":hashes}))
    intent=SimpleNamespace(stem=sid,source_sha256=digest,source_size=len(raw))
    project=SimpleNamespace(directory=directory,control=control,editor=editor,
        receipt=SimpleNamespace(binding=SimpleNamespace(intent=intent)))
    monkeypatch.setattr(p.local_library,"verified_source",lambda *a,**kw:(project,None))
    with sqlite3.connect(editor/p.registered_editor.DB) as conn:
        conn.execute("CREATE TABLE editor_projects_v1(project_id TEXT)")
        conn.execute("INSERT INTO editor_projects_v1 VALUES ('project')")
    plan=b"synthetic immutable plan bytes"
    sha=hashlib.sha256(plan).hexdigest()
    manifest=SimpleNamespace(source=sid+".mp4",source_path="",source_hash_scheme="full",
        source_sha256=digest,reels=[SimpleNamespace(id="r01")])
    rev=SimpleNamespace(number=2,plan_sha256=sha,plan_bytes=plan,manifest=lambda:manifest)
    monkeypatch.setattr(p.editor_revisions,"Store",lambda *a,**kw:
        SimpleNamespace(current=lambda _:rev))
    def project_current(store,**kw):
        if kw["expected_revision"]!=2 or kw["expected_plan_sha256"]!=sha or kw["clip_uid"]!="clip":
            raise p.editor_revisions.Conflict("stale selection")
        return SimpleNamespace(plan=SimpleNamespace(planned_duration_s=12))
    monkeypatch.setattr(p.accepted_editor,"project_current",project_current)
    return root,control,sid,digest,sha,plan,manifest


def run(f,**changes):
    return p.freeze(f[0],**(dict(source_id=f[2],source_sha256=f[3],
        expected_revision=2,expected_plan_sha256=f[4],clip_uid="clip",enabled=True)|changes))


def test_freeze_exact_bytes_no_execution(prepared):
    f=prepared
    rec=run(f)
    assert rec["execution_enabled"] is False
    assert (f[1]/"reviews"/(f[2]+".review.json")).read_bytes()==f[5]
    assert json.loads((f[1]/p.RECEIPT).read_text())==rec
    with pytest.raises(p.execution.Conflict):
        run(f)


@pytest.mark.parametrize("changes",[{"expected_revision":1},{"clip_uid":"wrong"},
    {"expected_plan_sha256":"0"*64}])
def test_stale_selection_rejected(prepared,changes):
    with pytest.raises(p.editor_revisions.Conflict):
        run(prepared,**changes)
    assert not (prepared[1]/"reviews").exists()


def test_wrong_source_and_changed_config(prepared):
    f=prepared
    f[6].source_sha256="0"*64
    with pytest.raises(p.execution.Conflict):
        run(f)
    (f[1]/"config/r0.yaml").write_text("changed")
    with pytest.raises(p.execution.Conflict,match="configuration"):
        run(f)
    assert not (f[1]/"reviews").exists()


def test_disabled_and_changed_media(prepared):
    f=prepared
    with pytest.raises(ValueError):
        run(f,enabled=False)
    (f[1]/"inputs"/(f[2]+".mp4")).write_bytes(b"changed")
    with pytest.raises(p.execution.Conflict,match="source changed"):
        run(f)
    assert not (f[1]/p.RECEIPT).exists()
