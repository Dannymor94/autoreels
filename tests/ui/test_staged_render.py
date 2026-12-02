"""UI-204A: existing CLI render entry point, isolated bytes + mocked encoder."""
import hashlib
import shutil
from pathlib import Path

import pytest
import yaml

from autoreels import __main__ as cli
from autoreels.core.models import Crop, Manifest, Reel, SetupProfile
from autoreels.orchestr import pipeline_gateway as gateway


def digest(data):
    return hashlib.sha256(data).hexdigest()


def stage(root):
    for folder in ("config", "inputs", "reviews"):
        (root / folder).mkdir()
    repo = Path(__file__).resolve().parents[2]
    for name in ("render.yaml", "subtitles.yaml", "r0.yaml"):
        shutil.copyfile(repo / "config" / name, root / "config" / name)
    (root / "config" / "render.local.yaml").write_text(yaml.safe_dump({
        "role": "both", "speech_map": False, "music": {"enabled": False},
    }))
    source = root / "inputs" / "DEMO.mp4"
    source.write_bytes(b"synthetic-source")
    manifest = Manifest(
        source=source.name, source_sha256=digest(source.read_bytes()),
        duration_preset="shorts", run_key="synthetic",
        setup=SetupProfile(setup_id="s", crop=Crop(x=0, y=0, w=1080, h=1920),
                           frame=[1080, 1920], scale=[1080, 1920]),
        reels=[Reel(id=id, start=0.0, end=2.0, score=80, hook="h",
                    title="t", description="d") for id in ("r01", "r02")],
    )
    path = root / "reviews" / "DEMO.review.json"
    path.write_text(manifest.model_dump_json(), encoding="utf-8")
    return source, path


def test_staged_adapter_reuses_cli_and_preserves_source(monkeypatch, tmp_path):
    source, plan = stage(tmp_path)
    before = plan.read_bytes()
    calls = []

    def fail(*args, **kwargs):
        pytest.fail("unexpected side effect or external dependency")

    monkeypatch.setattr(cli, "_git_pull", fail)
    monkeypatch.setattr(cli, "_archive_video", fail)
    monkeypatch.setattr(cli, "_manifest_calibration_desync", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_resolve_cached_transcript", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_resolve_music_track", lambda *a, **k: None)
    monkeypatch.setattr(cli, "resolve_ffmpeg", lambda *a, **k: "synthetic-ffmpeg")
    def preflight(profile, encoder, cfg, **kwargs):
        assert profile == "h264" and encoder == "libx264"
        assert kwargs["fallback"] is False
        return profile, encoder
    monkeypatch.setattr(cli, "_preflight_encoder", preflight)
    monkeypatch.setattr(cli, "_stage_two_shot_auto", lambda *a, **k: None)
    def render(manifest, **kwargs):
        assert [r.id for r in manifest.reels] == ["r02"]
        assert kwargs["profile"] == "h264" and kwargs["encoder"] == "libx264"
        out = kwargs["out_dir"] / "r02.mp4"
        out.parent.mkdir(parents=True)
        out.write_bytes(b"synthetic-output")
        calls.append(out)
        return [out]
    monkeypatch.setattr(cli, "render_crop", render)
    result, sha = gateway.render_staged_clip(
        tmp_path, stem="DEMO", clip="r02", gate="ui-test",
        plan_sha256=digest(before), run_render=cli.cmd_render,
    )
    assert result == tmp_path / "reels-out" / "DEMO" / "_gate" / "ui-test" / "r02.mp4"
    assert sha == digest(b"synthetic-output")
    assert calls == [result]
    assert source.read_bytes() == b"synthetic-source" and plan.read_bytes() == before
    assert not (tmp_path / "inputs-archive").exists()
    assert not (result.parent / "r01.mp4").exists()
    with pytest.raises(ValueError, match="gate"):
        gateway.render_staged_clip(tmp_path, stem="DEMO", clip="r02", gate="ui-test",
                                   plan_sha256=digest(before), run_render=fail)


def test_staged_adapter_rejects_stale_or_missing_inputs(tmp_path):
    source, plan = stage(tmp_path)
    before = plan.read_bytes()
    def fail(**kwargs):
        pytest.fail("render must not be called")
    args = dict(stem="DEMO", clip="r01", gate="ui-test",
                plan_sha256=digest(before), run_render=fail)
    with pytest.raises(ValueError, match="stale plan"):
        gateway.render_staged_clip(tmp_path, **{**args, "plan_sha256":"a"*64})
    with pytest.raises(ValueError, match="unsupported"):
        gateway.render_staged_clip(tmp_path, **{**args, "clip":"r99"})
    source.write_bytes(b"changed")
    with pytest.raises(ValueError, match="source mismatch"):
        gateway.render_staged_clip(tmp_path, **args)
    assert not (tmp_path / "reels-out").exists()


def test_staged_adapter_does_not_accept_missing_or_wrong_result(tmp_path):
    _, plan = stage(tmp_path)
    args = dict(stem="DEMO", clip="r01", gate="ui-test",
                plan_sha256=digest(plan.read_bytes()))
    for output in ([], [tmp_path / "unrelated.mp4"]):
        with pytest.raises(RuntimeError, match="exact clip"):
            gateway.render_staged_clip(tmp_path, **args, run_render=lambda **k: output)


def test_legacy_render_archive_default_unchanged():
    import inspect
    assert inspect.signature(cli.cmd_render).parameters["archive_source"].default is True


def test_staged_media_hashing_streams_source_and_result(tmp_path, monkeypatch):
    source, plan = stage(tmp_path)
    # The source spans more than two hashing chunks. Do not read any MP4
    # into a single bytes object in the gateway.
    source.write_bytes(b"0123456789" * 250_000)
    expected_source = digest(source.read_bytes())
    manifest = Manifest.model_validate_json(plan.read_bytes())
    plan.write_text(manifest.model_copy(update={"source_sha256":expected_source}).model_dump_json())
    plan_sha = digest(plan.read_bytes())
    original = Path.read_bytes

    def forbid_media_read(self):
        if self.suffix == ".mp4":
            pytest.fail("whole-file media read")
        return original(self)

    monkeypatch.setattr(Path, "read_bytes", forbid_media_read)

    def fake(**kwargs):
        out = tmp_path / "reels-out/DEMO/_gate/ui-stream/r01.mp4"
        out.parent.mkdir(parents=True)
        out.write_bytes(b"out" * 800_000)
        return [out]

    out, sha = gateway.render_staged_clip(tmp_path, stem="DEMO", clip="r01",
        gate="ui-stream", plan_sha256=plan_sha, run_render=fake)
    assert sha == digest(b"out" * 800_000)
    assert gateway._staged_file_identity(tmp_path, source)[0] == expected_source
    assert out.stat().st_size == 2_400_000


def test_staged_input_replacement_and_empty_artifact_rejected(tmp_path):
    source, plan = stage(tmp_path)
    plan_sha = digest(plan.read_bytes())

    def replace_same_bytes(**kwargs):
        data = source.read_bytes()
        new = source.with_suffix(".tmp")
        new.write_bytes(data)
        new.replace(source)
        out = tmp_path / "reels-out/DEMO/_gate/ui-replaced/r01.mp4"
        out.parent.mkdir(parents=True)
        out.write_bytes(b"out")
        return [out]

    with pytest.raises(RuntimeError, match="staged input changed"):
        gateway.render_staged_clip(tmp_path, stem="DEMO", clip="r01",
            gate="ui-replaced", plan_sha256=plan_sha, run_render=replace_same_bytes)

    def empty(**kwargs):
        out = tmp_path / "reels-out/DEMO/_gate/ui-empty/r01.mp4"
        out.parent.mkdir(parents=True)
        out.touch()
        return [out]

    with pytest.raises(RuntimeError, match="empty bytes"):
        gateway.render_staged_clip(tmp_path, stem="DEMO", clip="r01",
            gate="ui-empty", plan_sha256=plan_sha, run_render=empty)


def test_bound_executor_rejects_config_drift_before_claim(tmp_path):
    pytest.importorskip("fcntl")
    import sqlite3
    from contextlib import closing
    from autoreels.orchestr import execution, staged_executor
    _, plan = stage(tmp_path)
    bound = staged_executor.bind(tmp_path, job_id="j1", target_id="local",
                                 stem="DEMO", clip="r01", gate="ui-bind")
    assert bound.request.plan_sha256 == digest(plan.read_bytes())
    with closing(sqlite3.connect(tmp_path / "jobs.sqlite")) as c:
        ledger = execution.Ledger(c)
        job = ledger.submit(bound.request)
        (tmp_path / "config" / "render.local.yaml").write_text("role: both\n")
        with pytest.raises(execution.Conflict, match="config changed"):
            staged_executor.run_bound(ledger, bound, worker_id="w", clock_ms=lambda: 0,
                run_render=lambda **k: pytest.fail("unexpected render"), verify=lambda p: None)
        assert ledger.get("j1") == job


def test_bound_executor_validation_and_expiry_hold_reservation(tmp_path):
    pytest.importorskip("fcntl")
    import sqlite3
    from contextlib import closing
    from autoreels.orchestr import execution, staged_executor
    stage(tmp_path)
    bound = staged_executor.bind(tmp_path, job_id="j1", target_id="local",
                                 stem="DEMO", clip="r01", gate="ui-bound")
    def fake(**kwargs):
        out = tmp_path / "reels-out/DEMO/_gate/ui-bound/r01.mp4"
        out.parent.mkdir(parents=True)
        out.write_bytes(b"synthetic-output")
        return [out]
    def fail(_):
        raise ValueError("not decodable")
    with closing(sqlite3.connect(tmp_path / "jobs.sqlite")) as c:
        ledger = execution.Ledger(c)
        ledger.submit(bound.request)
        with pytest.raises(ValueError, match="not decodable"):
            staged_executor.run_bound(ledger, bound, worker_id="w", clock_ms=lambda:0,
                                      run_render=fake, verify=fail)
        j = ledger.get("j1")
        assert j.status == "running" and j.artifact_sha256 is None
        j = ledger.apply("j1", j.revision, execution.expire, execution.MAX_LEASE_MS)
        assert j.status == "reconcile"
        conflicting = staged_executor.bind(tmp_path, job_id="j2", target_id="local",
                                           stem="DEMO", clip="r02", gate="ui-bound")
        with pytest.raises(execution.Conflict, match="reserved"):
            ledger.submit(conflicting.request)
        with pytest.raises(execution.Conflict):
            staged_executor.run_bound(ledger, bound, worker_id="w2", clock_ms=lambda:60001,
                                      run_render=lambda **k: pytest.fail("duplicate"), verify=lambda p:None)


def test_fixture_lock_serializes_cooperating_executor(tmp_path):
    import sys
    from autoreels.orchestr import execution, staged_executor
    if sys.platform == "win32":
        pytest.skip("fixture lock POSIX only")
    with staged_executor.fixture_lock(tmp_path):
        with pytest.raises(execution.Conflict, match="busy"):
            with staged_executor.fixture_lock(tmp_path):
                pytest.fail("second lock acquired")
    with staged_executor.fixture_lock(tmp_path):
        assert (tmp_path / ".ui-staged-executor.lock").is_file()


@pytest.mark.parametrize("cancel", [True, False])
def test_bound_executor_does_not_accept_cancelled_or_expired_result(tmp_path, cancel):
    pytest.importorskip("fcntl")
    import sqlite3
    from contextlib import closing
    from autoreels.orchestr import execution, staged_executor
    stage(tmp_path)
    bound = staged_executor.bind(tmp_path, job_id="j1", target_id="local",
                                 stem="DEMO", clip="r01", gate="ui-final")
    now = [0]
    with closing(sqlite3.connect(tmp_path / "jobs.sqlite")) as c:
        ledger = execution.Ledger(c)
        ledger.submit(bound.request)
        def fake(**kwargs):
            out = tmp_path / "reels-out/DEMO/_gate/ui-final/r01.mp4"
            out.parent.mkdir(parents=True)
            out.write_bytes(b"synthetic-output")
            return [out]
        def verify(_):
            if cancel:
                current = ledger.get("j1")
                ledger.apply("j1", current.revision, execution.cancel)
            else:
                now[0] = execution.MAX_LEASE_MS
        j = staged_executor.run_bound(ledger, bound, worker_id="w",
                    clock_ms=lambda:now[0], run_render=fake, verify=verify)
        assert j.status == ("cancelled" if cancel else "reconcile")
        assert j.artifact_sha256 is None
        assert (tmp_path / "reels-out/DEMO/_gate/ui-final/r01.mp4").is_file()



def test_restart_quarantines_after_actual_controller_crash(tmp_path):
    pytest.importorskip("fcntl")
    import sqlite3
    import subprocess
    import sys
    from contextlib import closing
    from autoreels.orchestr import execution, staged_executor

    source, plan = stage(tmp_path)
    bound = staged_executor.bind(tmp_path, job_id="crash", target_id="local",
                                 stem="DEMO", clip="r01", gate="ui-crash")
    db = tmp_path / "crash.sqlite"
    with closing(sqlite3.connect(db)) as c:
        queued = execution.Ledger(c).submit(bound.request)
    # A real child controller exits without finally handlers after claiming.
    # An interrupted output is deliberately left in the gate. No owner media.
    code = """
import os, sqlite3, sys
from pathlib import Path
from autoreels.orchestr import execution, staged_executor
root = Path(sys.argv[1])
ledger = execution.Ledger(sqlite3.connect(root / "crash.sqlite"))
with staged_executor.fixture_lock(root):
    j = ledger.get("crash")
    ledger.apply("crash", j.revision, execution.claim, "local", "old-worker", 900000, 60000)
    out = root / "reels-out/DEMO/_gate/ui-crash/r01.mp4"
    out.parent.mkdir(parents=True)
    out.write_bytes(b"partial-output")
    os._exit(37)
"""
    result = subprocess.run([sys.executable, "-c", code, str(tmp_path)],
                            check=False, timeout=10)
    assert result.returncode == 37
    # Config/source drift must not make the recovery itself fail.
    (tmp_path / "config/render.local.yaml").write_text("role: both\n")
    partial = tmp_path / "reels-out/DEMO/_gate/ui-crash/r01.mp4"
    with closing(sqlite3.connect(db)) as c:
        ledger = execution.Ledger(c)
        interrupted = ledger.get("crash")
        assert interrupted.status == "running" and interrupted.revision > queued.revision
        with staged_executor.fixture_lock(tmp_path):
            with pytest.raises(execution.Conflict, match="busy"):
                staged_executor.recover_interrupted(ledger, bound)
        recovered = staged_executor.recover_interrupted(ledger, bound)
        assert recovered.status == "reconcile"
        assert recovered.request == bound.request and recovered.fence == interrupted.fence
        assert recovered.artifact_sha256 is None
        assert staged_executor.recover_interrupted(ledger, bound) == recovered
        with pytest.raises(execution.Conflict, match="reserved"):
            ledger.submit(bound.request.model_copy(update={"job_id":"duplicate"}))
        with pytest.raises(execution.Conflict):
            ledger.apply("crash", recovered.revision, execution.finish,
                         "old-worker", recovered.fence, 1, "success", "d"*64)
    assert partial.read_bytes() == b"partial-output"
    assert source.read_bytes() == b"synthetic-source"
    assert plan.is_file()


def test_bind_staged_source_exact_identity_no_writes(tmp_path, monkeypatch):
    from autoreels.orchestr import ingest, render_targets

    folder = tmp_path / "inputs"
    folder.mkdir()
    source = folder / "fresh.mp4"
    raw = b"synthetic-source-identity"
    source.write_bytes(raw)
    target = render_targets.RenderTarget(target_id="mac1", kind="desktop",
        platform="synthetic", availability="ready", authorized=True,
        adapter_version="fixture-v1", capabilities=["render"])
    inventory = render_targets.RenderInventory(schema_version=1, modes=[],
        targets=[target], execution_enabled=True)
    intent = ingest.SourceIntent(stem="fresh", source_sha256=digest(raw),
        source_size=len(raw), target_id="mac1", target_kind="desktop", mode="manual")
    before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))
    original_read = Path.read_bytes

    def no_whole_file(self):
        if self.suffix == ".mp4":
            pytest.fail("whole-file media read")
        return original_read(self)

    monkeypatch.setattr(Path, "read_bytes", no_whole_file)

    def bind(i=intent, inv=inventory, workspace="mac1"):
        return gateway.bind_staged_source(tmp_path, intent=i, inventory=inv,
                                          workspace_target_id=workspace)

    result = bind()
    assert result.intent == intent and result.source_name == "fresh.mp4"
    assert result.adapter_version == "fixture-v1" and bind() == result
    assert sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*")) == before
    for bad in (
        inventory.model_copy(update={"execution_enabled":False}),
        inventory.model_copy(update={"targets":[]}),
        inventory.model_copy(update={"targets":[target,target]}),
        inventory.model_copy(update={"targets":[target.model_copy(update={"authorized":False})]}),
        inventory.model_copy(update={"targets":[target.model_copy(update={"availability":"unverified"})]}),
    ):
        with pytest.raises(ValueError):
            bind(inv=bad)
    with pytest.raises(ValueError, match="workspace mismatch"):
        bind(workspace="other")
    with pytest.raises(ValueError, match="target unavailable"):
        bind(i=intent.model_copy(update={"target_kind":"remote"}))
    with pytest.raises(ValueError, match="source bytes mismatch"):
        bind(i=intent.model_copy(update={"source_size":len(raw)+1}))
    source.write_bytes(b"changed")
    with pytest.raises(ValueError, match="source bytes mismatch"):
        bind()
    source.write_bytes(raw)
    archive = tmp_path / "inputs-archive"
    archive.mkdir()
    (archive / source.name).write_bytes(raw)
    with pytest.raises(ValueError, match="already used or ambiguous"):
        bind()


def test_source_intent_rejects_paths_and_mobile_adapter(tmp_path):
    from pydantic import ValidationError
    from autoreels.orchestr import ingest, render_targets

    args = dict(stem="fresh", source_sha256="a"*64, source_size=1,
        target_id="phone1", target_kind="mobile", mode="auto")
    with pytest.raises(ValidationError):
        ingest.SourceIntent(**{**args, "stem":"../source"})
    with pytest.raises(ValidationError):
        ingest.SourceIntent(**{**args, "source_size":True})
    with pytest.raises(ValidationError):
        ingest.SourceIntent(**{**args, "source_sha256":"a"*32})
    intent = ingest.SourceIntent(**args)
    target = render_targets.RenderTarget(target_id="phone1", kind="mobile",
        platform="synthetic", availability="ready", authorized=True,
        adapter_version="fixture-v1", capabilities=["render"])
    inventory = render_targets.RenderInventory(schema_version=1, modes=[],
        targets=[target], execution_enabled=True)
    with pytest.raises(ValueError, match="mobile staging adapter unavailable"):
        gateway.bind_staged_source(tmp_path, intent=intent, inventory=inventory,
                                   workspace_target_id="phone1")


def test_fixture_registration_atomic_and_byte_idempotent(tmp_path):
    from autoreels.orchestr import catalog, ingest, render_targets, staged_executor, execution

    for folder in ("inputs", "incoming"):
        (tmp_path / folder).mkdir()
    raw = b"synthetic-fixture" * 100
    incoming = tmp_path / "incoming/fresh.mp4"
    incoming.write_bytes(raw)
    destination = tmp_path / "inputs/fresh.mp4"
    target = render_targets.RenderTarget(target_id="fixture1", kind="desktop",
        platform="synthetic", availability="ready", authorized=True,
        adapter_version="fixture-v1", capabilities=["render"])
    inventory = render_targets.RenderInventory(schema_version=1, modes=[],
        targets=[target], execution_enabled=True)
    intent = ingest.SourceIntent(stem="fresh", source_sha256=digest(raw),
        source_size=len(raw), target_id="fixture1", target_kind="desktop", mode="manual")

    def register(verify, inv=inventory):
        return gateway.register_fixture_source(tmp_path, intent=intent, inventory=inv,
            workspace_target_id="fixture1", verify=verify)

    def rejected(path):
        assert not destination.exists()
        assert path.read_bytes() == raw
        raise ValueError("decoder rejected")

    with pytest.raises(ValueError, match="decoder rejected"):
        register(rejected)
    assert list(destination.parent.iterdir()) == [] and incoming.read_bytes() == raw

    def changed(path):
        path.write_bytes(b"modified")
    with pytest.raises(ValueError, match="source bytes mismatch"):
        register(changed)
    assert list(destination.parent.iterdir()) == []

    def collision(path):
        destination.write_bytes(b"existing")
    with pytest.raises(ValueError, match="destination already exists"):
        register(collision)
    assert destination.read_bytes() == b"existing"
    destination.unlink()

    with staged_executor.fixture_lock(tmp_path):
        with pytest.raises(execution.Conflict, match="busy"):
            register(lambda p: None)

    verified = []
    def verify(path):
        assert path.read_bytes() == raw
        verified.append(path)
    bound = register(verify)
    assert bound.intent == intent and destination.read_bytes() == raw
    assert incoming.read_bytes() == raw and verified[0].suffix == ".tmp"
    assert catalog.list_projects(tmp_path, [])[0]["status"] == "unprocessed"
    assert register(verify) == bound and verified[-1] == destination
    assert list(destination.parent.iterdir()) == [destination]

    destination.write_bytes(b"existing")
    with pytest.raises(ValueError, match="source bytes mismatch"):
        register(verify)
    assert destination.read_bytes() == b"existing"
    unavailable = inventory.model_copy(update={"targets":[target.model_copy(update={"platform":"linux"})]})
    with pytest.raises(ValueError, match="synthetic desktop/remote"):
        register(verify, unavailable)


def test_fixture_batch_admission_and_partial_stop(tmp_path):
    import sqlite3
    from contextlib import closing
    from autoreels.orchestr import execution, staged_executor

    source, plan = stage(tmp_path)
    bounds = tuple(staged_executor.bind(tmp_path, job_id="job"+str(i), target_id="local",
        stem="DEMO", clip=f"r0{i}", gate=f"ui-batch-{i}") for i in (1, 2))
    calls = []

    with closing(sqlite3.connect(tmp_path / "batch.sqlite")) as db:
        ledger = execution.Ledger(db)
        invalid = staged_executor.bind(tmp_path, job_id="bad", target_id="local",
                                       stem="DEMO", clip="r99", gate="ui-bad")
        with pytest.raises(ValueError, match="unsupported batch plan"):
            staged_executor.admit_fixture_batch(ledger, (bounds[0], invalid))
        with pytest.raises(execution.Conflict, match="unknown job"):
            ledger.get("job1")
        gate = tmp_path / "reels-out/DEMO/_gate/ui-batch-2"
        gate.mkdir(parents=True)
        with pytest.raises(execution.Conflict, match="gate already exists"):
            staged_executor.admit_fixture_batch(ledger, bounds)
        with pytest.raises(execution.Conflict, match="unknown job"):
            ledger.get("job1")
        gate.rmdir()
        source_before, plan_before = source.read_bytes(), plan.read_bytes()

        def run_one(bound):
            calls.append(bound.clip)
            def render(**kwargs):
                out = bound.root / "reels-out" / bound.stem / "_gate" / bound.gate / (bound.clip + ".mp4")
                out.parent.mkdir(parents=True)
                out.write_bytes(b"fixture-" + bound.clip.encode())
                return [out]
            def verify(path):
                if bound.clip == "r02":
                    raise ValueError("decode rejected")
            return staged_executor.run_bound(ledger, bound, worker_id="worker",
                clock_ms=lambda:0, run_render=render, verify=verify)

        result = staged_executor.run_fixture_batch(ledger, bounds, run_one=run_one)
        assert [j.status for j in result.jobs] == ["success", "running"]
        assert result.blocked_job_id == "job2" and result.reason == "execution_unconfirmed"
        assert calls == ["r01", "r02"]
        replay = staged_executor.run_fixture_batch(ledger, bounds, run_one=run_one)
        assert replay.jobs == result.jobs and replay.reason == "not_queued"
        assert calls == ["r01", "r02"]
        first = tmp_path / "reels-out/DEMO/_gate/ui-batch-1/r01.mp4"
        first.write_bytes(b"changed")
        blocked = staged_executor.run_fixture_batch(ledger, bounds, run_one=run_one)
        assert blocked.blocked_job_id == "job1" and blocked.reason == "artifact_changed"
        assert calls == ["r01", "r02"]
        assert source.read_bytes() == source_before and plan.read_bytes() == plan_before


def test_fixture_admission_durable_exact_intent_and_interrupted_publish(tmp_path, monkeypatch):
    from autoreels.orchestr import ingest, render_targets
    import os
    for folder in ("inputs", "incoming"):
        (tmp_path / folder).mkdir()
    raw = b"synthetic durable source"
    incoming = tmp_path / "incoming/fresh.mp4"
    source = tmp_path / "inputs/fresh.mp4"
    incoming.write_bytes(raw)
    target = render_targets.RenderTarget(target_id="fixture1", kind="desktop",
        platform="synthetic", availability="ready", authorized=True,
        adapter_version="fixture-v1", capabilities=["render"])
    inv = render_targets.RenderInventory(schema_version=1, modes=[], targets=[target], execution_enabled=True)
    intent = ingest.SourceIntent(stem="fresh", source_sha256=digest(raw), source_size=len(raw),
                                 target_id="fixture1", target_kind="desktop", mode="auto")
    binding = ingest.SourceBinding(intent=intent, adapter_version="fixture-v1")
    def register(i=intent, inventory=inv):
        return gateway.register_fixture_source(tmp_path, intent=i, inventory=inventory,
            workspace_target_id="fixture1", verify=lambda p: p.read_bytes() == raw or pytest.fail("wrong bytes"))
    source.write_bytes(raw)
    with pytest.raises(ValueError, match="without binding"):
        register()
    source.unlink()
    real_link = os.link
    def interrupt(src, dst, **kw):
        if Path(dst) == source:
            raise OSError("simulated interruption after receipt")
        return real_link(src, dst, **kw)
    with monkeypatch.context() as m:
        m.setattr(os, "link", interrupt)
        with pytest.raises(OSError, match="simulated interruption"):
            register()
    assert not source.exists()
    assert ingest.verify_fixture_receipt(tmp_path, binding)
    with pytest.raises(ValueError, match="binding conflict"):
        register(intent.model_copy(update={"mode":"manual"}))
    assert register() == binding and source.read_bytes() == raw
    changed = target.model_copy(update={"adapter_version":"fixture-v2"})
    with pytest.raises(ValueError, match="binding conflict"):
        register(inventory=inv.model_copy(update={"targets":[changed]}))
    assert register() == binding
    assert incoming.read_bytes() == raw
    assert list(source.parent.iterdir()) == [source]


def test_registered_fixture_binds_accepted_plan_and_rechecks_receipt(tmp_path):
    import sqlite3
    from contextlib import closing
    from autoreels.orchestr import ingest, render_targets, execution, staged_executor

    source, plan = stage(tmp_path)
    raw, plan_raw = source.read_bytes(), plan.read_bytes()
    # Admit before the review manifest exists; review creation is separate.
    plan.unlink()
    (tmp_path / "incoming").mkdir()
    (tmp_path / "incoming/DEMO.mp4").write_bytes(raw)
    source.unlink()
    target = render_targets.RenderTarget(target_id="local", kind="desktop",
        platform="synthetic", availability="ready", authorized=True,
        adapter_version="fixture-v1", capabilities=["render"])
    inv = render_targets.RenderInventory(schema_version=1, modes=[], targets=[target], execution_enabled=True)
    intent = ingest.SourceIntent(stem="DEMO", source_sha256=digest(raw), source_size=len(raw),
        target_id="local", target_kind="desktop", mode="manual")
    binding = gateway.register_fixture_source(tmp_path, intent=intent, inventory=inv,
        workspace_target_id="local", verify=lambda p: None)
    plan.write_bytes(plan_raw)
    def bind(sha=digest(plan_raw), inventory=inv):
        return staged_executor.bind_registered_fixture(tmp_path, source_binding=binding,
            inventory=inventory, workspace_target_id="local", accepted_plan_sha256=sha,
            job_id="job1", clip="r01", gate="ui-registered")
    bound = bind()
    assert bound.source_binding == binding and bound.request.plan_sha256 == digest(plan_raw)
    old = staged_executor.bind(tmp_path, job_id="job1", target_id="local",
                              stem="DEMO", clip="r01", gate="ui-registered")
    assert old.request.config_sha256 != bound.request.config_sha256
    with pytest.raises(ValueError, match="accepted plan mismatch"):
        bind("0"*64)
    with pytest.raises(ValueError, match="desktop unavailable"):
        bind(inventory=inv.model_copy(update={"targets":[target.model_copy(update={"adapter_version":"v2"})]}))
    with closing(sqlite3.connect(tmp_path / "jobs.sqlite")) as db:
        ledger = execution.Ledger(db)
        job = ledger.submit(bound.request)
        receipt = ingest.fixture_receipt_path(tmp_path, binding)
        receipt.write_text(binding.model_copy(update={"adapter_version":"other"}).model_dump_json())
        with pytest.raises(ValueError, match="binding conflict"):
            staged_executor.run_bound(ledger, bound, worker_id="w", clock_ms=lambda:0,
                run_render=lambda **kwargs: pytest.fail("unexpected launch"), verify=lambda p: None)
        assert ledger.get("job1") == job
        receipt.write_text(binding.model_dump_json())
        source.write_bytes(b"changed")
        with pytest.raises(ValueError, match="source bytes changed"):
            bind()
        assert ledger.get("job1") == job


def test_int05a_registered_accepted_plan_enters_existing_editor_history(tmp_path):
    import sqlite3
    from contextlib import closing
    from autoreels.core.models import Word
    from autoreels.orchestr import ingest, render_targets, editor_revisions, accepted_editor

    source, plan = stage(tmp_path)
    raw = source.read_bytes()
    manifest = Manifest.model_validate_json(plan.read_bytes())
    first = manifest.reels[0].model_copy(update={"subtitles": [
        Word(word="ошипка", t0=0.1, t1=0.5)]})
    manifest = manifest.model_copy(update={"reels": [first, manifest.reels[1]]})
    plan_raw = manifest.model_dump_json().encode("utf-8")
    plan.unlink()
    source.unlink()
    (tmp_path / "incoming").mkdir()
    (tmp_path / "incoming/DEMO.mp4").write_bytes(raw)
    target = render_targets.RenderTarget(target_id="local", kind="desktop",
        platform="synthetic", availability="ready", authorized=True,
        adapter_version="fixture-v1", capabilities=["render"])
    inv = render_targets.RenderInventory(schema_version=1, modes=[],
        targets=[target], execution_enabled=True)
    intent = ingest.SourceIntent(stem="DEMO", source_sha256=digest(raw),
        source_size=len(raw), target_id="local", target_kind="desktop", mode="auto")
    binding = gateway.register_fixture_source(tmp_path, intent=intent, inventory=inv,
        workspace_target_id="local", verify=lambda p: None)
    plan.write_bytes(plan_raw)
    # A base Manifest may exist with different bytes. Only the accepted review
    # is imported; the legacy base and review files stay unchanged.
    (tmp_path / "manifests").mkdir()
    base = tmp_path / "manifests/DEMO.json"
    base.write_bytes(manifest.model_copy(update={"reels": []}).model_dump_json().encode())
    base_raw = base.read_bytes()

    with closing(sqlite3.connect(tmp_path / "editor.sqlite")) as db:
        store = editor_revisions.Store(db)
        def admit(sha=digest(plan_raw), inventory=inv):
            return accepted_editor.import_registered_plan(tmp_path, store,
                project_id="p1", source_binding=binding, inventory=inventory,
                workspace_target_id="local", accepted_plan_sha256=sha)
        with pytest.raises(ValueError, match="accepted plan changed"):
            admit("0"*64)
        assert not store.has_project("p1")
        rev = admit()
        assert rev.number == 0 and rev.plan_bytes == plan_raw
        uid = dict(rev.clip_uids)["r01"]
        op = editor_revisions.Correction(op_id="fix1", project_id="p1", clip_uid=uid,
            base_revision=0, base_plan_sha256=rev.plan_sha256, word_index=0,
            expected_text="ошипка", replacement="ошибка")
        corrected = store.correct(op)
        assert corrected.number == 1
        assert corrected.manifest().reels[0].subtitles[0].word == "ошибка"
        assert corrected.manifest().reels[0].subtitles[0].t0 == 0.1
        assert corrected.manifest().reels[1] == manifest.reels[1]
        def preview(revision):
            return accepted_editor.project_current(store, project_id="p1", clip_uid=uid,
                expected_revision=revision.number, expected_plan_sha256=revision.plan_sha256)
        view = preview(corrected)
        assert view.revision == 1 and view.plan_sha256 == corrected.plan_sha256
        assert view.word_indices == (0,) and [w.word for w in view.plan.words] == ["ошибка"]
        assert view.plan.words[0].source_start == 0.1
        with pytest.raises(editor_revisions.Conflict, match="stale editor projection"):
            preview(rev)
        assert admit() == corrected
        undo = op.model_copy(update={"op_id":"undo1", "action":"undo", "base_revision":1,
            "base_plan_sha256":corrected.plan_sha256, "expected_text":"ошибка", "replacement":"ошипка"})
        reverted = store.correct(undo)
        assert reverted.number == 2 and reverted.manifest() == manifest
        redo = op.model_copy(update={"op_id":"redo1", "action":"redo", "base_revision":2,
            "base_plan_sha256":reverted.plan_sha256})
        redone = store.correct(redo)
        assert redone.number == 3 and redone.manifest() == corrected.manifest()
        assert preview(redone).plan.words[0].word == "ошибка"
        assert preview(redone).clip_uid == view.clip_uid
        with pytest.raises(editor_revisions.Conflict, match="stale"):
            store.correct(op.model_copy(update={"op_id":"stale"}))
        plan.write_bytes(plan_raw + b"\n")
        with pytest.raises(ValueError, match="accepted plan changed"):
            admit()
        with pytest.raises(editor_revisions.Conflict, match="another initial revision"):
            admit(digest(plan.read_bytes()))
        plan.write_bytes(plan_raw)
        source.write_bytes(b"changed")
        with pytest.raises(ValueError, match="source bytes changed"):
            admit()
        source.write_bytes(raw)
        assert store.current("p1") == redone
        assert admit() == redone
    assert plan.read_bytes() == plan_raw and base.read_bytes() == base_raw
    assert source.read_bytes() == raw
    assert not (tmp_path / "reels-out").exists()
