"""Bounded smoke of the explicit local synthetic launcher, in existing UI CI."""
import hashlib
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
import time

import httpx


def test_local_registered_pilot(tmp_path):
    repo = Path(__file__).resolve().parents[2]
    base = "https://127.0.0.1:8767"
    log = tmp_path / "startup.log"
    env = dict(os.environ, TMPDIR=str(tmp_path), BROWSER="/bin/false",
               GROQ_API_KEY="", OPENROUTER_API_KEY="")
    with log.open("wb") as stream:
        process = subprocess.Popen([sys.executable, str(repo / "tests/ui/local_registered_pilot.py")],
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
                    break
                time.sleep(0.25)
            assert ready, "local synthetic launcher startup not confirmed"
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
                    raise RuntimeError("idle local synthetic launcher did not stop")
    print("PASS local authenticated synthetic launcher, isolated editor, idle actual ledger")
