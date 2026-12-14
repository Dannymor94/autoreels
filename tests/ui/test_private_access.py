"""UI-105 security boundary; all fixtures and credentials are synthetic."""
import hashlib
import json
from uuid import uuid4

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from autoreels.orchestr import settings
from autoreels.orchestr.app import app

ORIGIN = "https://gamebox.example.test"
PASSWORD = "synthetic-only-not-a-real-password"
AUTH = ("owner", PASSWORD)


def _peer(host):
    async def proxy(scope, receive, send):
        if scope["type"] == "http":
            scope = dict(scope, client=(host, 12345))
        await app(scope, receive, send)
    return proxy


@pytest.fixture()
def private(tmp_path, monkeypatch):
    root = tmp_path / "root"
    source = root / "reels-out" / "DEMO"
    (source / "_gate" / "b").mkdir(parents=True)
    (source / "r01.mp4").write_bytes(b"0123456789")
    (source / "_gate" / "b" / "r01.mp4").write_bytes(b"variant")
    monkeypatch.setattr(settings, "settings", settings.Settings(
        root=root, private_origin=ORIGIN,
        owner_digest=SecretStr(hashlib.sha256(PASSWORD.encode()).hexdigest()),
    ))
    with TestClient(_peer("127.0.0.1"), base_url=ORIGIN) as client:
        yield root, source, client


def test_private_auth_applies_to_all_reads_and_writes(private):
    root, _, c = private
    paths = ["/", "/docs", "/openapi.json", "/api/health", "/api/projects",
             "/api/sources", "/api/sources/DEMO/clips", "/api/render-targets", "/api/pipeline-settings", "/api/module-settings", "/api/jobs", "/api/clip-plan/DEMO/r01", "/api/synthetic-editor", "/api/synthetic-cut", "/api/registered-editor", "/api/registered-editor/timeline", "/api/registered-batch", "/api/registered-batch/artifact?artifact="+"a"*64+"&op_id=x", "/api/registered-export", "/api/registered-export/artifact?artifact="+"a"*64,
             "/api/reviews/DEMO/r01", "/api/comparisons/DEMO/r01?left=&right=_gate/b",
             "/api/thumb/DEMO/r01", "/api/media/DEMO/r01",
             "/api/media/DEMO/r01?artifact="+"a"*64]
    for path in paths:
        r = c.get(path, headers={"Range":"bytes=0-1","Tailscale-User-Login":"owner@example.test"})
        assert r.status_code == 401, path
        assert r.headers["cache-control"] == "no-store, private"
    assert c.get("/api/health", auth=("not-owner", PASSWORD)).status_code == 401
    assert c.get("/api/health", auth=("owner", "wrong")).status_code == 401
    assert c.put("/api/sources/DEMO/meta", json={"display_name":"bad"}).status_code == 401
    assert c.put("/api/jobs/" + str(uuid4()), json={"action":"create","target_kind":"mobile","outcome":"success"}).status_code == 401
    assert c.put("/api/jobs/" + str(uuid4()), auth=AUTH, json={"action":"create","target_kind":"mobile","outcome":"success"}).status_code == 403
    assert not (root/"reviews").exists()
    assert c.get("/api/health", auth=AUTH, headers={"Host":"attacker.example"}).status_code == 403
    assert c.get("/api/health", auth=AUTH, headers={"Origin":"https://attacker.example"}).status_code == 403
    assert c.get("/api/media/DEMO/r01", auth=AUTH, headers={"Sec-Fetch-Site":"cross-site"}).status_code == 403
    with TestClient(_peer("192.0.2.1"), base_url=ORIGIN) as outside:
        assert outside.get("/api/health", auth=AUTH, headers={"X-Forwarded-For":"127.0.0.1"}).status_code == 403
    health = c.get("/api/health", auth=AUTH)
    assert health.status_code == 200 and health.json()["root"] == "private"
    assert str(root) not in health.text
    assert health.headers["x-frame-options"] == "DENY"
    assert health.headers["referrer-policy"] == "no-referrer"


def test_private_owner_can_review_compare_and_seek(private):
    root, _, c = private
    headers = {"Origin":ORIGIN}
    assert c.get("/api/projects", auth=AUTH).json()[0]["stem"] == "DEMO"
    review = "/api/reviews/DEMO/r01"
    sha = c.get(review, auth=AUTH).json()["artifact_sha256"]
    body = {"request_id":str(uuid4()), "artifact_sha256":sha, "base_revision":None,
            "verdict":"keep", "comment":"synthetic", "position_s":0.0}
    assert c.put(review, auth=AUTH, json=body).status_code == 403
    assert c.put(review, auth=AUTH, headers={"Origin":"https://attacker.example"}, json=body).status_code == 403
    assert not (root/"reviews").exists()
    assert c.put(review, auth=AUTH, headers=headers, json=body).status_code == 200
    assert c.get(review, auth=AUTH).json()["current"]["verdict"] == "keep"
    pair = "/api/comparisons/DEMO/r01?left=&right=_gate/b"
    state = c.get(pair, auth=AUTH).json()
    choice = {"request_id":str(uuid4()), "left_sha256":state["left_sha256"],
              "right_sha256":state["right_sha256"], "base_revision":None,
              "winner":"_gate/b", "comment":"synthetic"}
    assert c.put(pair, auth=AUTH, headers=headers, json=choice).status_code == 200
    assert c.get(pair, auth=AUTH).json()["current"]["winner"] == "_gate/b"
    media = "/api/media/DEMO/r01?artifact=" + sha
    r = c.get(media, auth=AUTH, headers={"Range":"bytes=2-5"})
    assert r.status_code == 206 and r.content == b"2345"
    assert r.headers["cache-control"] == "no-store, private"
    for bad in ("bytes=0-1,3-4","garbage","bytes=999-","bytes=0-999999999999999999999"):
        assert c.get(media, auth=AUTH, headers={"Range":bad}).status_code == 416
    assert c.put("/api/sources/DEMO/meta", auth=AUTH, headers=headers,
                 json={"display_name":"x"*20000}).status_code == 413
    assert c.put("/api/sources/DEMO/meta", auth=AUTH, headers=headers,
                 content=b"not json").status_code == 415
    assert not (root/"reviews/verdicts.jsonl").exists()


def test_symlinks_and_sidecars_fail_closed(private, tmp_path):
    root, source, c = private
    secret = tmp_path / "secret.mp4"
    secret.write_bytes(b"never disclose")
    (source/"r99.mp4").symlink_to(secret)
    (source/"r01.txt").symlink_to(secret)
    (source/"r01.render.json").symlink_to(secret)
    other = root/"reels-out"/"OTHER"
    other.mkdir()
    (other/"r01.mp4").write_bytes(b"other source")
    (source/"r98.mp4").symlink_to(other/"r01.mp4")
    for clip in ("r99","r98"):
        assert c.get(f"/api/media/DEMO/{clip}", auth=AUTH).status_code == 404
        assert c.get(f"/api/reviews/DEMO/{clip}", auth=AUTH).status_code == 404
    assert c.get("/api/media/DEMO/r01?variant=_gate/..", auth=AUTH).status_code == 404
    rows = c.get("/api/sources/DEMO/clips", auth=AUTH).json()
    assert all(r["clip"]=="r01" and r["caption"] is None and r["fingerprint"] is None for r in rows)
    # A symlinked metadata destination must not be read or overwritten.
    outside = tmp_path/"external"
    outside.mkdir()
    (root/"reviews").symlink_to(outside, target_is_directory=True)
    assert c.put("/api/sources/DEMO/meta", auth=AUTH, headers={"Origin":ORIGIN},
                 json={"display_name":"bad"}).status_code == 409
    assert not list(outside.iterdir())
    # A whole reels-out symlink is also denied, not just child paths.
    (root/"reels-out").rename(root/"renamed")
    (root/"reels-out").symlink_to(root/"renamed", target_is_directory=True)
    assert c.get("/api/media/DEMO/r01", auth=AUTH).status_code == 404
    assert c.get("/api/sources", auth=AUTH).json() == []


def test_local_defaults_and_private_configuration(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "settings", settings.Settings(root=tmp_path))
    c = TestClient(app, base_url="http://127.0.0.1:8765")
    assert c.get("/api/health").json()["root"] == str(tmp_path)
    assert c.get("/api/health", headers={"Host":"attacker.example"}).status_code == 403
    assert c.get("/api/health", headers={"Origin":"https://attacker.example"}).status_code == 403
    digest = SecretStr("a"*64)
    for origin in ("http://example.test","https://example.test/path","https://user@example.test",
                   "https://example.test?x=1"):
        with pytest.raises(ValidationError):
            settings.Settings(root=tmp_path, private_origin=origin, owner_digest=digest)
    with pytest.raises(ValidationError):
        settings.Settings(root=tmp_path, private_origin=ORIGIN)
    assert PASSWORD not in repr(settings.Settings(root=tmp_path, private_origin=ORIGIN, owner_digest=digest))


def test_registered_editor_private_origin(private,monkeypatch):
    from tests.ui.registered_editor_fixture import provision
    root,_,c=private
    config=provision(root,b"generated-fixture-placeholder")
    monkeypatch.setattr(settings,"settings",settings.settings.model_copy(update={"registered_editor":config}))
    path="/api/registered-editor"
    assert c.get(path).status_code==401
    state=c.get(path,auth=AUTH).json()
    op={"action":"edit","op_id":"private1","base_revision":state["revision"],"base_plan_sha256":state["plan_sha256"],
        "clip_uid":state["clip_uid"],"word_index":0,"expected_text":"Превет","replacement":"Привет"}
    assert c.put(path,json=op,auth=AUTH).status_code==403
    assert c.put(path,json=op,auth=AUTH,headers={"Origin":"https://attacker.example"}).status_code==403
    assert c.put(path,json=op,auth=AUTH,headers={"Origin":ORIGIN}).json()["revision"]==1


def test_autocut_export_acceptance_storage_unavailable(private,monkeypatch):
    """Real private API, isolated synthetic DB; no render or source creation."""
    import sqlite3
    from contextlib import closing
    from autoreels.orchestr import ingest, registered_editor, editor_revisions, registered_render
    root, _, c = private
    workspace=root.with_name("export")
    workspace.mkdir()
    binding=ingest.SourceBinding(intent=ingest.SourceIntent(stem="v",source_sha256="a"*64,
        source_size=1,target_id=registered_editor.TARGET,target_kind="desktop",mode="auto"),
        adapter_version="fixture-v1")
    config=registered_editor.RegisteredEditorConfig(binding=binding,initial_plan_sha256="b"*64,
        export_workspace=workspace,profile="autocut-v1",proposal_label="M1",proposal_sha256="c"*64)
    monkeypatch.setattr(settings,"settings",settings.Settings(root=root,private_origin=ORIGIN,
        owner_digest=SecretStr(hashlib.sha256(PASSWORD.encode()).hexdigest()),registered_editor=config))
    endpoint="/api/registered-export"
    body={"action":"start","op_id":"storage-check","editor_revision":0,"plan_sha256":"b"*64,
          "clip_uid":"d"*64,"job_revision":None}
    db=root/registered_editor.DB
    with closing(sqlite3.connect(db)) as conn:
        editor_revisions.Store(conn)
    assert c.get(endpoint,auth=AUTH).json()["status"]=="disabled"
    assert c.put(endpoint,auth=AUTH,headers={"Origin":ORIGIN},json=body).status_code==409
    db.unlink()
    for corrupt in (False,True):
        if corrupt:
            db.write_bytes(b"not a sqlite database")
        for response in (c.get(endpoint,auth=AUTH),c.put(endpoint,auth=AUTH,headers={"Origin":ORIGIN},json=body)):
            assert response.status_code==503
            assert response.json()=={"detail":"registered export unavailable"}
        assert not (workspace/registered_render.CONTROL).exists()
        assert not (workspace/"reviews").exists()
    print("R04-02 PASS: disabled versus unavailable acceptance storage; no export admission")


def test_local_intake_boundary_and_persistence(private, monkeypatch, tmp_path):
    import os
    import shutil
    import subprocess
    from autoreels.orchestr import local_intake
    root, _, c = private
    endpoint="/api/local-intake"
    origin="https://127.0.0.1:8765"
    headers={"Origin":origin,"Content-Type":"application/octet-stream"}
    params={"name":"generated.mp4","request_id":str(uuid4())}
    assert c.get(endpoint,auth=AUTH).json()["enabled"] is False
    assert c.put(endpoint,params=params,content=b"data",auth=AUTH,headers={"Origin":ORIGIN,"Content-Type":"application/octet-stream"}).status_code==404
    assert not (root/".local-intake-v1").exists()
    assert "blob:" not in c.get("/api/health",auth=AUTH).headers["content-security-policy"]
    with pytest.raises(ValidationError):
        settings.Settings(root=root,local_intake=True)
    monkeypatch.setattr(settings,"settings",settings.Settings(root=root,local_intake=True,
        private_origin=origin,owner_digest=SecretStr(hashlib.sha256(PASSWORD.encode()).hexdigest())))
    with TestClient(_peer("127.0.0.1"),base_url=origin) as client:
        assert client.get(endpoint).status_code==401
        assert client.put(endpoint,params=params,content=b"data",headers=headers).status_code==401
        assert client.put(endpoint,params=params,content=b"data",auth=AUTH,headers={**headers,"Origin":ORIGIN}).status_code==403
        assert client.put(endpoint,params=params,content=b"data",auth=AUTH,headers={**headers,"Content-Length":str(4*1024**3+1)}).status_code==413
        assert client.put(endpoint,params=params,content=b"data",auth=AUTH,headers={**headers,"Content-Encoding":"gzip"}).status_code==415
        assert client.put("/api/sources/DEMO/meta",auth=AUTH,headers={"Origin":origin},json={"display_name":"x"*20000}).status_code==413
        assert not (root/".local-intake-v1").exists()
        assert client.put(endpoint,params={**params,"name":"../generated.mp4"},auth=AUTH,headers=headers,content=b"data").status_code==422
        assert client.put(endpoint,params=params,auth=AUTH,headers=headers,content=b"data").status_code==422
        folder=root/".local-intake-v1"
        assert not (folder/"accepted").exists() and not (folder/"incoming").exists()
        # Explicit retry cleans only the known orphan from an interrupted import.
        orphan=folder/"incoming";orphan.mkdir();(orphan/"source.bin").write_bytes(b"partial")
        assert client.put(endpoint,params=params,auth=AUTH,headers=headers,content=b"data").status_code==422
        assert not orphan.exists()
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            pytest.fail("actual local intake test needs media tools")
        generated=tmp_path/"generated.webm"
        subprocess.run(["ffmpeg","-nostdin","-v","error","-f","lavfi","-i","testsrc2=s=160x96:r=24","-t","1","-c:v","libvpx-vp9","-threads","2",str(generated)],check=True,timeout=30)
        raw=generated.read_bytes()
        with local_intake._lock(root,folder):
            assert client.put(endpoint,params=params,auth=AUTH,headers=headers,content=raw).status_code==409
        response=client.put(endpoint,params={**params,"name":"generated.webm"},auth=AUTH,headers=headers,content=raw)
        assert response.status_code==200,response.text
        data=response.json()
        assert data["source_sha256"]==hashlib.sha256(raw).hexdigest()
        assert data["size_bytes"]==len(raw) and data["codec"]=="vp9"
        assert (folder/"accepted"/"source.bin").read_bytes()==raw
        assert not (folder/"incoming").exists()
        assert client.get(endpoint,auth=AUTH).json()==data
        preview=endpoint+"/preview?sha256="+data["preview_sha256"]
        result=client.get(preview,auth=AUTH,headers={"Range":"bytes=0-31"})
        assert result.status_code==206 and len(result.content)==32
        assert client.get(endpoint+"/preview?sha256="+"0"*64,auth=AUTH).status_code==409
        assert client.put(endpoint,params=params,auth=AUTH,headers=headers,content=b"other").status_code==409
        assert client.get(endpoint,auth=AUTH).json()==data
        assert "media-src 'self' blob:;" in client.get("/api/health",auth=AUTH).headers["content-security-policy"]
        assert not (root/"inputs").exists() # Not registered with legacy fixture executor.
        original=folder/"accepted"/"source.bin"
        original.chmod(0o600)
        with original.open("r+b") as f:
            f.write(b"BAD!")
        assert client.get(endpoint,auth=AUTH).status_code==503
        assert client.get(preview,auth=AUTH).status_code==503


def test_local_intake_stream_interruption_and_owned_writer(tmp_path, monkeypatch):
    import asyncio
    import threading
    from types import SimpleNamespace
    from fastapi import HTTPException, Request
    from autoreels.orchestr import local_intake
    root=tmp_path.resolve()
    folder=root/".local-intake-v1"

    async def exercise(events, expected):
        events=iter(events)
        async def receive():
            return next(events)
        req=Request({"type":"http","method":"PUT","headers":[(b"content-length",b"8")]},receive)
        with pytest.raises(HTTPException) as failure:
            await local_intake.admit(root,True,"generated.mp4",str(uuid4()),req)
        assert failure.value.status_code==expected
        assert not (folder/"accepted").exists()
        assert not (folder/"incoming").exists()

    asyncio.run(exercise([{"type":"http.request","body":b"abc","more_body":True},
                          {"type":"http.disconnect"}],400))
    asyncio.run(exercise([{"type":"http.request","body":b"abc","more_body":False}],422))
    asyncio.run(exercise([{"type":"http.request","body":b"123456789","more_body":False}],413))
    with monkeypatch.context() as m:
        m.setattr(local_intake.shutil,"disk_usage",lambda _:SimpleNamespace(free=0))
        asyncio.run(exercise([],507))

    async def cancelled_writer():
        started,release=threading.Event(),threading.Event()
        def write():
            started.set()
            assert release.wait(5)
            return 3
        task=asyncio.create_task(local_intake._owned_call(write))
        try:
            for _ in range(100):
                if started.is_set():
                    break
                await asyncio.sleep(.01)
            assert started.is_set()
            task.cancel()
            await asyncio.sleep(.05)
            assert not task.done(),"cancelled request must still own its active writer"
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(cancelled_writer())
