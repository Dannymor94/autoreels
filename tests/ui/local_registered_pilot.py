"""Explicit local synthetic acceptance launcher, not a production entrypoint."""
import argparse
import hashlib
import os
from pathlib import Path
import secrets
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import webbrowser

import uvicorn
from pydantic import SecretStr
from starlette.staticfiles import StaticFiles
from autoreels.orchestr import settings, registered_batch, registered_render
from registered_pilot_bootstrap import prepare_registered_pilot, prepare_autocut_pilot
from registered_pilot_server import PilotServer

PORT = 8767
ORIGIN = f"https://127.0.0.1:{PORT}"


def main(*, autocut=False):
    os.umask(0o077)
    repo = Path(__file__).resolve().parents[2]
    dist = repo / "ui" / "dist"
    if not (dist / "index.html").is_file():
        raise SystemExit("Build ui/dist before launching the synthetic pilot.")
    if os.name!="posix" or not all(hasattr(os,x) for x in ("waitid","WNOWAIT","killpg","P_PID")):
        raise SystemExit("Local POSIX process supervision is unavailable; no pilot started.")
    openssl = shutil.which("openssl")
    if not openssl:
        raise SystemExit("OpenSSL required for local synthetic HTTPS.")
    # Reserve the exact loopback port before creating any files. No fallback.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        try:
            listener.bind(("127.0.0.1", PORT))
        except OSError as exc:
            raise SystemExit(f"Cannot reserve local pilot port {PORT}; stop the existing listener.") from exc
        session = Path(tempfile.mkdtemp(prefix="autoreels-registered-pilot-")).resolve()
        if session.is_relative_to(repo):
            raise SystemExit("Temporary directory must be outside the repository.")
        print("Synthetic session (retained for review):", session, flush=True)
        root, export = session / "editor", session / "export"
        root.mkdir(mode=0o700)
        config = (prepare_autocut_pilot if autocut else prepare_registered_pilot)(root, export)
        executor = registered_render if autocut else registered_batch
        cert, key = session / "local.crt", session / "local.key"
        conf = session / "tls.cnf"
        conf.write_text("[req]\ndistinguished_name=dn\nprompt=no\nx509_extensions=ext\n[dn]\nCN=127.0.0.1\n[ext]\nsubjectAltName=IP:127.0.0.1\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n", encoding="ascii")
        subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-config", str(conf), "-keyout", str(key), "-out", str(cert)],
            check=True, capture_output=True, timeout=30)
        password = secrets.token_urlsafe(32)
        settings.settings = settings.Settings(root=root, port=PORT, registered_editor=config,
            private_origin=ORIGIN, owner_digest=SecretStr(hashlib.sha256(password.encode("ascii")).hexdigest()))
        from autoreels.orchestr.app import app
        app.mount("/", StaticFiles(directory=dist, html=True), name="static")
        stop = threading.Event()
        server = PilotServer(uvicorn.Config(app, host="127.0.0.1", port=PORT,
            proxy_headers=False, access_log=False, ssl_certfile=str(cert), ssl_keyfile=str(key)), stop)
        worker = threading.Thread(target=executor.worker_loop, args=(root, config, stop), daemon=False)
        fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text())).hexdigest()
        print("Editor:", ORIGIN + "/#/editor", "\nUser: owner\nTemporary password:", password,
              "\nSelf-signed certificate SHA-256:", fingerprint, "\nOnly generated media. No real files or provider calls.", flush=True)

        print("Certificate file:", cert, "\nBefore entering the password, verify the SHA-256 fingerprint and trust only this local leaf certificate. See docs/LOCAL_REGISTERED_PILOT.md. Do not bypass certificate checks.", flush=True)

        def open_when_ready():
            for _ in range(100):
                if stop.is_set():
                    return
                if server.started:
                    webbrowser.open(ORIGIN + "/#/editor")
                    return
                time.sleep(0.1)

        listener.listen(128)
        worker.start()
        threading.Thread(target=open_when_ready, daemon=True).start()
        try:
            server.run(sockets=[listener])
        finally:
            stop.set()
            print("Stopping pilot: cancelling active render and unstarted members; waiting for supervisor.", flush=True)
            worker.join()
            # Requests admitted before shutdown may finish during HTTP drain.
            # Reconcile any remaining queued members with stop already set.
            executor.worker_once(root, config, stop)
            print("Pilot worker stopped. Session retained:", session, flush=True)


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description="Generated synthetic acceptance pilot only")
    parser.add_argument("--autocut",action="store_true",help="Generated Autocut proposal with explicit browser acceptance, one export slot")
    main(autocut=parser.parse_args().autocut)
