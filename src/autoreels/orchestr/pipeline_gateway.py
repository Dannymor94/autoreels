"""The ONLY module that will call the pipeline (arl … --json) — nothing else in orchestr imports cloud/local/core internals."""

from . import render_targets

VERDICT_TAGS = [
    "cut_word",
    "foreign_speech_tail",
    "fade_on_word",
    "thought_unfinished",
    "start_cut",
    "start_context",
    "ends_on_filler",
    "jump_cut",
    "flicker",
    "squashed_frame",
    "video_freeze",
    "av_desync",
    "subtitle_mismatch",
    "keyword_missing",
    "tail_unnatural",
]


def capabilities() -> dict:
    return {
        "source": "fallback",
        "verdict_tags": VERDICT_TAGS,
    }


def render_inventory() -> render_targets.RenderInventory:
    return render_targets.inventory()


def catalog_history(root):
    """Read the existing local journal; never follow its stored source paths."""
    from autoreels.core.history import read_runs

    folder = root / "data"
    path = folder / "history.jsonl"
    if folder.is_symlink() or path.is_symlink():
        return []
    try:
        return [r for r in read_runs(path) if isinstance(r, dict)]
    except (OSError, UnicodeError):
        return []


def legacy_reviews(root, stem, clip):
    """Read unbound historical decisions only; do not activate them for review/export."""
    import json

    directory = root / "reviews"
    path = directory / "verdicts.jsonl"
    if directory.is_symlink() or path.is_symlink() or not path.is_file():
        return []
    rows = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("stem") != stem or row.get("rid") != clip:
                continue
            rows.append({
                "gate": str(row.get("gate") or ""),
                "verdict": str(row.get("verdict") or ""),
                "comment": str(row.get("note") or ""),
                "date": str(row.get("date") or ""),
            })
    except (OSError, UnicodeError):
        return []
    return rows[::-1]


def pipeline_settings(root, clips=None, profile=None):
    """Use the same validated loaders as CLI, never serialize their full models.

    This is a preview of two explicit overrides, not a fully effective job
    configuration. No process, provider, file mutation, or target discovery.
    """
    from autoreels.core.config import ConfigError, load_r0_config, load_render_config
    from . import pipeline_settings as view

    directory = root / "config"
    r0 = directory / "r0.yaml"
    render_file = directory / "render.yaml"
    local = directory / "render.local.yaml"
    analysis_status = view._file_status(root, r0)
    render_status = view._file_status(root, render_file)
    local_status = view._file_status(root, local)
    if local_status == "blocked":
        render_status = "blocked"

    analysis = None
    render = None
    if analysis_status == "configured":
        try:
            cfg = load_r0_config(r0)
            ac = cfg.autocut
            analysis = view.AnalysisDefaults(
                base_clips=ac.clips, clips_every_min=ac.clips_every_min,
                min_sec=ac.min_sec, target_sec=ac.target_sec, max_sec=ac.max_sec,
                configured_mode=ac.auto_mode,
                label_min_sec=cfg.min_duration, label_max_sec=cfg.max_duration,
            )
        except (ConfigError, OSError, ValueError):
            analysis_status = "invalid"
    if render_status == "configured":
        try:
            cfg = load_render_config(render_file, local_path=local)
            if len(cfg.scale) != 2 or any(x <= 0 for x in cfg.scale):
                raise ValueError("invalid render dimensions")
            profiles = [name for name in view.PROFILES if name in cfg.encoder.profiles]
            render = view.RenderDefaults(
                width=cfg.scale[0], height=cfg.scale[1],
                profile=cfg.encoder.profile if cfg.encoder.profile in profiles else None,
                profiles=profiles,
                role=cfg.role if cfg.role in ("analyze", "render", "both") else "unknown",
                loudnorm_enabled=cfg.audio_processing.loudnorm_enabled,
                denoise_enabled=cfg.audio_processing.denoise_enabled,
                music_enabled=cfg.music.enabled,
            )
        except (ConfigError, OSError, ValueError):
            render_status = "invalid"

    requested = clips is not None or profile is not None
    valid = (
        (clips is None or (type(clips) is int and 1 <= clips <= 1000 and analysis is not None))
        and (profile is None or (render is not None and profile in render.profiles))
    )
    return view.PipelineSettings(
        schema_version=1, analysis_status=analysis_status, analysis=analysis,
        render_status=render_status, render=render,
        draft_clips=clips if valid else None, draft_profile=profile if valid else None,
        preview_status=("valid" if valid else "blocked") if requested else "not_requested",
        execution_enabled=False,
    )



def configured_module_values(r0, render):
    """Project validated CLI config objects into the UI-203A module subset.

    Configured values are not proof of target support or actual run-time flags.
    Per-run overrides, stage prerequisites and manual edits stay separate.
    """
    from .presets import ModuleValue, Values

    return Values(
        hook_rescue=ModuleValue(automation_enabled=r0.autocut.hook_clauses_autocut),
        filler_cut=ModuleValue(output_enabled=r0.montage.filler_cut),
        two_shot=ModuleValue(output_enabled=render.two_shot),
        loudnorm=ModuleValue(output_enabled=render.audio_processing.loudnorm_enabled),
        denoise=ModuleValue(output_enabled=render.audio_processing.denoise_enabled),
        music=ModuleValue(output_enabled=render.music.enabled),
    )



def module_settings(root, choices):
    """Read the guarded CLI config; compare a draft without applying it.

    No real target is connected, so availability is false. No accepted project
    edits can be assessed without a bound revision. Applying is always disabled.
    """
    from autoreels.core.config import ConfigError, load_r0_config, load_render_config
    from . import module_settings as view, pipeline_settings as config_view, presets

    def unavailable(status):
        return view.ModuleSettingsView(
            schema_version=1, status=status, modules=[], invalidates=[],
            base_sha256=None, apply_enabled=False,
        )

    directory = root / "config"
    r0 = directory / "r0.yaml"
    render_file = directory / "render.yaml"
    local = directory / "render.local.yaml"
    required = [config_view._file_status(root, path) for path in (r0, render_file)]
    local_status = config_view._file_status(root, local)
    if "blocked" in required or local_status == "blocked":
        return unavailable("blocked")
    if "missing" in required:
        return unavailable("missing")
    try:
        baseline = configured_module_values(
            load_r0_config(r0), load_render_config(render_file, local_path=local)
        )
    except (ConfigError, OSError, ValueError):
        return unavailable("invalid")
    patches = {}
    for name in presets.MODULES:
        choice = choices.get(name)
        if choice is not None:
            flag = "automation_enabled" if name == "hook_rescue" else "output_enabled"
            patches[name] = {flag: choice == "on"}
    proposed = presets.overlay(baseline, presets.Overrides.model_validate(patches))
    diff = presets.preview(baseline, proposed, available=frozenset(),
                           accepted_output_modules=frozenset())
    rows = []
    for name in presets.MODULES:
        automation = name == "hook_rescue"
        flag = "automation_enabled" if automation else "output_enabled"
        rows.append(view.ModuleOption(
            module=name, kind="automation" if automation else "output",
            configured=getattr(getattr(baseline, name), flag),
            proposed=getattr(getattr(proposed, name), flag),
            available=False,
        ))
    return view.ModuleSettingsView(
        schema_version=1, status="configured", modules=rows,
        invalidates=list(diff.invalidates), base_sha256=diff.previous_sha256,
        apply_enabled=False,
    )



def _staged_file_identity(root, path):
    """Streaming full SHA-256 + stat identity; caller owns exclusive staging.

    Detect ordinary mutation/replacement during the read. Not a sandbox
    against a hostile local filesystem or a substitute for the process lock.
    """
    import hashlib
    import os
    import stat

    from .pathguard import safe_path

    def signature(st):
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns

    if not safe_path(root, path) or not path.is_file():
        raise ValueError("staged file unavailable")
    try:
        # Nonblocking open prevents a FIFO substituted between path checks
        # and open from hanging on POSIX. O_NOFOLLOW rejects final symlinks.
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as handle:
            before = os.fstat(handle.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise ValueError("staged file is not regular")
            h = hashlib.sha256()
            count = 0
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                h.update(block)
                count += len(block)
            if (count != before.st_size
                    or signature(before) != signature(os.fstat(handle.fileno()))
                    or not safe_path(root, path)
                    or signature(before) != signature(path.stat())):
                raise ValueError("staged file changed while hashing")
            return h.hexdigest(), signature(before)
    except OSError as exc:
        raise ValueError("staged file unavailable or changed") from exc


def bind_staged_source(root, *, intent, inventory, workspace_target_id):
    """Prepare an immutable reference to a new source in an isolated workspace.

    Trusted internal caller owns staging and supplies verified inventory and
    expected bytes. No HTTP, transfer, writes, process start or codec probing.
    Desktop/remote FFmpeg adapter only; mobile requires its own evidence.
    Recheck the binding and acquire the existing process lock before execution.
    """
    from pathlib import Path
    from . import catalog, ingest
    from .pathguard import safe_path

    intent = ingest.SourceIntent.model_validate_json(intent.model_dump_json())
    target = ingest.require_target(intent, inventory, workspace_target_id)
    if target.kind not in ("desktop", "remote"):
        raise ValueError("mobile staging adapter unavailable")
    root = Path(root)
    if not root.is_absolute() or not root.is_dir() or root.is_symlink():
        raise ValueError("explicit isolated root required")
    source = root / "inputs" / (intent.stem + ".mp4")
    if not safe_path(root, source) or not source.is_file():
        raise ValueError("source unavailable")
    # Catalog is the existing authority for new/unprocessed legacy locators.
    # Do not silently attach an incoming file to a previously used stem.
    rows = [r for r in catalog.list_projects(root, []) if r["stem"] == intent.stem]
    if len(rows) != 1 or rows[0]["status"] != "unprocessed":
        raise ValueError("source locator already used or ambiguous")
    sha, signature = _staged_file_identity(root, source)
    if sha != intent.source_sha256 or signature[2] != intent.source_size:
        raise ValueError("source bytes mismatch")
    return ingest.SourceBinding(intent=intent, adapter_version=target.adapter_version)


def register_fixture_source(root, *, intent, inventory, workspace_target_id, verify):
    """Trusted, isolated POSIX synthetic source admission; never an HTTP API.

    No owner media, network, worker activation or deletion of original bytes.
    Caller owns the fixture workspace and provides a decoder validator.
    """
    import hashlib
    import os
    import stat
    import tempfile
    from pathlib import Path
    from . import catalog, ingest, staged_executor
    from .pathguard import safe_path

    intent = ingest.SourceIntent.model_validate_json(intent.model_dump_json())
    target = ingest.require_target(intent, inventory, workspace_target_id)
    if target.kind not in ("desktop", "remote") or target.platform != "synthetic":
        raise ValueError("synthetic desktop/remote fixture required")
    if intent.source_size > 64 * 1024 * 1024:
        raise ValueError("fixture source exceeds byte limit")
    root = Path(root)
    if not root.is_absolute() or not root.is_dir() or root != root.resolve():
        raise ValueError("canonical isolated root required")
    name = intent.stem + ".mp4"
    incoming, destination = root / "incoming" / name, root / "inputs" / name
    for folder in (incoming.parent, destination.parent):
        if not safe_path(root, folder) or not folder.is_dir():
            raise ValueError("fixture directories unavailable")

    def expected(path):
        identity = _staged_file_identity(root, path)
        if identity[0] != intent.source_sha256 or identity[1][2] != intent.source_size:
            raise ValueError("source bytes mismatch")
        return identity

    def occupied():
        locators = (root / "inputs-archive" / name,
                    root / "manifests" / (intent.stem + ".json"),
                    root / "reviews" / (intent.stem + ".review.json"),
                    root / "reels-out" / intent.stem)
        if any(not safe_path(root, p) or os.path.lexists(p) for p in locators):
            raise ValueError("source locator already used or ambiguous")
        rows = [r for r in catalog.list_projects(root, []) if r["stem"] == intent.stem]
        if rows and (len(rows) != 1 or rows[0]["status"] != "unprocessed"
                     or not destination.is_file()):
            raise ValueError("source locator already used or ambiguous")

    def bind():
        return bind_staged_source(root, intent=intent, inventory=inventory,
                                  workspace_target_id=workspace_target_id)

    binding = ingest.SourceBinding(intent=intent, adapter_version=target.adapter_version)
    with staged_executor.fixture_lock(root):
        occupied()
        recorded = ingest.verify_fixture_receipt(root, binding)
        original = expected(incoming)
        if os.path.lexists(destination):
            if not recorded:
                raise ValueError("source destination already exists without binding")
            identity = expected(destination)
            verify(destination)
            if expected(destination) != identity or expected(incoming) != original:
                raise ValueError("fixture source changed")
            ingest.persist_fixture_receipt(root, binding)
            ingest.sync_directory(destination.parent)
            return bind()

        fd, tmp_name = tempfile.mkstemp(prefix=".ui-import-", suffix=".tmp",
                                        dir=destination.parent)
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as out:
                flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                with os.fdopen(os.open(incoming, flags), "rb") as src:
                    if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
                        raise ValueError("fixture source is not regular")
                    h = hashlib.sha256()
                    count = 0
                    for block in iter(lambda: src.read(1024 * 1024), b""):
                        count += len(block)
                        if count > intent.source_size:
                            raise ValueError("source bytes mismatch")
                        h.update(block)
                        out.write(block)
                    if count != intent.source_size or h.hexdigest() != intent.source_sha256:
                        raise ValueError("source bytes mismatch")
                out.flush()
                os.fsync(out.fileno())
            staged = expected(tmp)
            verify(tmp)
            if expected(tmp) != staged or expected(incoming) != original:
                raise ValueError("fixture source changed")
            occupied()
            if os.path.lexists(destination):
                raise ValueError("source destination already exists")
            ingest.persist_fixture_receipt(root, binding)
            # Same-filesystem publication without overwrite or rename fallback.
            try:
                os.link(tmp, destination, follow_symlinks=False)
            except FileExistsError as exc:
                raise ValueError("source destination already exists") from exc
            ingest.sync_directory(destination.parent)
            return bind()
        finally:
            tmp.unlink(missing_ok=True)


def render_staged_clip(root, *, stem, clip, gate, plan_sha256, run_render):
    """UI-204A: one staged H.264 clip through the existing render entry point.

    Trusted caller/test workspace only. The runner is injected, not exposed to
    HTTP or registered in the live job queue. Caller owns exclusive staging,
    config/assets and runtime isolation; this is not a real worker preflight.
    A byte digest is not a decoded-media validation or export approval.
    """
    import hashlib
    import re
    from pathlib import Path

    from autoreels.core.models import Manifest
    from .pathguard import safe_path

    root = Path(root)
    if not root.is_absolute() or not root.is_dir() or root.is_symlink():
        raise ValueError("explicit isolated root required")
    if not (re.fullmatch(r"[A-Za-z0-9_-]{1,64}", stem)
            and re.fullmatch(r"r[0-9]{2,6}", clip)
            and re.fullmatch(r"ui-[a-z0-9-]{1,60}", gate)
            and re.fullmatch(r"[0-9a-f]{64}", plan_sha256)):
        raise ValueError("invalid staged render identity")

    def read_bound(path):
        if not safe_path(root, path) or not path.is_file():
            raise ValueError("staged file unavailable")
        return path.read_bytes()

    manifest_path = root / "reviews" / (stem + ".review.json")
    plan_bytes = read_bound(manifest_path)
    if hashlib.sha256(plan_bytes).hexdigest() != plan_sha256:
        raise ValueError("stale plan")
    manifest = Manifest.model_validate_json(plan_bytes)
    # First acceptance slice only: simple staged source, full SHA, no external
    # source_path hint. Legacy/partial manifests require staging reconciliation.
    if (manifest.source != stem + ".mp4" or manifest.source_path
            or manifest.source_hash_scheme != "full"
            or sum(r.id == clip for r in manifest.reels) != 1):
        raise ValueError("unsupported staged plan")
    source = root / "inputs" / manifest.source
    source_identity = _staged_file_identity(root, source)
    if source_identity[0] != manifest.source_sha256:
        raise ValueError("source mismatch")

    out_dir = root / "reels-out"
    destination = out_dir / stem / "_gate" / gate
    if not safe_path(root, destination) or destination.exists():
        raise ValueError("staging gate already exists or is blocked")

    # Exact selected manifest and clip; no git pull, archive, encoder fallback,
    # automatic recrop, remote call, auto/LLM or legacy export.
    outputs = run_render(
        root=root, _manifest_paths=[manifest_path], reels_filter=clip,
        gate_name=gate, profile="h264", encoder="libx264",
        pull_first=False, archive_source=False, fallback=False,
        allow_stale=False, auto_recrop=False, _raise_on_failure=True,
    )
    expected = destination / (clip + ".mp4")
    if list(outputs) != [expected]:
        raise RuntimeError("staged render did not return the exact clip")
    if read_bound(manifest_path) != plan_bytes or _staged_file_identity(root, source) != source_identity:
        raise RuntimeError("staged input changed")
    digest, signature = _staged_file_identity(root, expected)
    if signature[2] == 0:
        raise RuntimeError("staged render returned empty bytes")
    return expected, digest
