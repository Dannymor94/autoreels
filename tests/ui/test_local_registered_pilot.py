"""Bounded smoke of the explicit local synthetic launcher, in existing UI CI."""
import asyncio
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import re
import ssl
import signal
import subprocess
import sys
import time

import httpx
import pytest


@pytest.mark.parametrize("active_shutdown", [False, True], ids=["idle", "sigint-during-http-drain"])
def test_local_registered_pilot(tmp_path, active_shutdown):
    repo = Path(__file__).resolve().parents[2]
    base = "https://127.0.0.1:8767"
    log = tmp_path / "startup.log"
    env = dict(os.environ, TMPDIR=str(tmp_path), BROWSER="/bin/false",
               GROQ_API_KEY="", OPENROUTER_API_KEY="")
    argv = [sys.executable, str(repo / "tests/ui/local_registered_pilot.py")]
    if active_shutdown:
        argv = [sys.executable, str(Path(__file__).resolve()), str(tmp_path)]
    with log.open("wb") as stream:
        process = subprocess.Popen(argv,
            cwd=repo, env=env, stdout=stream, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 45
            ready = False
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeError("local synthetic launcher exited before startup")
                text = log.read_text(encoding="utf-8", errors="replace")
                sessions = list(tmp_path.glob("autoreels-registered-pilot-*"))
                match = re.search(r"Temporary password: ([A-Za-z0-9_-]{43})", text)
                fingerprint = re.search(r"Self-signed certificate SHA-256: ([0-9a-f]{64})", text)
                if len(sessions) == 1 and match and fingerprint:
                    cert = sessions[0] / "local.crt"
                    der = ssl.PEM_cert_to_DER_cert(cert.read_text())
                    if hashlib.sha256(der).hexdigest() != fingerprint.group(1):
                        raise RuntimeError("synthetic certificate fingerprint mismatch")
                    context = ssl.create_default_context(cafile=str(cert))
                    with httpx.Client(verify=context, trust_env=False, timeout=1.5) as client:
                        try:
                            denied = client.get(base + "/api/health")
                        except httpx.TransportError:
                            time.sleep(0.25)
                            continue
                        assert denied.status_code == 401
                        auth = ("owner", match.group(1))
                        health = client.get(base + "/api/health", auth=auth)
                        assert health.status_code == 200 and health.json()["root"] == "private"
                        assert client.get(base + "/api/health", auth=auth,
                            headers={"Origin": "https://untrusted.invalid"}).status_code == 403
                        editor = client.get(base + "/api/registered-editor", auth=auth)
                        assert editor.status_code == 200
                        view = editor.json()
                        assert view["enabled"] and view["revision"] == 0
                        assert len(view["clips"]) == 2
                        batch = client.get(base + "/api/registered-batch", auth=auth)
                        assert batch.status_code == 200
                        assert [row["status"] for row in batch.json()] == ["idle", "idle"]
                        assert client.get(base + "/api/synthetic-cut", auth=auth).json()["enabled"] is False
                        ready = True
                        if active_shutdown:
                            _assert_active_shutdown(client, base, auth, batch.json(), process, tmp_path)
                    break
                time.sleep(0.25)
            assert ready, "local synthetic launcher startup not confirmed"
        finally:
            # Always release a test-only request even when an assertion fails.
            (tmp_path / "release-http").touch()
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
                    raise RuntimeError("idle local synthetic launcher did not stop")
    print("PASS local authenticated synthetic launcher, isolated editor, idle actual ledger")


def _await_file(path, timeout=7):
    deadline = time.monotonic() + timeout
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.025)
    assert path.exists(), "missing test marker: " + path.name


def _assert_active_shutdown(client, base, auth, rows, process, root):
    commands = [
        dict(action="start", op_id=f"sigint-{i}", editor_revision=row["editor_revision"],
             plan_sha256=row["plan_sha256"], clip_uid=row["clip_uid"], job_revision=None)
        for i, row in enumerate(rows)
    ]
    reply = client.put(base + "/api/registered-batch", auth=auth, json=commands,
                       headers={"Origin": base}, timeout=15)
    assert reply.status_code == 200
    assert [row["status"] for row in reply.json()] == ["queued", "queued"]
    _await_file(root / "child-started")
    assert [row["status"] for row in client.get(base + "/api/registered-batch", auth=auth).json()] == ["running", "queued"]
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        held = pool.submit(client.get, base + "/api/test-shutdown-hold", auth=auth, timeout=25)
        try:
            _await_file(root / "http-started")
            # Real signal to Uvicorn, not a direct stop.set() in this test.
            process.send_signal(signal.SIGINT)
            _await_file(root / "worker-result.json", timeout=7)
            result = json.loads((root / "worker-result.json").read_text())
            assert result == {"statuses": ["cancelled", "cancelled"], "artifacts": [False, False]}
            assert (root / "launches.txt").read_text().splitlines() == ["sigint-0"]
            assert not held.done(), "worker must finish while HTTP is still draining"
            assert process.poll() is None
        finally:
            (root / "release-http").touch()
        assert held.result(timeout=5).status_code == 200
    process.wait(timeout=15)
    print("REV-02 PASS: real SIGINT cancels active and queued clip before HTTP drain completes")


def _shutdown_harness(root):
    """Test subprocess only: actual launcher, controlled foreground child, held HTTP."""
    import local_registered_pilot
    from autoreels.orchestr import registered_batch, staged_executor
    from autoreels.orchestr.app import app

    @app.get("/api/test-shutdown-hold", include_in_schema=False)
    async def hold():
        (root / "http-started").touch()
        deadline = time.monotonic() + 20
        while not (root / "release-http").exists():
            if time.monotonic() >= deadline:
                raise RuntimeError("test request release timed out")
            await asyncio.sleep(0.025)
        return {"released": True}

    real_run = staged_executor.run_supervised_bound
    real_loop = registered_batch.worker_loop

    def controlled_run(ledger, bound, **kw):
        with (root / "launches.txt").open("a") as out:
            out.write(bound.request.job_id + "\n")
        code = ("import pathlib,sys,time;pathlib.Path(sys.argv[1]).touch();time.sleep(30)")
        kw.update(fixture_argv=(sys.executable, "-c", code, str(root / "child-started")),
                  timeout_sec=15)
        return real_run(ledger, bound, **kw)

    def report_loop(editor_root, config, stop):
        real_loop(editor_root, config, stop)
        rows = registered_batch.view(editor_root, config)
        temp = root / "worker-result.tmp"
        temp.write_text(json.dumps({"statuses": [r.status for r in rows],
                                    "artifacts": [r.artifact_ready for r in rows]}))
        temp.replace(root / "worker-result.json")

    staged_executor.run_supervised_bound = controlled_run
    registered_batch.worker_loop = report_loop
    local_registered_pilot.main()


if __name__ == "__main__":
    _shutdown_harness(Path(sys.argv[1]).resolve())
