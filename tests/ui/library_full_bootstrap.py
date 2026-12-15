"""CI-only two-source provisioning using existing generated-media fixtures."""
import asyncio
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
from uuid import uuid4

from fastapi import Request

from autoreels.core.media_input import restricted_input
from autoreels.orchestr import (editor_revisions, execution, ingest, local_library,
    local_library_control, local_pipeline, pipeline_gateway, registered_editor,
    registered_render)
from test_real_staged_render import _exercise_local_pipeline, _stage_config, run


def prepare(root, seed, mp):
    seed.mkdir(mode=0o700)
    template, _, source, stubs = _exercise_local_pipeline(seed, mp, "editor", prepare_only=True)
    # Different generated audio, same duration/word-timestamp fixture.
    # Neither ASR nor MMS model inference is real in CI.
    second = seed / "generated-second.mp4"
    run("-v","error","-nostdin","-i",source,
        "-f","lavfi","-i","sine=frequency=660:sample_rate=48000",
        "-map","0:v:0","-map","1:a:0","-c:v","copy","-c:a","aac","-shortest",second)
    controls = []
    for path in (source, second):
        with path.open("rb") as handle:
            async def receive():
                block = handle.read(1024 * 1024)
                return {"type":"http.request","body":block,"more_body":bool(block)}
            req = Request({"type":"http","method":"PUT","headers":[
                (b"content-length",str(path.stat().st_size).encode())]},receive)
            project = asyncio.run(local_library.admit(root,True,"generated.mp4",str(uuid4()),req))
        project.analysis.mkdir()
        shutil.copytree(template.workspace/"config",project.analysis/"config")
        project.control.mkdir()
        _stage_config(project.control,mp)
        (project.control/"incoming").mkdir()
        intent = ingest.SourceIntent(stem=project.view.source_id,
            source_sha256=project.view.source_sha256,source_size=project.view.size_bytes,
            target_id=registered_editor.TARGET,target_kind="desktop",mode="auto")
        shutil.copyfile(path,project.control/"incoming"/(intent.stem+".mp4"))
        def verify(p):
            run("-v","error","-nostdin","-xerror",*restricted_input(p,"mov"),
                "-map","0:v:0","-map","0:a:0","-f","null","-")
        pipeline_gateway.register_fixture_source(project.control,intent=intent,
            inventory=registered_editor.inventory(),workspace_target_id=registered_editor.TARGET,verify=verify)
        (project.control/registered_render.CONTROL/"worker").mkdir(parents=True)
        project.editor.mkdir()
        with closing(sqlite3.connect(project.editor/registered_editor.DB)) as db:
            editor_revisions.Store(db)
        with closing(sqlite3.connect(project.control/"jobs.sqlite")) as db:
            execution.Ledger(db)
        bound=local_pipeline.bind(project.intake,project.analysis,project.control,enabled=True,
            source_id=project.view.source_id,source_sha256=project.view.source_sha256,model_dir=template.model_dir)
        controls.append(local_library_control.seal(root,True,bound=bound))
    assert len({c.bound.source_sha256 for c in controls})==2
    return template.model_dir,stubs
