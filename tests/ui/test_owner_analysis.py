import json
from types import SimpleNamespace
import pytest
from autoreels.orchestr import owner_analysis as a, owner_context as c
from autoreels.orchestr import owner_source_preflight as p, owner_resource_policy as policy
def setup(tmp_path, monkeypatch):
    root = tmp_path / "library"
    directory = root / "project"
    intake = directory / "intake"
    intake.mkdir(parents=True)
    project = SimpleNamespace(directory=directory,intake=intake,
        analysis=directory/"analysis",control=directory/"control",editor=directory/"editor")
    template = tmp_path / "config"
    template.mkdir()
    for name in ("render.yaml","r0.yaml"):
        (template/name).write_text("{}\n")
    monkeypatch.setattr(c.local_library,"lookup",lambda *a,**kw: project)
    monkeypatch.setattr(p,"inspect_source",lambda *a,**kw:
        p.CheckedSource("a","b",30.,policy.Budget(1024,2048)))
    return root,template,project




@pytest.fixture
def prepared(tmp_path, monkeypatch):
    root, template, project = setup(tmp_path, monkeypatch)
    c.prepare(root, source_id="a", source_sha256="b", template=template, enabled=True)
    model = tmp_path / "model"
    model.mkdir()
    bound = object()
    calls = []
    def bind(*args, **kwargs):
        calls.append("bind")
        return bound
    def fresh(value):
        assert value is bound
        calls.append("fresh")
    monkeypatch.setattr(a.local_pipeline, "bind", bind)
    monkeypatch.setattr(a.local_pipeline, "_fresh", fresh)
    return root, project, model, bound, calls


def invoke(prepared, **changes):
    root, _, model, _, _ = prepared
    return a.bind_candidate(root, **({"source_id":"a", "source_sha256":"b",
        "model_dir":model, "enabled":True} | changes))


def test_exact_context_binds_without_submission(prepared):
    assert invoke(prepared) is prepared[3]
    assert prepared[4] == ["bind", "fresh"]


@pytest.mark.parametrize("workspace", ["analysis", "control"])
def test_changed_config_rejected(prepared, workspace):
    project = prepared[1]
    (getattr(project,workspace)/"config/r0.yaml").write_text("changed: true")
    with pytest.raises(a.execution.Conflict):
        invoke(prepared)
    assert not prepared[4]


@pytest.mark.parametrize("change", [{"execution_enabled":True}, {"source_sha256":"c"},
    {"fps":31}, {"minimum_free_bytes":1}, {"profile":"fixture-v1"}])
def test_changed_receipt_rejected(prepared, change):
    path = prepared[1].control/c.RECEIPT
    record = json.loads(path.read_text())
    path.chmod(0o600)
    path.write_text(json.dumps(record | change))
    with pytest.raises(a.execution.Conflict):
        invoke(prepared)
    assert not prepared[4]


def test_disabled_and_nested_model_rejected(prepared):
    with pytest.raises(ValueError):
        invoke(prepared, enabled=False)
    with pytest.raises(ValueError):
        invoke(prepared, model_dir=prepared[0]/"model")
    assert not prepared[4]


def test_synthetic_receipt_rejected(prepared):
    (prepared[1].control/".local-control-v1.json").write_text("{}")
    with pytest.raises(ValueError):
        invoke(prepared)
    assert not prepared[4]
