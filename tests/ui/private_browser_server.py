"""Synthetic HTTPS server for browser acceptance only. Never uses the owner root."""
import hashlib
import os
import sys
from pathlib import Path

import uvicorn
from pydantic import SecretStr
from starlette.staticfiles import StaticFiles
from autoreels.orchestr import settings
from autoreels.orchestr.app import app

root = Path(os.environ["ARL_PRIVATE_TEST_ROOT"]).resolve()
autocut = sys.argv[1:] == ["--autocut"]
analysis = sys.argv[1:] == ["--analysis"]
full = sys.argv[1:] == ["--full-pipeline"]
library_full = sys.argv[1:] in (["--library-full"], ["--library-full-resume"])
library_resume = sys.argv[1:] == ["--library-full-resume"]
library = sys.argv[1:] == ["--library"] or library_full
port = 8768 if autocut or analysis or full or library else 8766
if library_resume:
    if not root.is_dir():
        raise ValueError("existing library required")
elif autocut or analysis or full or library:
    root.mkdir(mode=0o700)
else:
    source = root / "reels-out" / "DEMO"
    (source / "_gate" / "b").mkdir(parents=True)
    (source / "r01.mp4").write_bytes(b"0123456789")
    (source / "_gate" / "b" / "r01.mp4").write_bytes(b"variant")
from registered_pilot_bootstrap import prepare_registered_pilot, prepare_autocut_pilot
from registered_pilot_server import PilotServer
from autoreels.orchestr import registered_batch, registered_render
model_dir=None
if library_full:
    import pytest
    from autoreels.orchestr import local_library_worker
    seed=root.with_name(root.name+"-seed")
    repo=Path(__file__).resolve().parents[2]
    sys.path.insert(0,str(repo))
    try:
        if library_resume:
            model_dir,stubs=seed/"model",seed/"test-asr"
        else:
            from library_full_bootstrap import prepare
            with pytest.MonkeyPatch.context() as mp:
                model_dir,stubs=prepare(root,seed,mp)
    finally:
        sys.path.remove(str(repo))
    old=os.environ.get("PYTHONPATH","")
    os.environ["PYTHONPATH"]=str(stubs)+(os.pathsep+old if old else "")
    config=None
    executor=local_library_worker
elif library:
    config = None
    executor = None
elif full:
    import sqlite3
    import shutil
    import subprocess
    from contextlib import closing
    import pytest
    from test_real_staged_render import _exercise_local_pipeline, _stage_config
    from autoreels.orchestr import (editor_revisions, execution, ingest, local_intake,
        local_analysis_http, pipeline_gateway, registered_editor)
    base=root
    repo=Path(__file__).resolve().parents[2]
    sys.path.insert(0,str(repo))
    try:
        with pytest.MonkeyPatch.context() as mp:
            bound,db_path,source,stubs=_exercise_local_pipeline(base,mp,"editor",prepare_only=True)
            export=bound.control
            _stage_config(export,mp)
            (export/"incoming").mkdir()
            state=local_intake.view(bound.root,True)
            intent=ingest.SourceIntent(stem=bound.source_id,source_sha256=bound.source_sha256,
                source_size=state.size_bytes,target_id=registered_editor.TARGET,target_kind="desktop",mode="auto")
            incoming=export/"incoming"/(bound.source_id+".mp4")
            shutil.copyfile(source,incoming)
            from autoreels.core.media_input import restricted_input
            def verify(path):
                subprocess.run(["ffmpeg","-v","error","-xerror","-nostdin",*restricted_input(path,"mov"),
                    "-map","0:v:0","-map","0:a:0","-f","null","-"],check=True,capture_output=True,timeout=60)
            pipeline_gateway.register_fixture_source(export,intent=intent,
                inventory=registered_editor.inventory(),workspace_target_id=registered_editor.TARGET,verify=verify)
            editor=base/"editor"
            editor.mkdir(mode=0o700)
            with closing(sqlite3.connect(editor/registered_editor.DB)) as db:
                editor_revisions.Store(db)
            (export/registered_render.CONTROL/"worker").mkdir(parents=True,mode=0o700)
    finally:
        sys.path.remove(str(repo))
    # The test-only inference stubs are scoped to this generated server's
    # children; no real inference or owner media is authorized.
    old=os.environ.get("PYTHONPATH","")
    os.environ["PYTHONPATH"]=str(stubs)+(os.pathsep+old if old else "")
    root=bound.root
    control=local_analysis_http.FullControl(bound,db_path,editor)
    app.state.local_analysis=control
    config=None
    executor=local_analysis_http
elif analysis:
    # Separate fresh generated fixture. No pre-generated draft, no editor
    # config and no other imported source can authorize this worker.
    import sqlite3
    from contextlib import closing
    import pytest
    from test_real_staged_render import prepare_generated_autocut
    from autoreels.orchestr import execution, local_intake, local_analysis, local_analysis_http
    repo = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(repo))
    try:
        with pytest.MonkeyPatch.context() as mp:
            prepare_generated_autocut(root, root.with_name(root.name+"-seed"), mp,
                                      admit_first=True, prepare_only=True)
    finally:
        sys.path.remove(str(repo))
    source = local_intake.view(root, True)
    bound = local_analysis.bind(root, enabled=True, source_id=source.source_id,
                                source_sha256=source.source_sha256)
    export = root.with_name(root.name+"-export")
    export.mkdir(mode=0o700)
    db_path = export / "jobs.sqlite"
    with closing(sqlite3.connect(db_path)) as db:
        execution.Ledger(db)
    control = local_analysis_http.Control(bound, db_path)
    app.state.local_analysis = control
    config = None
    executor = local_analysis_http
else:
    config = (prepare_autocut_pilot if autocut else prepare_registered_pilot)(root, root.with_name(root.name+"-export"))
    executor = registered_render if autocut else registered_batch
settings.settings = settings.Settings(
    registered_editor=config,
    root=root, port=port, local_intake=autocut or analysis or full or library, local_library=library, local_library_model_dir=model_dir, private_origin=f"https://127.0.0.1:{port}",
    owner_digest=SecretStr(hashlib.sha256(b"synthetic-only-not-a-real-password").hexdigest()),
)
dist = Path(__file__).resolve().parents[2] / "ui" / "dist"
app.mount("/", StaticFiles(directory=dist, html=True), name="static")
# Explicit CI-owned worker, independent of the browser request lifecycle.
import threading
stop=threading.Event()
worker=None
if library_full:
    worker=threading.Thread(target=executor.worker_loop,args=(root,model_dir,stop),daemon=False)
    worker.start()
elif not library:
    worker=threading.Thread(target=executor.full_worker_loop if full else executor.worker_loop,
        args=(control,stop) if analysis or full else (root,config,stop),daemon=False)
    worker.start()
try:
    PilotServer(uvicorn.Config(app, host="127.0.0.1", port=port, proxy_headers=False, access_log=False,
                ssl_certfile=os.environ["ARL_PRIVATE_TEST_CERT"], ssl_keyfile=os.environ["ARL_PRIVATE_TEST_KEY"]), stop).run()
finally:
    stop.set()
    if worker is not None:
        worker.join()
    if not analysis and not full and not library:
        executor.worker_once(root,config,stop)
