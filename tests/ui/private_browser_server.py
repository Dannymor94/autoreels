"""Synthetic HTTPS server for browser acceptance only. Never uses the owner root."""
import hashlib
import os
import subprocess
from pathlib import Path

import uvicorn
from pydantic import SecretStr
from starlette.staticfiles import StaticFiles
from autoreels.orchestr import settings
from autoreels.orchestr.app import app

root = Path(os.environ["ARL_PRIVATE_TEST_ROOT"]).resolve()
source = root / "reels-out" / "DEMO"
(source / "_gate" / "b").mkdir(parents=True)
(source / "r01.mp4").write_bytes(b"0123456789")
(source / "_gate" / "b" / "r01.mp4").write_bytes(b"variant")
from registered_editor_fixture import provision
fixture_path=root/"registered-source.mp4"
subprocess.run(["ffmpeg","-v","error","-nostdin","-n","-f","lavfi","-i",
    "testsrc2=size=320x240:rate=30:duration=3","-f","lavfi","-i",
    "sine=frequency=440:sample_rate=48000:duration=3","-c:v","libx264","-threads","2",
    "-preset","ultrafast","-pix_fmt","yuv420p","-c:a","aac","-t","3",str(fixture_path)],
    check=True,capture_output=True,timeout=30)
def verify(path):
    subprocess.run(["ffmpeg","-v","error","-xerror","-nostdin","-i",str(path),
        "-map","0:v:0","-map","0:a:0","-f","null","-"],check=True,capture_output=True,timeout=30)
config=provision(root,fixture_path.read_bytes(),verify,batch=True,multi_edit=True)
# Dedicated sibling workspace; only the trusted CI bootstrap may stage it.
import shutil
import pytest
from test_real_staged_render import _stage_config
from autoreels.orchestr import pipeline_gateway,registered_editor,registered_render,registered_batch
export=root.with_name(root.name+"-export")
export.mkdir()
with pytest.MonkeyPatch.context() as mp:
    _stage_config(export,mp)
(export/"incoming").mkdir()
shutil.copyfile(fixture_path,export/"incoming"/config.binding.source_name)
assert pipeline_gateway.register_fixture_source(export,intent=config.binding.intent,
    inventory=registered_editor.inventory(),workspace_target_id=registered_editor.TARGET,verify=verify)==config.binding
config=registered_editor.RegisteredEditorConfig(binding=config.binding,
    initial_plan_sha256=config.initial_plan_sha256,export_workspace=export,batch_mode=True)
registered_render.provision(root,config)
settings.settings = settings.Settings(
    registered_editor=config,
    root=root, private_origin="https://127.0.0.1:8766",
    owner_digest=SecretStr(hashlib.sha256(b"synthetic-only-not-a-real-password").hexdigest()),
)
dist = Path(__file__).resolve().parents[2] / "ui" / "dist"
app.mount("/", StaticFiles(directory=dist, html=True), name="static")
# Explicit CI-owned worker, independent of the browser request lifecycle.
import threading
stop=threading.Event()
worker=threading.Thread(target=registered_batch.worker_loop,args=(root,config,stop),daemon=True)
worker.start()
try:
    uvicorn.run(app, host="127.0.0.1", port=8766, proxy_headers=False, access_log=False,
                ssl_certfile=os.environ["ARL_PRIVATE_TEST_CERT"], ssl_keyfile=os.environ["ARL_PRIVATE_TEST_KEY"])
finally:
    stop.set()
    worker.join(timeout=100)
