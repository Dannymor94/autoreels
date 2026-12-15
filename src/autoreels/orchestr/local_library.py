"""D3A: persistent library of independent local intake workspaces.

Trusted opt-in storage only; no new DB, worker, HTTP route, model or
owner-media authorization. Each admission uses the existing streaming
intake and durable receipt. A request UUID identifies the directory,
while the generated source ID and full digest identify its contents.
Never move or overwrite an accepted source or a prepared workspace.
"""
from dataclasses import dataclass
import os
from pathlib import Path
import re

from fastapi import HTTPException, Request

from . import ingest, local_intake
from .pathguard import safe_path

MAX_PROJECTS = 128
DIRECTORY = ".local-library-v1"
WORKSPACES = frozenset(("intake", "analysis", "control", "editor"))


@dataclass(frozen=True)
class Project:
    request_id: str
    receipt: local_intake.Receipt
    directory: Path

    @property
    def intake(self):
        return self.directory / "intake"

    @property
    def analysis(self):
        return self.directory / "analysis"

    @property
    def control(self):
        return self.directory / "control"

    @property
    def editor(self):
        return self.directory / "editor"

    @property
    def view(self):
        return local_intake._view(self.receipt)


def _error(status, detail):
    return HTTPException(status, detail)


def _folder(root: Path, enabled: bool):
    if enabled is not True:
        raise _error(404, "local library disabled")
    folder = root / DIRECTORY
    if (not root.is_absolute() or root != root.resolve() or not root.is_dir()
            or not safe_path(root, folder)
            or (os.path.lexists(folder) and not folder.is_dir())):
        raise _error(503, "local library storage unavailable")
    return folder


def _directories(root, folder):
    if not os.path.lexists(folder):
        return []
    entries = []
    try:
        for path in folder.iterdir():
            if path.name == "lock":
                if not local_intake._regular(root, path):
                    raise ValueError("invalid library lock")
                continue
            if (not local_intake._request_id(path.name)
                    or not safe_path(root, path) or not path.is_dir()):
                raise ValueError("invalid project directory")
            entries.append(path)
            if len(entries) > MAX_PROJECTS:
                raise ValueError("library exceeds project limit")
        return sorted(entries, key=lambda p: p.name)
    except (OSError, ValueError):
        raise _error(503, "local library requires inspection") from None


def _project(root, directory):
    # A crashed import may leave an empty reserved directory. Do not remove
    # or pretend that it contains an accepted video. The same UUID can resume.
    try:
        for p in directory.iterdir():
            if p.name not in WORKSPACES or not safe_path(root, p) or not p.is_dir():
                raise ValueError("invalid project workspace")
        intake = directory / "intake"
        if not intake.is_dir():
            if any(directory.iterdir()):
                raise ValueError("workspaces without intake")
            return None
        receipt = local_intake._read_receipt(intake, local_intake._folder(intake))
        if receipt is None:
            if any(p.name != "intake" for p in directory.iterdir()):
                raise ValueError("workspaces without accepted source")
            return None
        if receipt.request_id != directory.name:
            raise ValueError("project request mismatch")
        return Project(directory.name, receipt, directory)
    except (OSError, ValueError):
        raise _error(503, "local project requires inspection") from None


def projects(root: Path, enabled: bool) -> tuple[Project, ...]:
    """Metadata only: reconstruct from receipts after restart, never hash media."""
    folder = _folder(root, enabled)
    found = []
    seen = set()
    for path in _directories(root, folder):
        project = _project(root, path)
        if project is None:
            continue
        sid = project.receipt.binding.intent.stem
        if sid in seen:
            raise _error(503, "duplicate local source identity")
        seen.add(sid)
        found.append(project)
    return tuple(found)


def lookup(root: Path, enabled: bool, *, source_id: str, source_sha256: str) -> Project:
    # Browser-visible source IDs/digests never become path selectors.
    if (not re.fullmatch(r"local-[0-9a-f]{32}", source_id)
            or not re.fullmatch(r"[a-f0-9]{64}", source_sha256)):
        raise _error(422, "invalid local source identity")
    for project in projects(root, enabled):
        intent = project.receipt.binding.intent
        if intent.stem == source_id:
            if intent.source_sha256 != source_sha256:
                raise _error(409, "local source identity changed")
            return project
    raise _error(404, "local source unavailable")


def verified_source(root: Path, enabled: bool, *, source_id: str, source_sha256: str):
    """Consumption still requires the existing exact full-byte verification."""
    project = lookup(root, enabled, source_id=source_id, source_sha256=source_sha256)
    receipt, source = local_intake.verified_source(project.intake, True,
        source_id=source_id, source_sha256=source_sha256)
    if receipt != project.receipt:
        raise _error(409, "local source receipt changed")
    return project, source


async def admit(root: Path, enabled: bool, name: str, request_id: str, request: Request):
    folder = _folder(root, enabled)
    if not local_intake._request_id(request_id) or not local_intake._valid_name(name):
        raise _error(422, "invalid file name or request identity")
    # Reuse the existing nonblocking filesystem lock and streaming intake.
    # Serialize admissions across the library, including the free-space check.
    # No lock is needed for reads of already atomically published receipts.
    with local_intake._lock(root, folder):
        entries = _directories(root, folder)
        directory = folder / request_id
        if directory not in entries:
            if len(entries) >= MAX_PROJECTS:
                raise _error(409, "local library project limit reached")
            directory.mkdir(mode=0o700)
            ingest.sync_directory(folder)
        else:
            existing = _project(root, directory)
            if existing is not None:
                # Do not consume a second upload or replace prior results.
                raise _error(409, "source already saved; refresh library")
        intake = directory / "intake"
        if not safe_path(root, intake):
            raise _error(503, "local intake unavailable")
        intake.mkdir(mode=0o700, exist_ok=True)
        ingest.sync_directory(directory)
        view = await local_intake.admit(intake, True, name, request_id, request)
        project = _project(root, directory)
        if project is None or project.view != view:
            raise _error(409, "local library publication unconfirmed")
        return project
