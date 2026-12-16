"""B2C: trusted offline transcript preparation for the exact imported original.

This is a worker-side stage, not an HTTP endpoint or a live launcher. The
caller owns a separate fresh private workspace and installed trusted local
model, plus supervision/authorization. No remote service or provider fallback.
Legacy CLI defaults remain unchanged. No fabricated transcript or acceptance.
"""
from pathlib import Path
import math
import json
import os
import shutil

from autoreels.cloud.extract_audio import extract_audio
from autoreels.cloud.transcribe import FasterWhisperBackend, transcribe, transcript_identity
from autoreels.core.calibration import load_or_auto_calibrate, _probe_frame_size_for_auto
from autoreels.core.config import load_render_config, load_r0_config
from autoreels.core.models import Manifest, Transcript
from autoreels.core import state
from . import local_intake, review_draft, staged_executor
from .pathguard import safe_path
from autoreels.local.align import LOCAL_MMS_WEIGHTS


def prepare(root: Path, workspace: Path, *, enabled: bool, source_id: str,
            source_sha256: str, model_dir: Path, language: str = "ru") -> tuple[Path, Transcript]:
    """Extract actual audio, run the existing offline ASR, write its Manifest.

    Fresh sibling workspace with only trusted config/ is required. No reuse
    of a legacy partial-hash manifest or old transcript; no overwrite/retry
    on a partial failure. The original remains in the immutable intake slot.
    This first preparation adapter supports MP4 only; MOV/WebM remain import
    and preview formats until the existing editor/render seam supports them.
    """
    if enabled is not True:
        raise ValueError("local transcription disabled")
    if (language not in ("ru", "en") or not workspace.is_absolute()
            or workspace != workspace.resolve() or workspace.parent != root.parent
            or workspace == root or not workspace.is_dir()
            or sorted(p.name for p in workspace.iterdir()) != ["config"]
            or not safe_path(workspace, workspace / "config")):
        raise ValueError("fresh trusted local analysis workspace required")
    if (not model_dir.is_absolute() or model_dir != model_dir.resolve()
            or not model_dir.is_dir() or any(not (model_dir / name).is_file()
                    for name in ("model.bin", "config.json", "tokenizer.json"))):
        raise ValueError("install the complete local Faster Whisper model first")
    with staged_executor.fixture_lock(root):
        receipt, original = local_intake.verified_source(root, enabled, source_id=source_id,
                                                        source_sha256=source_sha256)
        if Path(receipt.filename).suffix.lower() != ".mp4" or local_intake._format(original) != "mov":
            raise ValueError("local transcription preparation currently supports MP4")
        probe, ffmpeg = local_intake._tools()
        # Fixed source-name identity, no user path. Preserve the full digest.
        # Fresh config comes from the trusted caller, not from HTTP.
        render_cfg = load_render_config(workspace / "config/render.yaml")
        r0_cfg = load_r0_config(workspace / "config/r0.yaml")
        # Require room for the original copy plus the local audio/cache budget.
        # The existing audio configuration is trusted; no browser override.
        if shutil.disk_usage(workspace).free < receipt.binding.intent.source_size + 2 * 1024**3:
            raise ValueError("insufficient local analysis storage")
        for folder in ("inputs", "cache", "manifests", "transcripts", "reviews"):
            (workspace / folder).mkdir(mode=0o700)
        source = workspace / "inputs" / (source_id + ".mp4")
        with original.open("rb") as src, source.open("xb") as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
            dst.flush()
            os.fsync(dst.fileno())
        source.chmod(0o400)
        if (source.stat().st_size != receipt.binding.intent.source_size
                or state.file_sha256(source) != source_sha256
                or local_intake.verified_source(root, enabled, source_id=source_id,
                                                source_sha256=source_sha256)[0] != receipt):
            raise ValueError("local source changed during staging")
        setup = load_or_auto_calibrate(workspace / "calibrations", source_sha256, source.name,
            get_frame_size=lambda: _probe_frame_size_for_auto(source, ffprobe=probe, restricted_mp4=True))
        cache = workspace / "cache"
        audio = extract_audio(source, render_cfg.audio_extract, cache,
                              ffmpeg=ffmpeg, source_sha=source_sha256, restricted_mp4=True)
        backend = FasterWhisperBackend(model_size=str(model_dir), device="cpu",
                                       compute_type="int8", local_files_only=True)
        tx = transcribe(audio, cache, backend=backend, language=language,
                        chunking_cfg=r0_cfg.chunking, audio_cfg=render_cfg.audio_extract,
                        ffmpeg=ffmpeg)
        if (tx.source_sha256 != source_sha256 or tx.provider != "faster_whisper"
                or tx.model != str(model_dir)
                or any(not w.word.strip() or not math.isfinite(w.t0) or not math.isfinite(w.t1)
                       or not 0 <= w.t0 <= w.t1 <= receipt.duration_s + 0.5 for w in tx.words)
                or state.file_sha256(source) != source_sha256
                or local_intake.verified_source(root, enabled, source_id=source_id,
                                                source_sha256=source_sha256)[0] != receipt):
            raise ValueError("transcript or source identity invalid")
        from autoreels import __main__ as cli
        manifest = Manifest(source=source.name, source_sha256=source_sha256,
            source_hash_scheme="full", source_path="", source_kind=r0_cfg.source_kind,
            duration_preset=r0_cfg.duration_preset, setup=setup,
            run_key=cli._run_key(source_sha256, r0_cfg.duration_preset),
            transcript_params_key=transcript_identity(tx), reels=[])
        path = workspace / "manifests" / (source_id + ".json")
        with path.open("x", encoding="utf-8") as handle:
            handle.write(manifest.model_dump_json())
            handle.flush()
            os.fsync(handle.fileno())
        # No model was used for selecting clips here. An empty transcript is
        # valid (silence); the downstream coordinator must report no speech.
        return path, tx


def prepare_and_propose(root: Path, workspace: Path, *, enabled: bool,
                        source_id: str, source_sha256: str, model_dir: Path,
                        language: str = "ru") -> tuple[Path, Transcript, review_draft.DraftSnapshot | None]:
    """Trusted single-run preparation + existing offline CLI proposal stages.

    Caller must own this fresh isolated workspace and supervise the whole
    execution. No new HTTP route, job store or permission to process owner
    media. No model selection, implicit provider, rendering or acceptance.
    A silent source returns None; a checked draft with no candidates is an
    empty result, not a successful clip. Failed stages leave files in place.
    """
    if os.environ.get("ARL_AUTOCUT_TRACE"):
        raise ValueError("external Autocut trace destination not allowed")
    # Keep alignment mandatory for the full proposal pipeline. Fail before
    # staging if the explicitly installed local checkpoint is unavailable.
    checkpoint = model_dir / LOCAL_MMS_WEIGHTS
    if not safe_path(model_dir, checkpoint) or not checkpoint.is_file() or not checkpoint.stat().st_size:
        raise ValueError("complete local MMS_FA checkpoint required")
    path, tx = prepare(root, workspace, enabled=enabled, source_id=source_id,
                       source_sha256=source_sha256, model_dir=model_dir, language=language)
    if not tx.words:
        return path, tx, None

    from autoreels import __main__ as cli
    with staged_executor.fixture_lock(root):
        receipt, _ = local_intake.verified_source(root, enabled, source_id=source_id,
                                                    source_sha256=source_sha256)
        cache = workspace / "cache"
        tx_paths = sorted(cache.glob("*.transcript.json"))
        if len(tx_paths) != 1:
            raise ValueError("ambiguous analysis transcript")

        def read(p):
            return review_draft._read(workspace, p, review_draft.MAX_INPUT_BYTES)

        base_raw = read(path)
        manifest = Manifest.model_validate_json(base_raw)
        tx_raw = read(tx_paths[0])
        source = workspace / "inputs" / (source_id + ".mp4")
        if (manifest.source != source.name or manifest.source_hash_scheme != "full"
                or manifest.source_sha256 != source_sha256 or manifest.source_path
                or manifest.transcript_params_key != transcript_identity(tx)
                or Transcript.model_validate_json(tx_raw) != tx
                or not safe_path(workspace, source) or state.file_sha256(source) != source_sha256):
            raise ValueError("prepared analysis inputs changed")
        configs = sorted((workspace / "config").iterdir())
        config_bytes = {p.name: read(p) for p in configs}
        speech = workspace / "transcripts" / (source_id + ".speechmap.json")
        alignment = workspace / "transcripts" / (source_id + ".align.json")
        prosody = workspace / "transcripts" / (source_id + ".prosody.json")
        thought = workspace / "transcripts" / (source_id + ".map.json")
        draft = workspace / "reviews" / (source_id + "_auto_m56.txt")
        for p in (speech, alignment, prosody, thought, draft,
                  workspace / "reviews" / (source_id + ".review.json")):
            if not safe_path(workspace, p) or os.path.lexists(p):
                raise ValueError("analysis output already exists or blocked")

        # Use the acoustic map, not gaps in Whisper timestamps. Existing
        # CLI implements all proposal mechanics; never turn off check=True.
        if cli.cmd_speech_map(str(path), root=workspace, inputs_dir=str(workspace / "inputs"),
                              cache_dir=str(cache), restricted_mp4=True) != 0:
            raise ValueError("speech map preparation failed")
        speech_raw = read(speech)
        if json.loads(speech_raw).get("source_sha256") != source_sha256:
            raise ValueError("speech map source mismatch")
        # Reuse the same forced-alignment algorithm and transcript filtering
        # as arl align, with an explicit local-only MMS backend instead of
        # that legacy command's first-run model download.
        from autoreels.local import align
        from autoreels.cloud.edit import strip_credit_words
        from autoreels.core.config import load_r0_config
        from autoreels.local.prosody import load_prosody
        from autoreels.cloud.plan import load_alignment
        cfg = load_r0_config(workspace / "config/r0.yaml")
        kept = {round(w.t0 * 1000) for w in strip_credit_words(tx.words, cfg.credit_word_patterns)} if cfg.credit_word_patterns else {round(w.t0 * 1000) for w in tx.words}
        use = [round(w.t0 * 1000) in kept for w in tx.words]
        smap = json.loads(speech_raw)
        _, ffmpeg = local_intake._tools()
        payload = align.align_transcript(tx.words, use, align.ffmpeg_reader(source, ffmpeg, restricted_mp4=True),
            smap.get("intervals") or [], align.MMSBackend(local_model_dir=model_dir),
            total_sec=float(smap.get("duration_sec") or 0) or None)
        align.write_alignment(alignment, payload, source_sha256)
        if payload.get("failed_chunks"):
            raise ValueError("forced alignment failed")
        alignment_raw = read(alignment)
        verified_align = load_alignment(alignment, source_sha256)
        if (verified_align is None or verified_align.get("transcript") != align.transcript_identity(tx.words)
                or verified_align.get("source_sha256") != source_sha256):
            raise ValueError("forced alignment identity mismatch")
        needed = [w for w in tx.words if any(c.isalpha() for c in w.word) and not any(c.isdigit() for c in w.word)]
        keys = {round(w["t0"] * 1000) for w in verified_align["words"] if w.get("start") is not None}
        if needed and sum(round(w.t0 * 1000) in keys for w in needed) / len(needed) < 0.9:
            raise ValueError("forced alignment coverage below existing 90% gate")
        if cli.cmd_prosody(str(path), root=workspace, inputs_dir=str(workspace / "inputs"), restricted_mp4=True) != 0:
            raise ValueError("prosody preparation failed")
        prosody_raw = read(prosody)
        if load_prosody(prosody, source_sha256, verified_align) is None:
            raise ValueError("prosody identity mismatch")
        if cli.cmd_map(str(path), root=workspace, cache_dir=str(cache), llm="none") != 0:
            raise ValueError("thought map preparation failed")
        map_raw = read(thought)
        thoughtmap = json.loads(map_raw)
        if (thoughtmap.get("source_sha256") != source_sha256
                or thoughtmap.get("transcript_key") != manifest.transcript_params_key):
            raise ValueError("thought map identity mismatch")
        if cli.cmd_autocut(source_id, root=workspace, cache_dir=str(cache),
                           check=True, llm="none", scenario=False,
                           ac_over=["map_passport=rules"]) != 0:
            raise ValueError("Autocut preparation failed")
        snapshot = review_draft.read_draft(workspace, source_id)
        if (snapshot.recorded_source_id != "full:" + source_sha256
                or read(path) != base_raw or read(tx_paths[0]) != tx_raw
                or read(speech) != speech_raw or read(thought) != map_raw
                or read(alignment) != alignment_raw or read(prosody) != prosody_raw
                or {p.name: read(p) for p in sorted((workspace / "config").iterdir())} != config_bytes
                or state.file_sha256(source) != source_sha256
                or local_intake.verified_source(root, enabled, source_id=source_id,
                                                source_sha256=source_sha256)[0] != receipt
                or os.path.lexists(workspace / "reviews" / (source_id + ".review.json"))):
            raise ValueError("analysis inputs or acceptance changed")
        return path, tx, snapshot
