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
port = 8768 if autocut else 8766
if autocut:
    root.mkdir(mode=0o700)
else:
    source = root / "reels-out" / "DEMO"
    (source / "_gate" / "b").mkdir(parents=True)
    (source / "r01.mp4").write_bytes(b"0123456789")
    (source / "_gate" / "b" / "r01.mp4").write_bytes(b"variant")
from registered_pilot_bootstrap import prepare_registered_pilot, prepare_autocut_pilot
from registered_pilot_server import PilotServer
from autoreels.orchestr import registered_batch, registered_render
config = (prepare_autocut_pilot if autocut else prepare_registered_pilot)(root, root.with_name(root.name+"-export"))
executor = registered_render if autocut else registered_batch
settings.settings = settings.Settings(
    registered_editor=config,
    root=root, port=port, local_intake=autocut, private_origin=f"https://127.0.0.1:{port}",
    owner_digest=SecretStr(hashlib.sha256(b"synthetic-only-not-a-real-password").hexdigest()),
)
dist = Path(__file__).resolve().parents[2] / "ui" / "dist"
app.mount("/", StaticFiles(directory=dist, html=True), name="static")
# Explicit CI-owned worker, independent of the browser request lifecycle.
import threading
stop=threading.Event()
worker=threading.Thread(target=executor.worker_loop,args=(root,config,stop),daemon=False)
worker.start()
try:
    PilotServer(uvicorn.Config(app, host="127.0.0.1", port=port, proxy_headers=False, access_log=False,
                ssl_certfile=os.environ["ARL_PRIVATE_TEST_CERT"], ssl_keyfile=os.environ["ARL_PRIVATE_TEST_KEY"]), stop).run()
finally:
    stop.set()
    worker.join()
    executor.worker_once(root,config,stop)
