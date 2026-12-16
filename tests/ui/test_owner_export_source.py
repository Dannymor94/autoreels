import hashlib
import json
from types import SimpleNamespace
import pytest
from autoreels.orchestrator import owner_export_source as e
from autoreels.orchestrator import owner_resource_policy as policy
from autoreels.orchestrator import owner_source_preflight as p
from autoreels.orchestrator import owner_context as c


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    root=tmp_path/"library"
    directory=root/"project"
    control=directory/"control"
    control.mkdir(parents=True)
    original=directory/"source.bin"
    raw=b"generated fixture bytes"
    original.write_bytes(raw)
    digest=hashlib.sha256(raw).hexdigest()
    sid="local-"+"a"*32
    intent=SimpleNamespace(stem=sid,source_sha256=digest,source_size=len(raw))
    project=SimpleNamespace(directory=directory,control=control,
        receipt=SimpleNamespace(binding=SimpleNamespace(intent=intent)))
    record=dict(profile=policy.PROFILE,source_id=sid,source_sha256=digest,
                execution_enabled=False,fps=30.,minimum_free_bytes=4096)
    (control/c.RECEIPT).write_text(json.dumps(record))
    monkeypatch.setattr(e.local_library,"lookup",lambda *a,**kw: project)
    monkeypatch.setattr(e.local_library,"verified_source",lambda *a,**kw:(project,original))
    monkeypatch.setattr(p,"inspect_source",lambda *a,**kw:
        p.CheckedSource(sid,digest,30.,policy.Budget(1024,4096)))
    return root,project,original,raw,sid,digest


def run(f,enabled=True):
    return e.stage(f[0],source_id=f[4],source_sha256=f[5],enabled=enabled)


def test_stage_exact_bytes_without_execution(prepared):
    f=prepared
    result=run(f)
    control=f[1].control
    destination=control/"inputs"/(f[4]+".mp4")
    assert result["execution_enabled"] is False
    assert destination.read_bytes()==f[3]==f[2].read_bytes()
    assert destination.stat().st_ino!=f[2].stat().st_ino
    assert destination.stat().st_mode & 0o222 == 0
    assert json.loads((control/e.RECEIPT).read_text())==result
    assert not (control/".ui-source-bindings-v1").exists()
    with pytest.raises(e.execution.Conflict):
        run(f)


def test_disabled_and_synthetic_receipt(prepared):
    f=prepared
    with pytest.raises(ValueError):
        run(f,False)
    (f[1].control/".local-control-v1.json").write_text("{}")
    with pytest.raises(e.execution.Conflict):
        run(f)
    assert not (f[1].control/"inputs").exists()


def test_changed_bytes_retained_without_receipt(prepared):
    f=prepared
    f[2].write_bytes(b"changed")
    with pytest.raises(ValueError):
        run(f)
    assert not (f[1].control/e.RECEIPT).exists()
    assert f[2].read_bytes()==b"changed"
    assert (f[1].control/"inputs").is_dir()


def test_interrupted_stage_preserved(prepared):
    f=prepared
    folder=f[1].control/"inputs"
    folder.mkdir()
    marker=folder/"keep"
    marker.write_text("unchanged")
    with pytest.raises(e.execution.Conflict):
        run(f)
    assert marker.read_text()=="unchanged"
