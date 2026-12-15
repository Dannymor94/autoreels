from types import SimpleNamespace
import sqlite3

import pytest

from autoreels.orchestr import owner_context as c, owner_source_preflight as p
from autoreels.orchestr import owner_resource_policy as policy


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


def test_context_prepares_empty_stores_without_execution(tmp_path,monkeypatch):
    root,template,project=setup(tmp_path,monkeypatch)
    record=c.prepare(root,source_id="a",source_sha256="b",template=template,enabled=True)
    assert record["execution_enabled"] is False
    assert (project.control/c.RECEIPT).is_file()
    assert not (project.control/".local-control-v1.json").exists()
    assert (project.analysis/"config/render.yaml").read_bytes()==(template/"render.yaml").read_bytes()
    with sqlite3.connect(project.control/"jobs.sqlite") as db:
        assert db.execute("SELECT COUNT(*) FROM execution_jobs_v1").fetchone()[0]==0
    with sqlite3.connect(project.editor/c.registered_editor.DB) as db:
        assert db.execute("SELECT COUNT(*) FROM editor_projects_v1").fetchone()[0]==0
    with pytest.raises(c.execution.Conflict):
        c.prepare(root,source_id="a",source_sha256="b",template=template,enabled=True)


def test_failed_preflight_creates_no_context(tmp_path,monkeypatch):
    root,template,project=setup(tmp_path,monkeypatch)
    def fail(*a,**kw):
        raise ValueError("invalid input")
    monkeypatch.setattr(p,"inspect_source",fail)
    with pytest.raises(ValueError):
        c.prepare(root,source_id="a",source_sha256="b",template=template,enabled=True)
    assert not project.control.exists()
    assert not project.analysis.exists()


def test_interrupted_context_preserved(tmp_path,monkeypatch):
    root,template,project=setup(tmp_path,monkeypatch)
    project.analysis.mkdir()
    marker=project.analysis/"keep"
    marker.write_text("unchanged")
    with pytest.raises(c.execution.Conflict):
        c.prepare(root,source_id="a",source_sha256="b",template=template,enabled=True)
    assert marker.read_text()=="unchanged"
    assert not project.control.exists()


def test_disabled_and_symlink_config(tmp_path,monkeypatch):
    root,template,project=setup(tmp_path,monkeypatch)
    with pytest.raises(ValueError):
        c.prepare(root,source_id="a",source_sha256="b",template=template)
    (template/"extra.yaml").symlink_to(template/"r0.yaml")
    with pytest.raises(ValueError):
        c.prepare(root,source_id="a",source_sha256="b",template=template,enabled=True)
    assert not project.analysis.exists()
