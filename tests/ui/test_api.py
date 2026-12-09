import json
import os
from pathlib import Path

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient


@pytest.fixture()
def tmp_root(tmp_path):
    reels = tmp_path / "reels-out" / "DEMO"
    reels.mkdir(parents=True)
    gate = reels / "_gate" / "variant_b"
    gate.mkdir(parents=True)

    fake_mp4 = b"\x00" * 200

    for name in ("r01", "r02"):
        (reels / f"{name}.mp4").write_bytes(fake_mp4)
        (reels / f"{name}.render.json").write_text(json.dumps({"fingerprint": f"fp_{name}"}))
    (gate / "r01.mp4").write_bytes(fake_mp4)

    return tmp_path


@pytest.fixture()
def client(tmp_root):
    import autoreels.orchestr.settings as _s
    from autoreels.orchestr.settings import Settings
    _s.settings = Settings.from_env(root_override=str(tmp_root))

    from autoreels.orchestr.app import app
    return TestClient(app, base_url="http://127.0.0.1:8765", raise_server_exceptions=True)


def test_health(client, tmp_root):
    r = client.get("/api/health")
    assert r.status_code == 200
    data = r.json()
    assert data["status"] == "ok"
    assert data["schema_version"] == 1
    assert data["root"] == str(tmp_root.resolve())


def test_sources(client):
    r = client.get("/api/sources")
    assert r.status_code == 200
    stems = [s["stem"] for s in r.json()]
    assert "DEMO" in stems
    demo = next(s for s in r.json() if s["stem"] == "DEMO")
    assert demo["clip_count"] > 0


def test_clips(client):
    r = client.get("/api/sources/DEMO/clips")
    assert r.status_code == 200
    clips = [c["clip"] for c in r.json() if c["variant"] == ""]
    assert "r01" in clips


def test_clips_gate_variant(client):
    r = client.get("/api/sources/DEMO/clips")
    assert r.status_code == 200
    variants = [c["variant"] for c in r.json()]
    assert "_gate/variant_b" in variants


def test_clips_fingerprint(client):
    r = client.get("/api/sources/DEMO/clips")
    clips = {(c["clip"], c["variant"]): c for c in r.json()}
    assert clips[("r01", "")]["fingerprint"] == "fp_r01"


def test_range_206(client):
    r = client.get("/api/media/DEMO/r01", headers={"Range": "bytes=0-99"})
    assert r.status_code == 206
    assert len(r.content) == 100


def test_traversal_stem(client):
    r = client.get("/api/media/../x/r01")
    assert r.status_code == 404


def test_traversal_clip(client):
    r = client.get("/api/media/DEMO/../../etc/passwd")
    assert r.status_code == 404


def test_traversal_variant(client):
    r = client.get("/api/media/DEMO/r01?variant=_gate/../../x")
    assert r.status_code == 404


def test_symlink_outside(client, tmp_root):
    evil = tmp_path_factory = tmp_root.parent / "evil.mp4"
    evil.write_bytes(b"\x00" * 50)
    link = tmp_root / "reels-out" / "DEMO" / "r99.mp4"
    link.symlink_to(evil)
    r = client.get("/api/media/DEMO/r99")
    assert r.status_code == 404


def test_default_bind():
    from autoreels.orchestr.settings import Settings
    s = Settings.from_env()
    assert s.root.is_absolute()
    assert s.port == 8765


# --- added in U1-fix ---------------------------------------------------------

def test_each_test_gets_its_own_root(tmp_path):
    """Guard: the app must read settings at call time, not at import time."""
    import autoreels.orchestr.settings as _s
    from autoreels.orchestr.settings import Settings
    from autoreels.orchestr.app import app

    roots = [tmp_path / "a", tmp_path / "b"]
    for r in roots:
        (r / "reels-out").mkdir(parents=True)
        _s.settings = Settings.from_env(root_override=str(r))
        assert TestClient(app, base_url="http://127.0.0.1:8765").get("/api/health").json()["root"] == str(r.resolve())


def test_clips_listing_traversal_rejected(client, tmp_root):
    (tmp_root / "r09.mp4").write_bytes(b"secret")   # one level above reels-out
    for stem in ("%2E%2E", "..", "%2E%2E%2F%2E%2E"):
        assert client.get(f"/api/sources/{stem}/clips").status_code == 404


def test_error_files_not_listed(client, tmp_root):
    (tmp_root / "reels-out" / "DEMO" / "r01.ERROR.mp4").write_bytes(b"x")
    clips = [c["clip"] for c in client.get("/api/sources/DEMO/clips").json()]
    assert "r01.ERROR" not in clips
    src = client.get("/api/sources").json()[0]
    assert src["clip_count"] == 2


def test_symlink_outside_not_listed(client, tmp_root):
    evil = tmp_root.parent / "evil2.mp4"
    evil.write_bytes(b"\x00" * 50)
    (tmp_root / "reels-out" / "DEMO" / "r98.mp4").symlink_to(evil)
    clips = [c["clip"] for c in client.get("/api/sources/DEMO/clips").json()]
    assert "r98" not in clips


def test_render_inventory_is_read_only_and_has_no_assumed_worker(client, tmp_root, monkeypatch):
    from autoreels.orchestr import render_targets

    # Even environment values which look like a hostname or executor
    # configuration cannot invent a registered, authorized worker.
    monkeypatch.setenv("AUTOREELS_RENDER_TARGET", "gamebox")
    before = sorted(str(p.relative_to(tmp_root)) for p in tmp_root.rglob("*"))
    result = client.get("/api/render-targets")
    assert result.status_code == 200
    data = result.json()
    assert data == {
        "schema_version": 1,
        "modes": [
            {"kind": "desktop", "integration": "cli_adapter_pending"},
            {"kind": "remote", "integration": "cli_adapter_pending"},
            {"kind": "mobile", "integration": "device_spike_pending"},
        ],
        "targets": [],
        "execution_enabled": False,
    }
    assert render_targets.RenderInventory.model_validate(data) == render_targets.inventory()
    assert client.get("/api/render-targets").json() == data
    assert client.get("/api/capabilities").json()["source"] == "fallback"
    assert client.put("/api/render-targets", json={"target_id": "gamebox"}).status_code == 405
    assert sorted(str(p.relative_to(tmp_root)) for p in tmp_root.rglob("*")) == before



def test_pipeline_settings_use_validated_cli_config_without_writes(client, tmp_root, monkeypatch):
    import shutil
    import yaml
    from autoreels.core.config import load_r0_config, load_render_config

    config = tmp_root / "config"
    config.mkdir()
    repo = Path(__file__).resolve().parents[2] / "config"
    for name in ("r0.yaml", "render.yaml"):
        shutil.copyfile(repo / name, config / name)
    # Machine-local overlay is part of the CLI contract, but its paths aren't public.
    local = config / "render.local.yaml"
    local.write_text(yaml.safe_dump({"ffmpeg": "/secret/sentinel-ffmpeg", "role": "analyze",
                                    "audio_processing": {"denoise_enabled": True}}))
    r0 = load_r0_config(config / "r0.yaml")
    render = load_render_config(config / "render.yaml")
    before = {p.name: p.read_bytes() for p in config.iterdir()}
    monkeypatch.setenv("GROQ_API_KEY", "secret-sentinel-key")
    response = client.get("/api/pipeline-settings")
    assert response.status_code == 200
    data = response.json()
    assert data["analysis_status"] == data["render_status"] == "configured"
    assert data["analysis"]["base_clips"] == r0.autocut.clips
    assert data["analysis"]["clips_every_min"] == r0.autocut.clips_every_min
    assert data["analysis"]["target_sec"] == r0.autocut.target_sec
    assert data["analysis"]["label_min_sec"] == r0.min_duration
    assert data["render"]["width"] == render.scale[0]
    assert data["render"]["profile"] == render.encoder.profile
    assert data["render"]["role"] == "analyze"
    assert data["render"]["denoise_enabled"] is True
    assert "secret" not in response.text
    assert data["preview_status"] == "not_requested" and not data["execution_enabled"]
    preview = client.get("/api/pipeline-settings", params={"clips": 7, "profile": "h264"}).json()
    assert preview["preview_status"] == "valid"
    assert preview["draft_clips"] == 7 and preview["draft_profile"] == "h264"
    assert preview["analysis"] == data["analysis"] and preview["render"] == data["render"]
    assert client.get("/api/pipeline-settings?clips=0").status_code == 422
    assert client.get("/api/pipeline-settings?clips=1.5").status_code == 422
    assert client.get("/api/pipeline-settings?profile=arbitrary").status_code == 422
    assert {p.name: p.read_bytes() for p in config.iterdir()} == before
    assert not (tmp_root / "reviews").exists()


def test_pipeline_settings_fail_closed_when_missing_invalid_or_symlink(client, tmp_root):
    empty = client.get("/api/pipeline-settings?clips=5&profile=h264").json()
    assert empty["analysis_status"] == empty["render_status"] == "missing"
    assert empty["analysis"] is None and empty["render"] is None
    assert empty["preview_status"] == "blocked"
    assert empty["draft_clips"] is None and empty["draft_profile"] is None
    config = tmp_root / "config"
    config.mkdir()
    (config / "r0.yaml").write_text("bad: config")
    assert client.get("/api/pipeline-settings").json()["analysis_status"] == "invalid"
    (config / "render.local.yaml").symlink_to(tmp_root / "missing-secret")
    assert client.get("/api/pipeline-settings").json()["render_status"] == "blocked"
    (config / "r0.yaml").unlink()
    (config / "r0.yaml").symlink_to(tmp_root / "missing-secret")
    assert client.get("/api/pipeline-settings").json()["analysis_status"] == "blocked"



def test_module_settings_preview_is_read_only(client, tmp_root, monkeypatch):
    import shutil
    import yaml
    from autoreels.core.config import load_r0_config, load_render_config

    config = tmp_root / "config"
    config.mkdir()
    repo = Path(__file__).resolve().parents[2] / "config"
    for name in ("r0.yaml", "render.yaml"):
        shutil.copyfile(repo / name, config / name)
    (config / "render.local.yaml").write_text(yaml.safe_dump({
        "ffmpeg": "/private/sentinel", "music": {"enabled": False},
    }))
    before = {p.name: p.read_bytes() for p in config.iterdir()}
    monkeypatch.setenv("GROQ_API_KEY", "secret-sentinel-key")
    response = client.get("/api/module-settings")
    assert response.status_code == 200
    base = response.json()
    assert base["schema_version"] == 1 and base["status"] == "configured"
    assert not base["apply_enabled"] and base["invalidates"] == []
    rows = {r["module"]: r for r in base["modules"]}
    assert len(rows) == 6 and all(not r["available"] for r in rows.values())
    r0 = load_r0_config(config / "r0.yaml")
    render = load_render_config(config / "render.yaml")
    assert rows["hook_rescue"]["configured"] == r0.autocut.hook_clauses_autocut
    assert rows["filler_cut"]["configured"] == r0.montage.filler_cut
    assert rows["music"]["configured"] == render.music.enabled is False
    assert "sentinel" not in response.text
    result = client.get("/api/module-settings", params={
        "hook_rescue": "off" if rows["hook_rescue"]["configured"] else "on",
        "filler_cut": "off" if rows["filler_cut"]["configured"] else "on",
        "music": "on",
    }).json()
    assert result["invalidates"] == ["proposals", "plan", "render"]
    assert result["base_sha256"] == base["base_sha256"]
    assert not result["apply_enabled"]
    changed = {r["module"]: r for r in result["modules"]}
    assert changed["music"]["proposed"] is True
    assert changed["music"]["configured"] is False
    assert client.get("/api/module-settings").json() == base
    assert client.get("/api/module-settings?music=true").status_code == 422
    assert client.put("/api/module-settings", json={"music":"on"}).status_code == 405
    assert {p.name: p.read_bytes() for p in config.iterdir()} == before


def test_module_settings_fail_closed(client, tmp_root):
    empty = client.get("/api/module-settings?music=on").json()
    assert empty == {"schema_version":1,"status":"missing","modules":[],
                     "invalidates":[],"base_sha256":None,"apply_enabled":False}
    config = tmp_root / "config"
    config.mkdir()
    (config / "r0.yaml").write_text("bad: config")
    (config / "render.yaml").write_text("bad: config")
    assert client.get("/api/module-settings").json()["status"] == "invalid"
    (config / "render.local.yaml").symlink_to(tmp_root / "missing-secret")
    assert client.get("/api/module-settings").json()["status"] == "blocked"


def test_clip_plan_exact_revision_and_repeated_occurrences(client, tmp_root):
    import hashlib
    from autoreels.core.models import Crop, Manifest, Reel, SetupProfile, Word, make_segment, make_cold_open_segment
    directory = tmp_root / "manifests"
    directory.mkdir()
    path = directory / "DEMO.json"
    reel = Reel(id="r01", start=4, end=2, reordered=True, speed=2,
                segments=[make_segment(4, 6), make_segment(0, 2)],
                cold_open=make_cold_open_segment(4, 6), score=80, hook="h",
                title="test", description="test",
                subtitles=[Word(word="Первое", t0=0.5, t1=1.0),
                           Word(word="Хук", t0=4.5, t1=5.0),
                           Word(word="Вырезано", t0=3.0, t1=3.5)])
    manifest = Manifest(source="DEMO.mp4", source_path="/private/never-return",
        source_sha256="a"*64, source_hash_scheme="partial-p1",
        duration_preset="shorts", run_key="test",
        setup=SetupProfile(setup_id="s", crop=Crop(x=0,y=0,w=360,h=640),
                           frame=[360,640], scale=[360,640]), reels=[reel])
    path.write_text(manifest.model_dump_json(), encoding="utf-8")
    before = path.read_bytes()
    response = client.get("/api/clip-plan/DEMO/r01")
    assert response.status_code == 200
    view = response.json()
    assert view["revision_sha256"] == hashlib.sha256(before).hexdigest()
    assert view["recorded_source_id"] == "partial-p1:" + "a"*64
    assert view["planned_duration_s"] == 3
    assert [w["word"] for w in view["words"]] == ["Хук", "Хук", "Первое"]
    assert [w["plan_start"] for w in view["words"]] == [0.25, 1.25, 2.25]
    assert len({w["occurrence_id"] for w in view["words"]}) == 3
    assert "private" not in response.text and path.read_bytes() == before
    assert client.get("/api/clip-plan/DEMO/r01").json() == view
    path.write_text(manifest.model_copy(update={"reels":[reel.model_copy(update={"speed":1.0})]}).model_dump_json())
    changed = client.get("/api/clip-plan/DEMO/r01").json()
    assert changed["revision_sha256"] != view["revision_sha256"] and changed["clip_ref"] != view["clip_ref"]
    path.write_text(manifest.model_copy(update={"reels":[reel,reel]}).model_dump_json())
    assert client.get("/api/clip-plan/DEMO/r01").status_code == 409
    path.unlink()
    path.symlink_to(tmp_root / "missing.json")
    assert client.get("/api/clip-plan/DEMO/r01").status_code == 404
    assert client.get("/api/clip-plan/DEMO/%2E%2E").status_code == 404


def test_synthetic_editor_disabled_read_only_and_durable_history(client, tmp_root):
    import autoreels.orchestr.settings as settings
    from autoreels.orchestr.settings import Settings
    path = tmp_root / ".ui-synthetic-editor.sqlite3"
    baseline = client.get("/api/synthetic-editor").json()
    assert baseline["enabled"] is False
    body = dict(action="edit", op_id="first", base_revision=0, base_plan_sha256="a"*64,
                clip_uid="b"*64, word_index=0, expected_text="Превет", replacement="Привет")
    assert client.put("/api/synthetic-editor", json=body).status_code == 409
    assert not path.exists()
    settings.settings = Settings.from_env(root_override=str(tmp_root), synthetic_editor=True)
    initial = client.get("/api/synthetic-editor").json()
    assert initial["enabled"] and initial["revision"] == 0
    assert not path.exists()
    body.update(base_plan_sha256=initial["plan_sha256"], clip_uid=initial["clip_uid"])
    result = client.put("/api/synthetic-editor", json=body)
    assert result.status_code == 200
    changed = result.json()
    assert changed["revision"] == 1 and changed["words"][0]["word"] == "Привет"
    assert changed["words"][0]["start"] == initial["words"][0]["start"]
    assert changed["words"][0]["end"] == initial["words"][0]["end"]
    assert client.put("/api/synthetic-editor", json=body).json() == changed
    assert client.get("/api/synthetic-editor").json() == changed
    assert client.put("/api/synthetic-editor", json={**body,"op_id":"stale"}).status_code == 409
    inverse = {**body,"action":"undo","op_id":"undo","base_revision":1,
               "base_plan_sha256":changed["plan_sha256"],"expected_text":"Привет","replacement":"Превет"}
    restored = client.put("/api/synthetic-editor", json=inverse).json()
    assert restored["revision"] == 2 and restored["words"] == initial["words"]
    assert restored["redo"] is not None and restored["undo"] is None
    redo = {**body,"action":"redo","op_id":"redo","base_revision":2,
            "base_plan_sha256":restored["plan_sha256"]}
    redone = client.put("/api/synthetic-editor", json=redo).json()
    assert redone["revision"] == 3 and redone["words"] == changed["words"]
    assert len(redone["history"]) == 3 and redone["clip_uid"] == initial["clip_uid"]
    assert client.get("/api/synthetic-editor").json() == redone
    assert client.put("/api/synthetic-editor", json=body).json() == redone
    assert path.is_file()


def test_synthetic_editor_symlink_storage_blocked(client, tmp_root):
    import autoreels.orchestr.settings as settings
    from autoreels.orchestr.settings import Settings
    settings.settings = Settings.from_env(root_override=str(tmp_root), synthetic_editor=True)
    target = tmp_root.parent / "sentinel-editor"
    target.write_bytes(b"untouched")
    (tmp_root / ".ui-synthetic-editor.sqlite3").symlink_to(target)
    assert client.get("/api/synthetic-editor").status_code == 409
    assert target.read_bytes() == b"untouched"


def test_synthetic_cut_preview_read_only(client,tmp_root):
    import autoreels.orchestr.settings as settings
    from autoreels.orchestr.settings import Settings
    before = sorted(str(p.relative_to(tmp_root)) for p in tmp_root.rglob("*"))
    disabled = client.get("/api/synthetic-cut").json()
    assert disabled["enabled"] is False and disabled["soundtracks"] == []
    assert disabled["visual_assets"]==[]
    assert disabled["insert_options"]==[]
    assert disabled["longform_review"] is None
    settings.settings = Settings.from_env(root_override=str(tmp_root),synthetic_editor=True)
    response = client.get("/api/synthetic-cut")
    assert response.status_code == 200
    view = response.json()
    assert view["enabled"] and view["source_duration"] == 3
    assert len(view["sentences"]) == 3
    review = view["longform_review"]
    assert review["source_duration_ms"] == 20000
    assert len(review["review_sha256"]) == 64
    assert [(p["earlier"],p["later"],p["kind"]) for p in review["candidates"]] == [
        (1,2,"exact_text"),(3,4,"possible_restart")]
    assert [s["number"] for s in review["sentences"]] == [1,2,3,4,5]
    assert all(0 <= s["start_ms"] < s["end_ms"] <= 20000 for s in review["sentences"])
    from hashlib import sha256
    from autoreels.orchestr.synthetic_soundtrack import TRACKS
    public = Path(__file__).resolve().parents[2] / "ui" / "public"
    assert view["soundtracks"] == [dict(number=i, **asset.model_dump())
                                   for i, asset in enumerate(TRACKS, 1)]
    for asset in view["soundtracks"]:
        bundled = public / f"synthetic-soundtrack-{asset['number']}.wav"
        assert sha256(bundled.read_bytes()).hexdigest() == asset["sha256"]
        assert asset["rights"] == "synthetic"
    from autoreels.orchestr.synthetic_asset_catalog import VISUAL_ASSETS, register_fixture_assets
    from autoreels.local.asset_library import list_assets
    from autoreels.orchestr.synthetic_image import IMAGE_NAME
    from autoreels.orchestr.synthetic_video import VIDEO_NAME
    assert [(a["number"],a["sha256"]) for a in view["visual_assets"]]==[(n,a.sha256) for n,a in VISUAL_ASSETS]
    for asset,filename in zip(view["visual_assets"],(IMAGE_NAME,VIDEO_NAME)):
        assert sha256((public/filename).read_bytes()).hexdigest()==asset["sha256"]
    plans = {tuple(p["removed"]):p for p in view["plans"] if p["order"] == sorted(p["order"]) and not p["trim"] and not p["rates"] and not p["crop"] and not p["music"] and not p["dip_ms"]}
    baseline, cut = plans[()], plans[(2,)]
    assert len(cut["windows"]) == 2 and 0 < cut["duration"] < baseline["duration"]
    for removed, plan in plans.items():
        assert len(removed) < 3 and plan["duration"] > 0
        offset = 0
        for window in plan["windows"]:
            assert 0 <= window["source_start"] < window["source_end"] <= 3
            assert window["output_start"] == pytest.approx(offset)
            offset += window["source_end"]-window["source_start"]
            assert window["output_end"] == pytest.approx(offset)
            for s in view["sentences"]:
                if s["number"] in removed:
                    assert min(s["end"],window["source_end"])-max(s["start"],window["source_start"]) <= 1e-6
        assert plan["duration"] == pytest.approx(offset)
    assert client.get("/api/synthetic-cut").json() == view
    assert sorted(str(p.relative_to(tmp_root)) for p in tmp_root.rglob("*")) == before


def test_synthetic_cut_persists_exact_selection_and_restores(client,tmp_root):
    import autoreels.orchestr.settings as settings
    from autoreels.orchestr.settings import Settings
    path = tmp_root / ".ui-synthetic-editor.sqlite3"
    body=dict(op_id="cut-first",base_revision=0,base_plan_sha256="a"*64,
              clip_uid="b"*64,candidate_plan_sha256="c"*64,removed=[2])
    assert client.put("/api/synthetic-cut",json=body).status_code == 409
    assert not path.exists()
    settings.settings=Settings.from_env(root_override=str(tmp_root),synthetic_editor=True)
    original=client.get("/api/synthetic-cut").json()
    assert original["revision"]==0 and original["current_removed"]==[] and not path.exists()
    spelling=client.get("/api/synthetic-editor").json()
    candidate=next(p for p in original["plans"] if p["removed"]==[2])
    body.update(base_plan_sha256=original["plan_sha256"],clip_uid=original["clip_uid"],
                candidate_plan_sha256=candidate["plan_sha256"])
    assert client.put("/api/synthetic-cut",json={**body,"removed":[1,3]}).status_code==409
    assert not path.exists()
    response=client.put("/api/synthetic-cut",json=body)
    assert response.status_code==200,response.text
    cut=response.json()
    assert cut["revision"]==1 and cut["current_removed"]==[2]
    assert cut["plan_sha256"]==candidate["plan_sha256"] and cut["history"]==[{"revision":1,"removed":[2],"order":None,"trim":None,"rates":None,"crop":None,"music":None,"dip_ms":None,"graphic":None,"navigation":None,"subtitle_tokens":None,"subtitle_style":None,"candidate_plan_sha256":candidate["plan_sha256"]}]
    assert client.get("/api/synthetic-cut").json()==cut
    assert client.get("/api/synthetic-editor").json()==spelling
    assert client.put("/api/synthetic-cut",json=body).json()==cut
    assert client.put("/api/synthetic-cut",json={**body,"op_id":"stale-cut"}).status_code==409
    edit=dict(action="edit",op_id="spelling-separate",base_revision=spelling["revision"],
              base_plan_sha256=spelling["plan_sha256"],clip_uid=spelling["clip_uid"],word_index=0,
              expected_text="Превет",replacement="Привет")
    result=client.put("/api/synthetic-editor",json=edit)
    assert result.status_code==200
    assert client.get("/api/synthetic-cut").json()==cut
    restore={**body,"op_id":"cut-restore","base_revision":1,"base_plan_sha256":cut["plan_sha256"],
             "candidate_plan_sha256":original["plan_sha256"],"removed":[]}
    result=client.put("/api/synthetic-cut",json=restore)
    assert result.status_code==200,result.text
    restored=result.json()
    assert restored["revision"]==2 and restored["current_removed"]==[]
    assert restored["plan_sha256"]==original["plan_sha256"] and restored["clip_uid"]==original["clip_uid"]
    assert restored["history"]==[{"revision":2,"removed":[],"order":None,"trim":None,"rates":None,"crop":None,"music":None,"dip_ms":None,"graphic":None,"navigation":None,"subtitle_tokens":None,"subtitle_style":None,"candidate_plan_sha256":restored["plan_sha256"]},{"revision":1,"removed":[2],"order":None,"trim":None,"rates":None,"crop":None,"music":None,"dip_ms":None,"graphic":None,"navigation":None,"subtitle_tokens":None,"subtitle_style":None,"candidate_plan_sha256":candidate["plan_sha256"]}]
    assert client.put("/api/synthetic-cut",json=body).json()==restored
    assert client.get("/api/synthetic-cut").json()==restored
    assert client.get("/api/synthetic-editor").json()["words"][0]["word"]=="Привет"


def test_synthetic_reorder_cas_preserves_cut_and_legacy_retry(client,tmp_root):
    import autoreels.orchestr.settings as settings
    from autoreels.orchestr.settings import Settings
    settings.settings=Settings.from_env(root_override=str(tmp_root),synthetic_editor=True)
    view=client.get("/api/synthetic-cut").json()
    natural=next(p for p in view["plans"] if p["removed"]==[2] and p["order"]==[1,3])
    reordered=next(p for p in view["plans"] if p["removed"]==[2] and p["order"]==[3,1])
    legacy=dict(op_id="old-cut",base_revision=0,base_plan_sha256=view["plan_sha256"],
                clip_uid=view["clip_uid"],candidate_plan_sha256=natural["plan_sha256"],removed=[2])
    response=client.put("/api/synthetic-cut",json=legacy)
    assert response.status_code==200,response.text
    cut=response.json()
    op=dict(op_id="reorder",base_revision=1,base_plan_sha256=cut["plan_sha256"],
            clip_uid=cut["clip_uid"],candidate_plan_sha256=reordered["plan_sha256"],
            removed=[2],order=[3,1])
    for bad in ({**op,"order":[1,3]}, {**op,"order":[3,3]},
                {**op,"order":None,"removed":[2,0,3,1]},
                {**op,"order":[3,2]}, {**op,"candidate_plan_sha256":natural["plan_sha256"]}):
        assert client.put("/api/synthetic-cut",json=bad).status_code==409
    response=client.put("/api/synthetic-cut",json=op)
    assert response.status_code==200,response.text
    moved=response.json()
    assert moved["revision"]==2 and moved["current_removed"]==[2]
    assert moved["plan_sha256"]==reordered["plan_sha256"]
    assert moved["history"][0]=={"revision":2,"removed":[2],"order":[3,1],"trim":None,"rates":None,"crop":None,"music":None,"dip_ms":None,"graphic":None,"navigation":None,"subtitle_tokens":None,"subtitle_style":None,"candidate_plan_sha256":moved["plan_sha256"]}
    assert reordered["windows"][0]["source_start"]>reordered["windows"][-1]["source_start"]
    assert client.get("/api/synthetic-cut").json()==moved
    assert client.put("/api/synthetic-cut",json=op).json()==moved
    assert client.put("/api/synthetic-cut",json=legacy).json()==moved
    assert client.put("/api/synthetic-cut",json={**op,"op_id":"stale-reorder"}).status_code==409
    restore={**legacy,"op_id":"restore-reordered","base_revision":2,
             "base_plan_sha256":moved["plan_sha256"],"removed":[],
             "candidate_plan_sha256":view["plan_sha256"]}
    response=client.put("/api/synthetic-cut",json=restore)
    assert response.status_code==200,response.text
    assert response.json()["plan_sha256"]==view["plan_sha256"]


def test_synthetic_trim_persists_and_preserves_cut_and_order(client,tmp_root):
    import autoreels.orchestr.settings as settings
    from autoreels.orchestr.settings import Settings
    settings.settings=Settings.from_env(root_override=str(tmp_root),synthetic_editor=True)
    view=client.get("/api/synthetic-cut").json()
    variants=[p for p in view["plans"] if p["trim"] and p["removed"]==[2] and p["order"]==[3,1]]
    assert variants, "fixture must expose a speech-safe trim after cut and reorder"
    variant=variants[0]
    parent=next(p for p in view["plans"] if not p["trim"] and p["removed"]==[2] and p["order"]==[3,1])
    op=dict(op_id="parent-reordered",base_revision=0,base_plan_sha256=view["plan_sha256"],
            clip_uid=view["clip_uid"],candidate_plan_sha256=parent["plan_sha256"],removed=[2],order=[3,1])
    response=client.put("/api/synthetic-cut",json=op)
    assert response.status_code==200,response.text
    moved=response.json()
    trim={**op,"op_id":"trim-one","base_revision":1,"base_plan_sha256":moved["plan_sha256"],
          "candidate_plan_sha256":variant["plan_sha256"],"trim":variant["trim"]}
    for bad in ({**trim,"trim":[-1,2,100]}, {**trim,"trim":[0,3,100]},
                {**trim,"trim":[0,2,100]}, {**trim,"trim":None,"rates":None},
                {**trim,"removed":[2,0,3,1,-1,*variant["trim"]],"order":None}):
        assert client.put("/api/synthetic-cut",json=bad).status_code==409
    response=client.put("/api/synthetic-cut",json=trim)
    assert response.status_code==200,response.text
    saved=response.json()
    assert saved["revision"]==2 and saved["current_removed"]==[2]
    assert saved["plan_sha256"]==variant["plan_sha256"]
    assert saved["history"][0]["trim"]==variant["trim"]
    assert 0<variant["duration"]<parent["duration"]
    for s in view["sentences"]:
        overlap=sum(max(0,min(s["end"],w["source_end"])-max(s["start"],w["source_start"])) for w in variant["windows"])
        assert overlap==pytest.approx(0 if s["number"]==2 else s["end"]-s["start"])
    assert client.get("/api/synthetic-cut").json()==saved
    assert client.put("/api/synthetic-cut",json=trim).json()==saved
    assert client.put("/api/synthetic-cut",json=op).json()==saved
    assert client.put("/api/synthetic-cut",json={**trim,"op_id":"stale-trim"}).status_code==409
    reset={**op,"op_id":"reset-trim","base_revision":2,"base_plan_sha256":saved["plan_sha256"]}
    response=client.put("/api/synthetic-cut",json=reset)
    assert response.status_code==200,response.text
    assert response.json()["plan_sha256"]==parent["plan_sha256"]


def test_synthetic_independent_rates_preserve_cut_trim_and_order(client,tmp_root):
    import autoreels.orchestr.settings as settings
    from autoreels.orchestr.settings import Settings
    settings.settings=Settings.from_env(root_override=str(tmp_root),synthetic_editor=True)
    view=client.get("/api/synthetic-cut").json()
    variant=next(p for p in view["plans"] if p["rates"]==[50,200] and p["trim"]
                 and p["removed"]==[2] and p["order"]==[3,1])
    parent=next(p for p in view["plans"] if not p["rates"] and p["trim"]==variant["trim"]
                and p["removed"]==[2] and p["order"]==[3,1])
    op=dict(op_id="rated-cut",base_revision=0,base_plan_sha256=view["plan_sha256"],
            clip_uid=view["clip_uid"],candidate_plan_sha256=variant["plan_sha256"],
            removed=[2],order=[3,1],trim=variant["trim"],rates=[50,200])
    assert client.put("/api/synthetic-cut",json={**op,"rates":[100,100]}).status_code==409
    assert client.put("/api/synthetic-cut",json={**op,"rates":[50]}).status_code==409
    response=client.put("/api/synthetic-cut",json=op)
    assert response.status_code==200,response.text
    saved=response.json()
    assert saved["plan_sha256"]==variant["plan_sha256"] and saved["history"][0]["rates"]==[50,200]
    assert client.get("/api/synthetic-cut").json()==saved
    assert client.put("/api/synthetic-cut",json=op).json()==saved
    offset=0
    for original,rated,pct in zip(parent["windows"],variant["windows"],[50,200]):
        assert (original["source_start"],original["source_end"])==(rated["source_start"],rated["source_end"])
        assert rated["output_start"]==pytest.approx(offset)
        offset+=(rated["source_end"]-rated["source_start"])*100/pct
        assert rated["output_end"]==pytest.approx(offset)
    assert variant["duration"]==pytest.approx(offset)
    reset={**op,"op_id":"reset-rates","base_revision":1,"base_plan_sha256":saved["plan_sha256"],
           "candidate_plan_sha256":parent["plan_sha256"],"rates":None}
    response=client.put("/api/synthetic-cut",json=reset)
    assert response.status_code==200,response.text
    assert response.json()["plan_sha256"]==parent["plan_sha256"]


def test_synthetic_framing_and_persistent_undo_redo(client,tmp_root):
    import autoreels.orchestr.settings as settings
    from autoreels.orchestr.settings import Settings
    settings.settings=Settings.from_env(root_override=str(tmp_root),synthetic_editor=True)
    view=client.get("/api/synthetic-cut").json()
    base=next(p for p in view["plans"] if p["plan_sha256"]==view["plan_sha256"])
    crop=[18,30,60,100]
    framed=next(p for p in view["plans"] if p["crop"]==crop and p["removed"]==[])
    def put(state,target,op_id,**extra):
        return client.put("/api/synthetic-cut",json=dict(op_id=op_id,base_revision=state["revision"],
            base_plan_sha256=state["plan_sha256"],clip_uid=state["clip_uid"],
            candidate_plan_sha256=target["plan_sha256"],removed=target["removed"],
            crop=target["crop"],rates=target["rates"],trim=target["trim"],**extra))
    assert put(view,framed,"bad-undo",navigation="undo").status_code==409
    response=put(view,framed,"frame")
    assert response.status_code==200,response.text
    state=response.json()
    assert state["plan_sha256"]==framed["plan_sha256"]
    assert framed["windows"]==base["windows"]
    cut=next(p for p in state["plans"] if p["crop"]==crop and p["removed"]==[2]
             and not p["trim"] and not p["rates"] and p["order"]==[1,3])
    response=put(state,cut,"cut-framed")
    assert response.status_code==200,response.text
    state=response.json()
    response=put(state,framed,"undo-cut",navigation="undo")
    assert response.status_code==200,response.text
    undone=response.json()
    assert undone["plan_sha256"]==framed["plan_sha256"]
    assert client.get("/api/synthetic-cut").json()==undone
    response=put(undone,cut,"redo-cut",navigation="redo")
    assert response.status_code==200,response.text
    state=response.json()
    assert state["plan_sha256"]==cut["plan_sha256"]
    assert put(state,base,"skip-undo",navigation="undo").status_code==409
    response=put(state,framed,"undo-cut-again",navigation="undo")
    assert response.status_code==200,response.text
    undone=response.json()
    response=put(undone,base,"new-edit")
    assert response.status_code==200,response.text
    assert put(response.json(),cut,"stale-redo",navigation="redo").status_code==409


def test_synthetic_soundtrack_preserves_edits_and_navigation(client,tmp_root):
    import hashlib
    from pathlib import Path
    from autoreels.orchestr.synthetic_soundtrack import TRACKS
    import autoreels.orchestr.settings as settings
    from autoreels.orchestr.settings import Settings
    for i,asset in enumerate(TRACKS,1):
        path=Path(__file__).resolve().parents[2]/"ui/public"/f"synthetic-soundtrack-{i}.wav"
        assert hashlib.sha256(path.read_bytes()).hexdigest()==asset.sha256
    settings.settings=Settings.from_env(root_override=str(tmp_root),synthetic_editor=True)
    view=client.get("/api/synthetic-cut").json()
    base=next(p for p in view["plans"] if p["plan_sha256"]==view["plan_sha256"])
    def put(state,target,op_id,**extra):
        return client.put("/api/synthetic-cut",json=dict(op_id=op_id,base_revision=state["revision"],
            base_plan_sha256=state["plan_sha256"],clip_uid=state["clip_uid"],
            candidate_plan_sha256=target["plan_sha256"],removed=target["removed"],
            crop=target["crop"],rates=target["rates"],trim=target["trim"],music=target["music"],**extra))
    selected=next(p for p in view["plans"] if p["music"]==[1,20,1,1] and p["crop"] is None)
    assert selected["windows"]==base["windows"]
    assert put(view,{**selected,"music":[3,20,1,1]},"bad-music").status_code==409
    response=put(view,selected,"music-on")
    assert response.status_code==200,response.text
    state=response.json()
    assert state["history"][0]["music"]==[1,20,1,1]
    assert client.get("/api/synthetic-cut").json()==state
    cut=next(p for p in state["plans"] if p["music"]==selected["music"] and p["removed"]==[2]
             and p["order"]==[1,3] and not p["crop"] and not p["trim"] and not p["rates"])
    response=put(state,cut,"music-cut")
    assert response.status_code==200,response.text
    state=response.json()
    response=put(state,selected,"undo-music-cut",navigation="undo")
    assert response.status_code==200,response.text
    response=put(response.json(),cut,"redo-music-cut",navigation="redo")
    assert response.status_code==200,response.text
    state=response.json()
    plain=next(p for p in state["plans"] if not p["music"] and p["removed"]==[2]
               and p["order"]==[1,3] and not p["crop"] and not p["rates"] and not p["trim"])
    response=put(state,plain,"music-off")
    assert response.status_code==200,response.text
    assert response.json()["plan_sha256"]==plain["plan_sha256"]


def test_synthetic_visual_transition_preserves_soundtrack_and_history(client,tmp_root):
    import autoreels.orchestr.settings as settings
    from autoreels.orchestr.settings import Settings
    settings.settings=Settings.from_env(root_override=str(tmp_root),synthetic_editor=True)
    view=client.get("/api/synthetic-cut").json()
    cut=next(p for p in view["plans"] if p["removed"]==[2] and p["order"]==[1,3]
             and not p["rates"] and not p["trim"] and not p["crop"] and not p["music"])
    def put(state,target,op_id,**extra):
        return client.put("/api/synthetic-cut",json=dict(op_id=op_id,base_revision=state["revision"],
            base_plan_sha256=state["plan_sha256"],clip_uid=state["clip_uid"],
            candidate_plan_sha256=target["plan_sha256"],removed=target["removed"],
            crop=target["crop"],rates=target["rates"],trim=target["trim"],music=target["music"],
            dip_ms=target["dip_ms"],**extra))
    response=put(view,cut,"dip-cut")
    assert response.status_code==200,response.text
    state=response.json()
    dip=next(p for p in state["plans"] if p["dip_ms"]==200)
    assert dip["windows"]==cut["windows"] and dip["duration"]==cut["duration"]
    response=put(state,dip,"dip-on")
    assert response.status_code==200,response.text
    state=response.json()
    assert state["history"][0]["dip_ms"]==200
    assert client.get("/api/synthetic-cut").json()==state
    scored=next(p for p in state["plans"] if p["dip_ms"]==200 and p["music"]==[1,20,1,1]
                and p["removed"]==[2] and not p["trim"] and not p["crop"] and not p["rates"])
    response=put(state,scored,"dip-music")
    assert response.status_code==200,response.text
    state=response.json()
    assert put(state,{**scored,"dip_ms":50},"bad-dip").status_code==409
    response=put(state,dip,"undo-dip-music",navigation="undo")
    assert response.status_code==200,response.text
    state=response.json()
    response=put(state,scored,"redo-dip-music",navigation="redo")
    assert response.status_code==200,response.text
    state=response.json()
    plain=next(p for p in state["plans"] if p["dip_ms"] is None and p["music"]==scored["music"]
               and p["removed"]==[2] and p["order"]==[1,3] and not p["rates"] and not p["crop"] and not p["trim"])
    response=put(state,plain,"dip-off")
    assert response.status_code==200,response.text
    assert response.json()["plan_sha256"]==plain["plan_sha256"]

def test_longform_review_binds_exact_transcript_and_duration():
    from autoreels.core.models import Word
    from autoreels.orchestr.longform_review import build_review

    sentence = [Word(word="Example.",t0=0.1,t1=0.5)]
    a = build_review([sentence],1000)
    assert a == build_review([sentence],1000)
    assert a.review_sha256 != build_review([sentence],2000).review_sha256
    assert a.review_sha256 != build_review([[sentence[0].model_copy(update={"t1":0.6})]],1000).review_sha256
    with pytest.raises(ValueError):
        build_review([sentence],400)

def test_synthetic_graphic_layer_history_and_invalid_selection(client,tmp_root):
    import autoreels.orchestr.settings as settings
    from autoreels.orchestr.settings import Settings
    settings.settings=Settings.from_env(root_override=str(tmp_root),synthetic_editor=True)
    view=client.get("/api/synthetic-cut").json()
    base=next(p for p in view["plans"] if p["plan_sha256"]==view["plan_sha256"])
    graphic=next(p for p in view["plans"] if p["graphic"]==[10,10,20,20,0,500,1])
    assert graphic["windows"]==base["windows"]
    def put(state,target,op_id,**extra):
        return client.put("/api/synthetic-cut",json=dict(op_id=op_id,base_revision=state["revision"],
            base_plan_sha256=state["plan_sha256"],clip_uid=state["clip_uid"],
            candidate_plan_sha256=target["plan_sha256"],removed=target["removed"],
            graphic=target["graphic"],**extra))
    assert put(view,{**graphic,"graphic":[99,10,20,20,0,500,1]},"bad-graphic").status_code==409
    response=put(view,graphic,"graphic-on")
    assert response.status_code==200,response.text
    state=response.json()
    assert state["history"][0]["graphic"]==graphic["graphic"]
    assert client.get("/api/synthetic-cut").json()==state
    response=put(state,base,"graphic-undo",navigation="undo")
    assert response.status_code==200,response.text
    response=put(response.json(),graphic,"graphic-redo",navigation="redo")
    assert response.status_code==200,response.text
    assert response.json()["plan_sha256"]==graphic["plan_sha256"]


def test_custom_graphic_preview_and_exact_commit(client,tmp_root):
    import autoreels.orchestr.settings as settings
    from autoreels.orchestr.settings import Settings
    settings.settings=Settings.from_env(root_override=str(tmp_root),synthetic_editor=True)
    view=client.get("/api/synthetic-cut").json()
    path="/api/synthetic-cut/graphic-preview"
    params=dict(base_revision=view["revision"],base_plan_sha256=view["plan_sha256"],
                clip_uid=view["clip_uid"],graphic="23,17,31,42,100,700,1")
    assert client.get(path,params={**params,"graphic":"99,10,20,20,0,500,1"}).status_code==409
    candidate=client.get(path,params=params)
    assert candidate.status_code==200,candidate.text
    target=candidate.json()
    assert target["graphic"]==[23,17,31,42,100,700,1]
    assert client.get(path,params=params).json()==target
    assert client.get("/api/synthetic-cut").json()==view
    assert not (tmp_root/".ui-synthetic-editor.sqlite3").exists()
    op=dict(op_id="custom-layer",base_revision=view["revision"],base_plan_sha256=view["plan_sha256"],
            clip_uid=view["clip_uid"],candidate_plan_sha256=target["plan_sha256"],
            removed=target["removed"],graphic=target["graphic"])
    result=client.put("/api/synthetic-cut",json=op)
    assert result.status_code==200,result.text
    assert result.json()["plan_sha256"]==target["plan_sha256"]
    assert client.get("/api/synthetic-cut").json()==result.json()
    assert client.get(path,params=params).status_code==409

def test_whole_source_separate_revision_store(tmp_root):
    from fastapi import HTTPException
    from autoreels.orchestr import synthetic_whole as whole, synthetic_cut
    initial=whole.view(tmp_root,True)
    assert initial.plans[0].duration==20
    assert not (tmp_root/".ui-synthetic-editor.sqlite3").exists()
    assert not whole.view(tmp_root,False).enabled
    target=next(p for p in initial.plans if p.removed==[2,3])
    def choose(state,p,op_id,navigation=None):
        return whole.command(tmp_root,True,whole.WholeCommand(
            op_id=op_id,base_revision=state.revision,base_plan_sha256=state.plan_sha256,
            clip_uid=state.clip_uid,candidate_plan_sha256=p.plan_sha256,
            removed=p.removed,navigation=navigation))
    saved=choose(initial,target,"whole-cut")
    assert saved.revision==1 and saved.current_removed==[2,3]
    assert whole.view(tmp_root,True)==saved
    assert synthetic_cut.view(tmp_root,True).revision==0
    assert whole.snapshot(tmp_root,1,saved.plan_sha256).manifest().reels[0].playback_duration()==pytest.approx(target.duration)
    with pytest.raises(HTTPException) as exc:
        choose(initial,target,"stale-whole")
    assert exc.value.status_code==409
    restored=choose(saved,saved.undo,"undo-whole","undo")
    assert restored.current_removed==[]
    redone=choose(restored,restored.redo,"redo-whole","redo")
    assert redone.current_removed==[2,3] and redone.plan_sha256==saved.plan_sha256

def test_whole_source_api_explicit_selection(client,tmp_root):
    import autoreels.orchestr.settings as settings
    from autoreels.orchestr.settings import Settings
    path="/api/synthetic-whole"
    assert client.get(path).json()["enabled"] is False
    settings.settings=Settings.from_env(root_override=str(tmp_root),synthetic_editor=True)
    view=client.get(path).json()
    assert view["current_removed"]==[] and view["plans"][0]["duration"]==20
    target=next(p for p in view["plans"] if p["removed"]==[2,4])
    body=dict(op_id="whole-api",base_revision=0,base_plan_sha256=view["plan_sha256"],
        clip_uid=view["clip_uid"],candidate_plan_sha256=target["plan_sha256"],removed=[2,4])
    assert client.put(path,json={**body,"removed":[1]}).status_code==409
    response=client.put(path,json=body)
    assert response.status_code==200,response.text
    assert response.json()["current_removed"]==[2,4]
    assert client.get(path).json()==response.json()
    assert client.get("/api/synthetic-cut").json()["revision"]==0

def test_custom_solid_stack_preview_save_reload_undo_redo(client,tmp_root):
    import autoreels.orchestr.settings as settings
    from autoreels.orchestr.settings import Settings
    settings.settings=Settings.from_env(root_override=str(tmp_root),synthetic_editor=True)
    path="/api/synthetic-cut"
    initial=client.get(path).json()
    base=next(p for p in initial["plans"] if p["plan_sha256"]==initial["plan_sha256"])
    code=[10,10,25,25,0,500,1,20,10,20,20,0,500,2]
    params=dict(base_revision=0,base_plan_sha256=initial["plan_sha256"],clip_uid=initial["clip_uid"],
                graphic=",".join(map(str,code)))
    candidate=client.get(path+"/graphic-preview",params=params)
    assert candidate.status_code==200,candidate.text
    target=candidate.json()
    assert target["graphic"]==code
    assert client.get(path).json()==initial
    assert not (tmp_root/".ui-synthetic-editor.sqlite3").exists()
    mixed=[*code,10,10,25,25,0,500,3,40,10,25,25,0,1000,4]
    mixed_result=client.get(path+"/graphic-preview",params={**params,"graphic":",".join(map(str,mixed))})
    assert mixed_result.status_code==200,mixed_result.text
    assert mixed_result.json()["graphic"]==mixed
    duplicate=[*mixed[:21],*mixed[14:21]]
    assert client.get(path+"/graphic-preview",params={**params,"graphic":",".join(map(str,duplicate))}).status_code==409
    assert client.get(path+"/graphic-preview",params={**params,"graphic":",".join(map(str,code*3))}).status_code==422
    def choose(state,p,op,navigation=None):
        response=client.put(path,json=dict(op_id=op,base_revision=state["revision"],
            base_plan_sha256=state["plan_sha256"],clip_uid=state["clip_uid"],
            candidate_plan_sha256=p["plan_sha256"],removed=p["removed"],
            graphic=p["graphic"],navigation=navigation))
        assert response.status_code==200,response.text
        return response.json()
    saved=choose(initial,target,"stack")
    assert client.get(path).json()==saved
    assert saved["plan_sha256"]==target["plan_sha256"]
    restored=choose(saved,base,"stack-undo","undo")
    assert restored["plan_sha256"]==initial["plan_sha256"]
    redone=choose(restored,target,"stack-redo","redo")
    assert redone["plan_sha256"]==saved["plan_sha256"]
    mixed_saved=choose(redone,mixed_result.json(),"mixed")
    assert client.get(path).json()==mixed_saved
    assert mixed_saved["history"][0]["graphic"]==mixed
    motion=[1000,10,10,25,25,0,500,3,60,10,40,10,25,25,0,1000,4,100,100]
    motion_params={**params,"base_revision":mixed_saved["revision"],"base_plan_sha256":mixed_saved["plan_sha256"],
                   "graphic":",".join(map(str,motion))}
    response=client.get(path+"/graphic-preview",params=motion_params)
    assert response.status_code==200,response.text
    assert response.json()["graphic"]==motion
    bad=motion.copy()
    bad[8]=90
    assert client.get(path+"/graphic-preview",params={**motion_params,"graphic":",".join(map(str,bad))}).status_code==409
    moved=choose(mixed_saved,response.json(),"motion")
    assert client.get(path).json()==moved
    assert moved["history"][0]["graphic"]==motion
    restored_motion=choose(moved,mixed_result.json(),"motion-undo","undo")
    assert restored_motion["plan_sha256"]==mixed_saved["plan_sha256"]
    eased=[1001,10,10,25,25,0,500,3,60,10,1,40,10,25,25,0,1000,4,100,100,0]
    ease_params={**params,"base_revision":restored_motion["revision"],
                 "base_plan_sha256":restored_motion["plan_sha256"],"graphic":",".join(map(str,eased))}
    candidate=client.get(path+"/graphic-preview",params=ease_params)
    assert candidate.status_code==200,candidate.text
    target=candidate.json()
    assert target["graphic"]==eased and target["plan_sha256"]!=moved["plan_sha256"]
    assert client.get(path).json()==restored_motion
    saved_ease=choose(restored_motion,target,"ease")
    assert saved_ease["history"][0]["graphic"]==eased
    assert client.get(path).json()==saved_ease
    scaled=[1002,10,10,25,25,0,500,3,60,10,1,150,40,10,25,25,0,1000,4,100,100,0,100]
    scale_params={**params,"base_revision":saved_ease["revision"],"base_plan_sha256":saved_ease["plan_sha256"],
                  "graphic":",".join(map(str,scaled))}
    candidate=client.get(path+"/graphic-preview",params=scale_params)
    assert candidate.status_code==200,candidate.text
    saved_scale=choose(saved_ease,candidate.json(),"scale")
    assert saved_scale["history"][0]["graphic"]==scaled
    assert client.get(path).json()==saved_scale

def test_register_bundled_media_in_local_library(tmp_path):
    from autoreels.orchestr.synthetic_asset_catalog import register_fixture_assets, VISUAL_ASSETS
    from autoreels.orchestr.synthetic_soundtrack import TRACKS
    from autoreels.local.asset_library import list_assets
    public=Path(__file__).resolve().parents[2]/"ui/public"
    root=tmp_path/"library"
    root.mkdir()
    expected=tuple(sorted((*TRACKS,*(a for _,a in VISUAL_ASSETS)),key=lambda a:(a.sha256,a.format)))
    assert register_fixture_assets(root,public)==expected
    assert register_fixture_assets(root,public)==expected
    assert list_assets(root)==expected

def test_demo_insert_option_requires_explicit_current_revision_commit(client,tmp_root):
    import autoreels.orchestr.settings as settings
    from autoreels.orchestr.settings import Settings
    settings.settings=Settings.from_env(root_override=str(tmp_root),synthetic_editor=True)
    path="/api/synthetic-cut"
    initial=client.get(path).json()
    assert initial["revision"]==0 and initial["insert_options"]
    option=next(o for o in initial["insert_options"] if o["asset_number"]==3)
    assert option["sentence"]==1 and option["end_ms"]>option["start_ms"]
    assert client.get(path).json()==initial
    assert not (tmp_root/".ui-synthetic-editor.sqlite3").exists()
    params=dict(base_revision=0,base_plan_sha256=initial["plan_sha256"],clip_uid=initial["clip_uid"],
                graphic=",".join(map(str,option["graphic"])))
    candidate=client.get(path+"/graphic-preview",params=params)
    assert candidate.status_code==200,candidate.text
    target=candidate.json()
    assert client.get(path).json()==initial
    body=dict(op_id="accept-insert",base_revision=0,base_plan_sha256=initial["plan_sha256"],
        clip_uid=initial["clip_uid"],candidate_plan_sha256=target["plan_sha256"],removed=target["removed"],
        graphic=target["graphic"])
    response=client.put(path,json=body)
    assert response.status_code==200,response.text
    saved=response.json()
    assert saved["revision"]==1 and saved["history"][0]["graphic"]==option["graphic"]
    assert all(o["asset_number"]!=3 for o in saved["insert_options"])
    assert client.get(path+"/graphic-preview",params=params).status_code==409

def test_visual_stack_survives_non_temporal_edits(client,tmp_root):
    import autoreels.orchestr.settings as settings
    from autoreels.orchestr.settings import Settings
    settings.settings=Settings.from_env(root_override=str(tmp_root),synthetic_editor=True)
    path="/api/synthetic-cut"
    initial=client.get(path).json()
    code=[10,10,25,25,0,500,3,40,10,25,25,0,500,4]
    params=dict(base_revision=0,base_plan_sha256=initial["plan_sha256"],
                clip_uid=initial["clip_uid"],graphic=",".join(map(str,code)))
    candidate=client.get(path+"/graphic-preview",params=params)
    assert candidate.status_code==200,candidate.text
    def save(state,plan,op):
        order=plan["order"]
        response=client.put(path,json=dict(op_id=op,base_revision=state["revision"],
            base_plan_sha256=state["plan_sha256"],clip_uid=state["clip_uid"],
            candidate_plan_sha256=plan["plan_sha256"],removed=plan["removed"],
            order=order if order!=sorted(order) else None,trim=plan["trim"],rates=plan["rates"],
            crop=plan["crop"],music=plan["music"],dip_ms=plan["dip_ms"],graphic=plan["graphic"]))
        assert response.status_code==200,response.text
        return response.json()
    state=save(initial,candidate.json(),"layers")
    for field,value,op in (("crop",[18,30,60,100],"crop"),("music",[1,20,0,0],"music")):
        current=next(p for p in state["plans"] if p["plan_sha256"]==state["plan_sha256"])
        target=next(p for p in state["plans"] if p[field]==value and
            all(p[k]==current[k] for k in ("removed","order","trim","rates","crop","music","dip_ms","graphic") if k!=field))
        state=save(state,target,op)
        assert state["history"][0]["graphic"]==code
        assert client.get(path).json()==state
    # Duration-changing alternatives must not pretend to preserve source anchors.
    assert not any(p["graphic"]==code and p["removed"] for p in state["plans"])



def test_synthetic_subtitle_api_preserves_mixed_revision(client,tmp_root):
    import autoreels.orchestr.settings as settings
    from autoreels.orchestr.settings import Settings
    settings.settings=Settings.from_env(root_override=str(tmp_root),synthetic_editor=True)
    state=client.get("/api/synthetic-cut").json()
    path=tmp_root/".ui-synthetic-editor.sqlite3"
    initial=state["plan_sha256"]
    def ref(state):
        return dict(base_revision=state["revision"],base_plan_sha256=state["plan_sha256"],clip_uid=state["clip_uid"])
    def save(state,p,name,**extra):
        body=dict(op_id=name,**ref(state),candidate_plan_sha256=p["plan_sha256"],
            removed=p["removed"],subtitle_tokens=p.get("subtitle_tokens"),**extra)
        result=client.put("/api/synthetic-cut",json=body)
        assert result.status_code==200,result.text
        return result.json(),body
    query=dict(**ref(state),number=3,replacement="Финал.")
    result=client.get("/api/synthetic-cut/subtitle-preview",params=query)
    assert result.status_code==200,result.text
    p=result.json()
    assert p["subtitle_tokens"]==["Начало.","Лишнее.","Финал."]
    assert not path.exists()
    assert client.get("/api/synthetic-cut/subtitle-preview",params={**query,"replacement":"два слова"}).status_code==422
    edited,body=save(state,p,"correct")
    assert edited["initial_plan_sha256"]==initial
    assert edited["sentences"][2]["text"]=="Финал."
    assert client.get("/api/synthetic-cut").json()==edited
    assert client.get("/api/synthetic-cut/subtitle-preview",params=query).status_code==409
    removed=next(p for p in edited["plans"] if p["removed"]==[3] and not any(p[k] for k in ("trim","rates","crop","music","dip_ms","graphic")))
    cut,_=save(edited,removed,"remove")
    assert cut["sentences"][2]["text"]=="Финал."
    assert client.put("/api/synthetic-cut",json=body).json()==cut
    restored,_=save(cut,p,"undo-cut",navigation="undo")
    assert restored["plan_sha256"]==edited["plan_sha256"]
    undo,_=save(restored,dict(plan_sha256=initial,removed=[]),"undo-text",navigation="undo")
    assert undo["sentences"][2]["text"]=="Продолжение."
    redo,_=save(undo,p,"redo-text",navigation="redo")
    assert redo["sentences"][2]["text"]=="Финал."
    assert client.get("/api/synthetic-cut").json()==redo



def test_synthetic_caption_style_api_preserves_text_and_history(client,tmp_root):
    import autoreels.orchestr.settings as settings
    from autoreels.orchestr.settings import Settings
    settings.settings=Settings.from_env(root_override=str(tmp_root),synthetic_editor=True)
    state=client.get("/api/synthetic-cut").json()
    path=tmp_root/".ui-synthetic-editor.sqlite3"
    initial=state["plan_sha256"]
    def ref(state):
        return dict(base_revision=state["revision"],base_plan_sha256=state["plan_sha256"],clip_uid=state["clip_uid"])
    def preview(state,style):
        result=client.get("/api/synthetic-cut/style-preview",params=dict(**ref(state),style=style))
        assert result.status_code==200,result.text
        return result.json()
    def save(state,p,name,**extra):
        result=client.put("/api/synthetic-cut",json=dict(op_id=name,**ref(state),
             candidate_plan_sha256=p["plan_sha256"],removed=p["removed"],
             subtitle_tokens=p.get("subtitle_tokens"),subtitle_style=p.get("subtitle_style"),**extra))
        assert result.status_code==200,result.text
        return result.json()
    p=preview(state,"accent")
    assert p["subtitle_style"]=="accent" and p["plan_sha256"]!=initial and not path.exists()
    assert client.get("/api/synthetic-cut/style-preview",params=dict(**ref(state),style="arbitrary")).status_code==422
    styled=save(state,p,"style")
    assert client.get("/api/synthetic-cut").json()==styled
    assert client.get("/api/synthetic-cut/style-preview",params=dict(**ref(state),style="minimal")).status_code==409
    correction=client.get("/api/synthetic-cut/subtitle-preview",params=dict(**ref(styled),number=3,replacement="Финал."))
    assert correction.status_code==200,correction.text
    corrected=save(styled,correction.json(),"word")
    assert corrected["sentences"][2]["text"]=="Финал."
    assert all(p["subtitle_style"]=="accent" for p in corrected["plans"])
    candidate=next(p for p in corrected["plans"] if p["removed"]==[2] and not any(p[k] for k in ("trim","rates","crop","music","dip_ms","graphic")))
    cut=save(corrected,candidate,"cut")
    assert cut["sentences"][2]["text"]=="Финал."
    restored=save(cut,correction.json(),"undo-cut",navigation="undo")
    assert restored["plan_sha256"]==corrected["plan_sha256"]
    before=save(restored,p,"undo-word",navigation="undo")
    assert before["sentences"][2]["text"]=="Продолжение."
    reset=save(before,dict(plan_sha256=initial,removed=[]),"undo-style",navigation="undo")
    assert reset["plan_sha256"]==initial
    assert all(p["subtitle_style"] is None for p in reset["plans"])


def test_custom_caption_settings_revision(client,tmp_root):
    import json
    import autoreels.orchestr.settings as settings
    from autoreels.orchestr.settings import Settings
    settings.settings=Settings.from_env(root_override=str(tmp_root),synthetic_editor=True)
    path="/api/synthetic-cut"
    initial=client.get(path).json()
    custom=dict(background=False,font_size=132,position_v=480,text_color="22CCAA")
    def ref(state):
        return dict(base_revision=state["revision"],base_plan_sha256=state["plan_sha256"],clip_uid=state["clip_uid"])
    def preview(state,style):
        return client.get(path+"/style-preview",params=dict(**ref(state),style=json.dumps(style)))
    def save(state,p,name,**extra):
        r=client.put(path,json=dict(op_id=name,**ref(state),candidate_plan_sha256=p["plan_sha256"],
            removed=p["removed"],subtitle_style=p.get("subtitle_style"),subtitle_tokens=p.get("subtitle_tokens"),**extra))
        assert r.status_code==200,r.text
        return r.json()
    for invalid in ({**custom,"font_size":181},{**custom,"background":1},{**custom,"text_color":"invalid"},{**custom,"position_v":0},{**custom,"extra":True}):
        assert preview(initial,invalid).status_code==422
    r=preview(initial,custom)
    assert r.status_code==200,r.text
    p=r.json()
    assert p["subtitle_style"]==custom and p["plan_sha256"]!=initial["plan_sha256"]
    styled=save(initial,p,"custom")
    assert client.get(path).json()==styled
    assert preview(initial,{**custom,"font_size":144}).status_code==409
    cut=next(x for x in styled["plans"] if x["removed"]==[2] and not any(x[k] for k in ("trim","rates","crop","music","dip_ms","graphic")))
    removed=save(styled,cut,"cut")
    assert all(x["subtitle_style"]==custom for x in removed["plans"])
    restored=save(removed,p,"undo-cut",navigation="undo")
    reset=save(restored,dict(plan_sha256=initial["plan_sha256"],removed=[]),"undo-style",navigation="undo")
    assert reset["plan_sha256"]==initial["plan_sha256"]
    redo=save(reset,p,"redo-style",navigation="redo")
    assert redo["plan_sha256"]==styled["plan_sha256"]


def test_registered_editor_exact_revision_and_default_off(client,tmp_root,monkeypatch):
    from autoreels.orchestr import settings,registered_editor
    from tests.ui.registered_editor_fixture import provision
    path="/api/registered-editor"
    assert client.get(path).json()["enabled"] is False
    assert not (tmp_root/registered_editor.DB).exists()
    body={"action":"edit","op_id":"edit1","base_revision":0,"base_plan_sha256":"a"*64,
          "clip_uid":"b"*64,"word_index":0,"expected_text":"Превет","replacement":"Привет"}
    assert client.put(path,json=body).status_code==409
    config=provision(tmp_root,b"generated-fixture-placeholder")
    monkeypatch.setattr(settings,"settings",settings.Settings(root=tmp_root,registered_editor=config))
    initial=client.get(path).json()
    assert initial["enabled"] and initial["revision"]==0 and initial["word_indices"]==[0,1]
    assert initial["plan"]["revision_sha256"]==initial["plan_sha256"]
    body.update(base_plan_sha256=initial["plan_sha256"],clip_uid=initial["clip_uid"])
    for i,token in enumerate((r"слово\Nдругое",r"{\fs200}текст","{текст}")):
        assert client.put(path,json={**body,"op_id":f"ass{i}","replacement":token}).status_code==422
    assert client.get(path).json()==initial
    response=client.put(path,json=body)
    assert response.status_code==200,response.text
    state=response.json()
    assert state["revision"]==1 and state["plan"]["words"][0]["word"]=="Привет"
    assert client.put(path,json=body).json()==state
    assert client.put(path,json={**body,"op_id":"stale"}).status_code==409
    assert client.put(path,json={**body,"op_id":"extra","path":"/tmp/evil"}).status_code==422
    undo={**body,"action":"undo","op_id":"undo1","base_revision":1,
          "base_plan_sha256":state["plan_sha256"],"expected_text":"Привет","replacement":"Превет"}
    reverted=client.put(path,json=undo).json()
    assert reverted["revision"]==2 and reverted["plan"]["words"][0]["word"]=="Превет"
    redo={**body,"action":"redo","op_id":"redo1","base_revision":2,"base_plan_sha256":reverted["plan_sha256"]}
    redone=client.put(path,json=redo).json()
    assert redone["revision"]==3 and redone["plan"]["words"][0]["word"]=="Привет"
    assert client.get(path).json()==redone
    assert client.put(path,json=body).json()==redone
    assert not (tmp_root/".ui-synthetic-editor.sqlite3").exists()
    assert not (tmp_root/"reels-out"/registered_editor.STEM).exists()


def test_registered_export_default_off(client,tmp_root):
    path="/api/registered-export"
    assert client.get(path).json()["status"]=="disabled"
    body={"action":"start","op_id":"x","editor_revision":0,"plan_sha256":"a"*64,"clip_uid":"b"*64,"job_revision":None}
    assert client.put(path,json=body).status_code==409
    assert client.get(path+"/artifact?artifact="+"a"*64).status_code==409
    assert not (tmp_root/".ui-registered-export-v1").exists()


@pytest.mark.parametrize("outcome",["cancel","uncertain","drift","restart","receipt_lost","receipt_corrupt_running"])
def test_registered_export_actual_supervision_cancel_or_quarantine(client,tmp_root,monkeypatch,outcome):
    """Test HTTP lifecycle against the real Ledger and real process supervisor.
    Use a controlled Python child, not FFmpeg, for deterministic cancellation
    and abnormal exit. Actual FFmpeg acceptance is the HTTPS browser test.
    """
    import concurrent.futures
    import shutil
    import sys
    import time
    from autoreels.orchestr import (settings,registered_editor,registered_render,
                                     pipeline_gateway,staged_executor)
    from tests.ui.registered_editor_fixture import provision
    config=provision(tmp_root,b"generated-fixture-placeholder")
    workspace=tmp_root.with_name(tmp_root.name+"-export-slot")
    workspace.mkdir()
    for name in ("config","incoming","inputs","reviews"):
        (workspace/name).mkdir()
    repo=Path(__file__).resolve().parents[2]
    for name in ("r0.yaml","render.yaml","subtitles.yaml"):
        shutil.copyfile(repo/"config"/name,workspace/"config"/name)
    (workspace/"config/render.local.yaml").write_text("role: both\n",encoding="utf-8")
    import yaml
    subtitle_path=workspace/"config/subtitles.yaml"
    subs=yaml.safe_load(subtitle_path.read_text())
    subs.update(font="DejaVu Sans",font_metrics="")
    subtitle_path.write_text(yaml.safe_dump(subs),encoding="utf-8")
    (workspace/"incoming"/config.binding.source_name).write_bytes(b"generated-fixture-placeholder")
    assert pipeline_gateway.register_fixture_source(workspace,intent=config.binding.intent,
        inventory=registered_editor.inventory(),workspace_target_id=registered_editor.TARGET,
        verify=lambda p:None)==config.binding
    config=registered_editor.RegisteredEditorConfig(binding=config.binding,
        initial_plan_sha256=config.initial_plan_sha256,export_workspace=workspace)
    registered_render.provision(tmp_root,config)
    monkeypatch.setattr(settings,"settings",settings.Settings(root=tmp_root,registered_editor=config))
    path="/api/registered-export"
    state=client.get("/api/registered-editor").json()
    body={"action":"start","op_id":"fixture-export","editor_revision":state["revision"],
          "plan_sha256":state["plan_sha256"],"clip_uid":state["clip_uid"],"job_revision":None}
    assert client.get(path).json()["status"]=="idle"
    assert client.put(path,json={**body,"editor_revision":1}).status_code==409
    assert client.get(path).json()["status"]=="idle"
    assert client.put(path,json={**body,"argv":["sh"]}).status_code==422
    from autoreels.orchestr import registered_runtime
    first=registered_runtime.snapshot(workspace)
    assert len(first[0])==64 and all(Path(p).is_absolute() for p in first[1:])
    with monkeypatch.context() as mp:
        mp.setenv("RENDER_PALETTE","neutral")
        with pytest.raises(ValueError,match="ambient renderer overrides"):
            registered_runtime.snapshot(workspace)
    assert registered_runtime.snapshot(workspace)==first
    original=staged_executor.run_supervised_bound
    launches=[]
    def child(ledger,bound,**kw):
        launches.append(bound.request.job_id)
        code="import time; time.sleep(20)" if outcome=="cancel" else "raise SystemExit(7)"
        kw.update(fixture_argv=(sys.executable,"-c",code),timeout_sec=10)
        return original(ledger,bound,**kw)
    monkeypatch.setattr(staged_executor,"run_supervised_bound",child)
    accepted=client.put(path,json=body)
    assert accepted.status_code==200,accepted.text
    assert accepted.json()["status"]=="queued" and not launches
    assert client.put(path,json=body).json()==accepted.json()
    if outcome=="cancel":
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future=pool.submit(registered_render.worker_once,tmp_root,config)
            end=time.monotonic()+7
            while time.monotonic()<end:
                current=client.get(path).json()
                if current["status"]=="running":
                    break
                time.sleep(0.05)
            assert current["status"]=="running",current
            cancel={**body,"action":"cancel","job_revision":current["job_revision"]}
            assert client.put(path,json={**cancel,"job_revision":999}).status_code==409
            response=client.put(path,json=cancel)
            assert response.status_code==200,response.text
            assert response.json()["status"] in ("cancelling","cancelled")
            assert future.result(timeout=12) is True
        expected="cancelled"
    else:
        if outcome=="drift":
            (workspace/"config/render.local.yaml").write_text("role: both\n# changed\n")
        elif outcome in ("restart","receipt_corrupt_running"):
            from autoreels.orchestr import execution
            _,db,_,_,_=registered_render._paths(workspace)
            with registered_render._ledger(db,writable=True) as ledger:
                ledger.apply(body["op_id"],0,execution.claim,registered_editor.TARGET,
                    "previous-worker",0,execution.MAX_LEASE_MS)
        if outcome in ("receipt_lost","receipt_corrupt_running"):
            from autoreels.orchestr import ingest
            receipt=ingest.fixture_receipt_path(workspace,config.binding)
            if outcome=="receipt_lost":
                receipt.unlink()
            else:
                receipt.write_text("invalid")
            assert client.get(path).json()["status"] in ("queued","running")
            assert not client.get(path).json()["artifact_ready"]
        assert registered_render.worker_once(tmp_root,config) is True
        expected="reconcile"
    assert registered_render.worker_once(tmp_root,config) is True
    final=client.get(path).json()
    assert final["status"]==expected and not final["artifact_ready"]
    assert client.get(path).json()==final
    assert client.put(path,json=body).json()==final
    assert launches==(["fixture-export"] if outcome in ("cancel","uncertain") else [])
    assert client.put(path,json={**body,"op_id":"another"}).status_code==409
    assert client.get(path+"/artifact?artifact="+"a"*64).status_code==409
    assert not (workspace/"reels-out").exists()


def test_registered_batch_default_off(client):
    assert client.get("/api/registered-batch").json()==[]
    assert client.put("/api/registered-batch",json=[]).status_code==409
    assert client.get("/api/registered-batch/artifact?artifact="+"a"*64+"&op_id=x").status_code==409


@pytest.mark.parametrize("outcome",["uncertain","cancel_before_claim","shutdown_active","shutdown_queued"])
def test_registered_batch_stops_remaining_members(client,tmp_root,monkeypatch,outcome):
    import shutil
    import sys
    import yaml
    from autoreels.orchestr import (settings,registered_editor,registered_render,registered_batch,
                                     pipeline_gateway,staged_executor)
    from tests.ui.registered_editor_fixture import provision
    raw=b"generated-batch-fixture"
    config=provision(tmp_root,raw,batch=True)
    workspace=tmp_root.with_name(tmp_root.name+"-batch")
    workspace.mkdir()
    for name in ("config","incoming","inputs","reviews"):
        (workspace/name).mkdir()
    repo=Path(__file__).resolve().parents[2]
    for name in ("r0.yaml","render.yaml","subtitles.yaml"):
        shutil.copyfile(repo/"config"/name,workspace/"config"/name)
    (workspace/"config/render.local.yaml").write_text("role: both\n")
    sub=workspace/"config/subtitles.yaml"
    cfg=yaml.safe_load(sub.read_text())
    cfg.update(font="DejaVu Sans",font_metrics="")
    sub.write_text(yaml.safe_dump(cfg))
    (workspace/"incoming"/config.binding.source_name).write_bytes(raw)
    assert pipeline_gateway.register_fixture_source(workspace,intent=config.binding.intent,
        inventory=registered_editor.inventory(),workspace_target_id=registered_editor.TARGET,
        verify=lambda p:None)==config.binding
    config=registered_editor.RegisteredEditorConfig(binding=config.binding,
        initial_plan_sha256=config.initial_plan_sha256,export_workspace=workspace,batch_mode=True)
    registered_render.provision(tmp_root,config)
    monkeypatch.setattr(settings,"settings",settings.Settings(root=tmp_root,registered_editor=config))
    path="/api/registered-batch"
    rows=client.get(path).json()
    assert [r["clip_alias"] for r in rows]==["r01","r02"]
    assert client.get("/api/registered-export").json()["status"]=="disabled"
    bodies=[{"action":"start","op_id":f"batch-{i}","editor_revision":r["editor_revision"],
        "plan_sha256":r["plan_sha256"],"clip_uid":r["clip_uid"],"job_revision":None} for i,r in enumerate(rows)]
    assert client.put(path,json=[bodies[0],bodies[0]]).status_code==422
    assert client.put(path,json=[bodies[0],{**bodies[1],"editor_revision":1}]).status_code==422
    assert client.put(path,json=[bodies[0],{**bodies[1],"clip_uid":"0"*64}]).status_code==409
    assert all(r["status"]=="idle" for r in client.get(path).json())
    launches=[]
    original=staged_executor.run_supervised_bound
    import threading
    import concurrent.futures
    import time
    stop=threading.Event()
    marker=workspace/"child-started"
    def child(ledger,bound,**kw):
        launches.append(bound.request.job_id)
        code=("import pathlib,time;pathlib.Path('child-started').touch();time.sleep(30)"
              if outcome=="shutdown_active" else "raise SystemExit(7)")
        kw.update(fixture_argv=(sys.executable,"-c",code),timeout_sec=10)
        return original(ledger,bound,**kw)
    monkeypatch.setattr(staged_executor,"run_supervised_bound",child)
    # Reverse selection order: the returned clip aliases must remain stable.
    bodies.reverse()
    accepted=client.put(path,json=bodies)
    assert accepted.status_code==200,accepted.text
    rows=accepted.json()
    assert [r["clip_alias"] for r in rows]==["r02","r01"]
    assert [r["status"] for r in rows]==["queued","queued"] and not launches
    assert client.put(path,json=bodies).json()==rows
    if outcome=="cancel_before_claim":
        cancel={**bodies[0],"action":"cancel","job_revision":rows[0]["job_revision"]}
        assert client.put(path,json=[cancel]).status_code==200
    if outcome=="shutdown_active":
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future=pool.submit(registered_batch.worker_loop,tmp_root,config,stop)
            try:
                end=time.monotonic()+7
                while time.monotonic()<end and not marker.exists():
                    time.sleep(0.025)
                assert marker.exists()
                assert client.get(path).json()[0]["status"]=="running"
            finally:
                stop.set()
            future.result(timeout=12)
    elif outcome=="shutdown_queued":
        stop.set()
        registered_batch.worker_loop(tmp_root,config,stop)
    else:
        assert registered_batch.worker_once(tmp_root,config) is True
    final=client.get(path).json()
    expected=(["cancelled","cancelled"] if outcome.startswith("shutdown_") else
              ["cancelled","reconcile"] if outcome=="cancel_before_claim" else ["reconcile","reconcile"])
    expected_launches=[] if outcome in ("cancel_before_claim","shutdown_queued") else [bodies[0]["op_id"]]
    assert [r["status"] for r in final]==expected
    assert launches==expected_launches
    assert registered_batch.worker_once(tmp_root,config) is True
    assert client.put(path,json=bodies).json()==final
    assert launches==expected_launches
    if outcome.startswith("shutdown_"):
        assert not any(r["artifact_ready"] for r in final)
        print("REV-02 PASS:",outcome,"no next child or accepted artifact")
    assert not any(r["artifact_ready"] for r in final)
    assert client.get(path+"/artifact?artifact="+"a"*64+"&op_id="+bodies[0]["op_id"]).status_code==409


def test_registered_shared_text_and_montage_history(client,tmp_root,monkeypatch):
    from autoreels.orchestr import settings,registered_editor
    from tests.ui.registered_editor_fixture import provision
    config=provision(tmp_root,b"generated-mixed-history",batch=True)
    monkeypatch.setattr(settings,"settings",settings.Settings(root=tmp_root,registered_editor=config))
    path="/api/registered-editor"
    initial=client.get(path).json()
    assert initial["removable_windows"]==[0,1]
    raw=(tmp_root/"reviews"/(registered_editor.STEM+".review.json")).read_bytes()
    def common(state,op_id):
        return dict(op_id=op_id,base_revision=state["revision"],base_plan_sha256=state["plan_sha256"],clip_uid=state["clip_uid"])
    edit={**common(initial,"mixed-edit"),"action":"edit","word_index":0,"expected_text":"Превет","replacement":"Привет"}
    edited=client.put(path,json=edit).json()
    cut={**common(edited,"mixed-cut"),"action":"remove-window","window_index":1}
    response=client.put(path+"/timeline",json=cut)
    assert response.status_code==200,response.text
    removed=response.json()
    assert removed["revision"]==2 and removed["removable_windows"]==[]
    assert [w["word"] for w in removed["plan"]["words"]]==["Привет","мир"]
    assert removed["plan"]["planned_duration_s"]==pytest.approx(2.1)
    assert client.put(path+"/timeline",json=cut).json()==removed
    assert client.put(path+"/timeline",json={**cut,"op_id":"stale-cut"}).status_code==409
    assert client.put(path+"/timeline",json={**common(removed,"last-cut"),"action":"remove-window","window_index":0}).status_code==409
    def nav(state,action,op_id):
        r=client.put(path+"/timeline",json={**common(state,op_id),"action":action,"window_index":None})
        assert r.status_code==200,r.text
        return r.json()
    restored=nav(removed,"undo","undo-cut")
    assert restored["plan_sha256"]==edited["plan_sha256"]
    reverted=nav(restored,"undo","undo-text")
    assert reverted["plan_sha256"]==initial["plan_sha256"]
    redone=nav(reverted,"redo","redo-text")
    assert redone["plan_sha256"]==edited["plan_sha256"]
    final=nav(redone,"redo","redo-cut")
    assert final["plan_sha256"]==removed["plan_sha256"]
    assert final["revision"]==6 and final["can_undo"] and not final["can_redo"]
    assert client.get(path).json()==final
    assert client.put(path,json=edit).json()==final
    assert (tmp_root/"reviews"/(registered_editor.STEM+".review.json")).read_bytes()==raw
    with registered_editor._store(tmp_root,config) as store:
        first=store._read(registered_editor.PROJECT,0).manifest()
        current=store.current(registered_editor.PROJECT).manifest()
        assert current.reels[1]==first.reels[1]
        assert current.reels[0].subtitles[2]==first.reels[0].subtitles[2]
        from autoreels.local.render import _assert_end_covers_last_word
        from autoreels.orchestr.registered_history import render_projection
        with pytest.raises(RuntimeError,match="last subtitle word start"):
            _assert_end_covers_last_word(current.reels[0],current.reels[0].playback_windows())
        projected=render_projection(current)
        assert [w.word for w in projected.reels[0].subtitles]==["Привет","мир"]
        assert projected.reels[0].segments==current.reels[0].segments
        assert projected.reels[1]==current.reels[1]
        _assert_end_covers_last_word(projected.reels[0],projected.reels[0].playback_windows())
        assert store.current(registered_editor.PROJECT).manifest()==current
        from autoreels import __main__ as cli
        with pytest.raises(ValueError,match="exact isolated render route"):
            cli.cmd_render(root=tmp_root,_registered_window_projection=True)


def test_registered_multi_clip_global_history(client,tmp_root,monkeypatch):
    from autoreels.orchestr import settings,registered_editor
    from tests.ui.registered_editor_fixture import provision
    config=provision(tmp_root,b"generated-multi-clip-history",batch=True,multi_edit=True)
    monkeypatch.setattr(settings,"settings",settings.Settings(root=tmp_root,registered_editor=config))
    path="/api/registered-editor"
    first=client.get(path).json()
    uids={x["clip_alias"]:x["clip_uid"] for x in first["clips"]}
    assert first["project_id"]==registered_editor.PROJECT
    assert first["clip_uid"]==uids["r01"]
    def select(uid):
        response=client.get(path,params={"clip_uid":uid})
        assert response.status_code==200,response.text
        return response.json()
    second=select(uids["r02"])
    assert second["revision"]==first["revision"]==0 and second["plan_sha256"]==first["plan_sha256"]
    assert second["clip_uid"]==uids["r02"] and second["removable_windows"]==[0,1]
    assert client.get(path,params={"clip_uid":"f"*64}).status_code==404
    assert client.get(path,params={"clip_uid":"x"*65}).status_code==422
    def common(state,op_id,uid):
        return dict(op_id=op_id,base_revision=state["revision"],base_plan_sha256=state["plan_sha256"],clip_uid=uid)
    def put(suffix,body):
        response=client.put(path+suffix,json=body)
        assert response.status_code==200,response.text
        return response.json()
    edit1={**common(first,"mc-edit-1",uids["r01"]),"action":"edit","word_index":0,
           "expected_text":"Превет","replacement":"Привет"}
    one=put("",edit1)
    two_view=select(uids["r02"])
    assert two_view["plan"]["words"][0]["word"]=="Втарой"
    edit2={**common(two_view,"mc-edit-2",uids["r02"]),"action":"edit","word_index":0,
           "expected_text":"Втарой","replacement":"Второй"}
    two=put("",edit2)
    cut={**common(two,"mc-cut-2",uids["r02"]),"action":"remove-window","window_index":1}
    three=put("/timeline",cut)
    assert three["undo_clip_uid"]==uids["r02"] and three["removable_windows"]==[]
    assert [w["word"] for w in three["plan"]["words"]]==["Второй","клип"]
    assert select(uids["r01"])["plan"]["words"][0]["word"]=="Привет"
    def nav(state,action,op_id,uid):
        return put("/timeline",{**common(state,op_id,uid),"action":action,"window_index":None})
    assert client.put(path+"/timeline",json={**common(three,"wrong-target",uids["r01"]),
        "action":"undo","window_index":None}).status_code==409
    four=nav(three,"undo","mc-undo-cut",uids["r02"])
    assert four["plan_sha256"]==two["plan_sha256"]
    five=nav(four,"undo","mc-undo-second",uids["r02"])
    assert five["plan_sha256"]==one["plan_sha256"] and five["undo_clip_uid"]==uids["r01"]
    six=nav(five,"undo","mc-undo-first",uids["r01"])
    assert six["plan_sha256"]==first["plan_sha256"] and six["redo_clip_uid"]==uids["r01"]
    seven=nav(six,"redo","mc-redo-first",uids["r01"])
    assert seven["plan_sha256"]==one["plan_sha256"] and seven["redo_clip_uid"]==uids["r02"]
    eight=nav(seven,"redo","mc-redo-second",uids["r02"])
    assert eight["plan_sha256"]==two["plan_sha256"]
    nine=nav(eight,"redo","mc-redo-cut",uids["r02"])
    assert nine["plan_sha256"]==three["plan_sha256"]
    assert put("",edit1)["revision"]==nine["revision"]
    assert client.put(path,json={**edit2,"op_id":"mc-stale"}).status_code==409
    ten=nav(nine,"undo","mc-undo-for-branch",uids["r02"])
    branch=put("",{**common(ten,"mc-branch",uids["r01"]),"action":"edit","word_index":0,
                   "expected_text":"Привет","replacement":"Здравствуй"})
    assert not branch["can_redo"] and branch["redo_clip_uid"] is None
    with registered_editor._store(tmp_root,config) as store:
        p=registered_editor.PROJECT
        assert store._read(p,one["revision"]).manifest().reels[1]==store._read(p,0).manifest().reels[1]
        assert store._read(p,three["revision"]).manifest().reels[0]==store._read(p,one["revision"]).manifest().reels[0]
        assert store._read(p,nine["revision"]).plan_bytes==store._read(p,three["revision"]).plan_bytes
        assert store.current(p).manifest().reels[1]==store._read(p,two["revision"]).manifest().reels[1]
    assert client.get(path).json()==branch
