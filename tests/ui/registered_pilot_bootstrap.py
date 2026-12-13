"""Shared trusted bootstrap for generated registered editor/FFmpeg fixtures.
No HTTP-provided paths, owner files, cloud providers or publication.
"""
import shutil
import subprocess
from pathlib import Path

import pytest
from autoreels.orchestr import pipeline_gateway, registered_editor, registered_render, registered_runtime
from registered_editor_fixture import provision
from test_real_staged_render import _stage_config


def prepare_registered_pilot(root: Path, export: Path):
    # Callers are test harnesses with trusted, distinct temporary workspaces.
    if not root.is_absolute() or root != root.resolve() or not root.is_dir():
        raise ValueError("canonical temporary editor root required")
    if not export.is_absolute() or export != export.resolve() or export.parent != root.parent or export == root:
        raise ValueError("separate temporary export sibling required")
    export.mkdir(mode=0o700)
    with pytest.MonkeyPatch.context() as mp:
        _stage_config(export, mp)
    _, ffmpeg, _ = registered_runtime.snapshot(export)
    filters = subprocess.run([ffmpeg, "-hide_banner", "-filters"], check=True,
                             capture_output=True, text=True, timeout=10).stdout
    if not any(len(line.split()) >= 2 and line.split()[1] == "ass" for line in filters.splitlines()):
        raise RuntimeError("FFmpeg libass filter required")
    fixture = root / "registered-source.mp4"
    subprocess.run([ffmpeg, "-v", "error", "-nostdin", "-n", "-f", "lavfi", "-i",
        "testsrc2=size=320x240:rate=30:duration=3", "-f", "lavfi", "-i",
        "sine=frequency=440:sample_rate=48000:duration=3", "-c:v", "libx264", "-threads", "2",
        "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-t", "3", str(fixture)],
        check=True, capture_output=True, timeout=30)

    def verify(path):
        subprocess.run([ffmpeg, "-v", "error", "-xerror", "-nostdin", "-i", str(path),
            "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-"],
            check=True, capture_output=True, timeout=30)

    config = provision(root, fixture.read_bytes(), verify, batch=True, multi_edit=True)
    (export / "incoming").mkdir()
    shutil.copyfile(fixture, export / "incoming" / config.binding.source_name)
    binding = pipeline_gateway.register_fixture_source(export, intent=config.binding.intent,
        inventory=registered_editor.inventory(), workspace_target_id=registered_editor.TARGET, verify=verify)
    if binding != config.binding:
        raise RuntimeError("export fixture binding mismatch")
    config = registered_editor.RegisteredEditorConfig(binding=binding,
        initial_plan_sha256=config.initial_plan_sha256, export_workspace=export, batch_mode=True)
    registered_render.provision(root, config)
    return config



def prepare_autocut_pilot(root: Path, export: Path):
    """Explicit test-only generated source and unaccepted prepared candidate."""
    import sqlite3
    import sys
    from contextlib import closing
    from autoreels.orchestr import autocut_editor_bridge, editor_revisions, review_draft
    from test_real_staged_render import prepare_generated_autocut
    if (not root.is_absolute() or root!=root.resolve() or not root.is_dir() or any(root.iterdir())
            or not export.is_absolute() or export!=export.resolve() or export.parent!=root.parent or export==root):
        raise ValueError("fresh isolated sibling workspaces required")
    # Local test helper imports the existing synthetic transcript fixture.
    repo=Path(__file__).resolve().parents[2]
    sys.path.insert(0,str(repo))
    export.mkdir(mode=0o700)
    try:
        with pytest.MonkeyPatch.context() as mp:
            (_, _, _, _, incoming, intent, inventory, binding,
             snapshot, _, decode, _) = prepare_generated_autocut(
                root, root.with_name(root.name+"-seed"), mp, target_id=registered_editor.TARGET)
            # The generated fixture has one candidate. No editor import until approval.
            if len(snapshot.candidates)!=1:
                raise RuntimeError("single generated proposal required")
            selection=review_draft.prepare_selection(root,snapshot,(snapshot.candidates[0].label,))
            plan_sha=autocut_editor_bridge.prepare_selection_plan(root,
                binding=binding,inventory=inventory,selection=selection)
            with closing(sqlite3.connect(root/registered_editor.DB)) as conn:
                editor_revisions.Store(conn)
            _stage_config(export,mp)
            shutil.copyfile(root/"config/r0.yaml",export/"config/r0.yaml")
            (export/"incoming").mkdir()
            shutil.copyfile(incoming,export/"incoming"/binding.source_name)
            if pipeline_gateway.register_fixture_source(export,intent=intent,inventory=inventory,
                    workspace_target_id=registered_editor.TARGET,verify=decode)!=binding:
                raise RuntimeError("export fixture binding mismatch")
    finally:
        sys.path.remove(str(repo))
    config=registered_editor.RegisteredEditorConfig(binding=binding,
        initial_plan_sha256=plan_sha,export_workspace=export,profile="autocut-v1",
        proposal_label=selection.labels[0],
        proposal_sha256=autocut_editor_bridge.proposal_identity(selection,plan_sha))
    if not registered_editor.awaiting_acceptance(root,config):
        raise RuntimeError("Autocut proposal already accepted")
    registered_runtime.snapshot(export)
    registered_render.provision(root,config)
    return config
