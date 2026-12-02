"""INT-04A: existing CLI draft -> explicit subset -> existing apply."""
import hashlib
import json

import pytest

from autoreels.orchestrator.review_draft import read_draft, prepare_selection
from autoreels.core.models import Manifest
from tests.test_m231_trace import _montage_project


def test_autocut_draft_exact_selection(tmp_path, monkeypatch):
    proj = _montage_project(tmp_path)
    cli = proj["cli"]
    provider_calls = []
    def forbidden(*args, **kwargs):
        provider_calls.append(True)
        raise AssertionError("provider forbidden")
    monkeypatch.setattr(cli, "_make_pool", forbidden)
    monkeypatch.delenv("ARL_AUTOCUT_TRACE", raising=False)
    assert cli.cmd_autocut("v", root=tmp_path, cache_dir=str(tmp_path / "cache"),
        check=False, clips=2, llm="none", scenario=False) == 0
    draft = tmp_path / "reviews/v_auto_m56.txt"
    original = draft.read_bytes()
    snapshot = read_draft(tmp_path, "v")
    assert snapshot.candidates, "expected actual CLI-generated candidates"
    assert snapshot.draft_sha256 == hashlib.sha256(original).hexdigest()
    label = snapshot.candidates[0].label
    selection = prepare_selection(tmp_path, snapshot, (label,))
    assert selection.labels == (label,)
    from autoreels.cloud.montage import parse_montage
    entries, errors = parse_montage(selection.text)
    assert not errors and [e.label for e in entries] == [label]
    assert entries[0].raw == snapshot.candidates[0].line
    assert draft.read_bytes() == original and not provider_calls
    assert not (tmp_path / "reviews/v.review.json").exists()
    with pytest.raises(ValueError, match="unknown"):
        prepare_selection(tmp_path, snapshot, ("M99999",))
    with pytest.raises(ValueError, match="duplicate"):
        prepare_selection(tmp_path, snapshot, (label, label))
    draft.write_bytes(original + b"\n# changed\n")
    with pytest.raises(ValueError, match="snapshot changed"):
        prepare_selection(tmp_path, snapshot, (label,))
    draft.write_bytes(original)
    map_path = tmp_path / "transcripts/v.map.json"
    map_raw = map_path.read_bytes()
    map_path.write_bytes(map_raw + b"\n")
    with pytest.raises(ValueError, match="snapshot changed"):
        prepare_selection(tmp_path, snapshot, (label,))
    map_path.write_bytes(map_raw)
    assert prepare_selection(tmp_path, snapshot, (label,)) == selection
    assert not provider_calls


def test_selected_payload_uses_existing_apply_without_replanning(tmp_path, monkeypatch):
    # Reuse the production montage fixture and its known-valid exact review
    # lines. This test proves the selection payload is consumed by real apply;
    # the previous test proves actual cmd_autocut produces a readable snapshot.
    from autoreels import __main__ as cli
    from autoreels.cloud.blocks import _block_fingerprint
    from tests.test_montage import _source

    mpath = _source(tmp_path)
    manifest = Manifest.model_validate_json(mpath.read_text())
    tx = cli._resolve_cached_transcript(manifest, tmp_path / "cache")
    cfg = cli.load_r0_config(tmp_path / "config/r0.yaml")
    _, kept, _ = cli._review_block_set(tx, cfg, "lecture")
    (tmp_path / "transcripts").mkdir(exist_ok=True)
    (tmp_path / "transcripts/v.map.json").write_text(json.dumps(
        {"source_sha256":manifest.source_sha256,"units":[]}), encoding="utf-8")
    draft = tmp_path / "reviews/v_auto_m56.txt"
    draft.write_text(f"# source: manifests/v.json\n# blocks: {len(kept)}\n"
        f"# fingerprint: {_block_fingerprint(kept)}\n# format: compact\n"
        "M1 85 | 2.2-4 5.1-3 | t: Сборка\n"
        "M2 80 | 2.1-2 | t: Не выбрано\n"
        "#! M3 70 | 2.1-2\n", encoding="utf-8")
    snapshot = read_draft(tmp_path, "v")
    selected = prepare_selection(tmp_path, snapshot, ("M1",))
    out = tmp_path / "reviews/v_selected.txt"
    out.write_text(selected.text, encoding="utf-8")
    assert cli._blocks_do_apply(str(out), root=tmp_path,
        cache_dir=str(tmp_path / "cache"), labeler="auto") == 0
    plan = Manifest.model_validate_json((tmp_path / "reviews/v.review.json").read_text())
    assert len(plan.reels) == 1
    reel = plan.reels[0]
    assert reel.planned and reel.title_overlay == "Сборка"
    assert reel.montage and "2.2-4 5.1-3" in reel.montage
    assert plan.source_sha256 == manifest.source_sha256
    assert read_draft(tmp_path, "v") == snapshot
