"""UI-204B: actual FFmpeg on generated fixtures, no owner media or providers."""
import hashlib
import json
import os
import shutil
import sqlite3

import pytest
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import yaml

from autoreels.core.models import Crop, Manifest, Reel, SetupProfile, Word
from autoreels.orchestr import execution, staged_executor


def run(*args, binary="ffmpeg"):
    return subprocess.run([binary, *map(str, args)], check=True,
                          capture_output=True, timeout=60).stdout


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _stage_config(tmp_path, monkeypatch):
    # This test is intentionally mandatory in its dedicated CI job. Missing
    # tools are failures, not skips. Neither media generation nor render is mocked.
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    assert ffmpeg and ffprobe
    repo = Path(__file__).resolve().parents[2]
    for folder in ("config", "inputs", "reviews"):
        (tmp_path / folder).mkdir()
    for name in ("render.yaml", "subtitles.yaml", "r0.yaml"):
        shutil.copyfile(repo / "config" / name, tmp_path / "config" / name)
    # Test-only fixed features: no speech analysis, facial inference, music,
    # automatic camera work, tail generation or hardware-specific fallback.
    # This tests the legacy trim/crop/scale/subtitle/encode route, not every effect.
    overlay = {
        "ffmpeg": ffmpeg, "role": "both", "scale": [360, 640],
        "encoder": {"preset": "ultrafast"},
        "speech_map": False, "music": {"enabled": False},
        "zoom": {"enabled": False}, "reel_framing": False,
        "close_from_face": False, "framing_source_fallback": False,
        "two_shot": False, "two_shot_auto": False,
        "cover": False, "cover_face": False, "vaapi_soft_retry": False,
        "continue_plate": False, "ending_loop": False, "end_freeze_sec": 0,
        "synthetic_tail_cfg": {"enabled": False},
        "audio_processing": {"dynamic_ending": False, "loudnorm_enabled": False,
                             "denoise_enabled": False, "fade_enabled": False,
                             "tail_video_fade": False},
    }
    (tmp_path / "config" / "render.local.yaml").write_text(
        yaml.safe_dump(overlay), encoding="utf-8")
    subtitle_file = tmp_path / "config" / "subtitles.yaml"
    subtitle_cfg = yaml.safe_load(subtitle_file.read_text(encoding="utf-8"))
    subtitle_cfg.update(font="DejaVu Sans", font_metrics="", fade_in_ms=0, fade_out_ms=0)
    subtitle_file.write_text(yaml.safe_dump(subtitle_cfg), encoding="utf-8")
    for key in ("RENDER_FFMPEG", "RENDER_PROFILE", "RENDER_ENCODER", "RENDER_PALETTE"):
        monkeypatch.delenv(key, raising=False)

    return ffprobe


@pytest.mark.parametrize("style", [None, "accent", dict(background=False,font_size=132,position_v=336,text_color="FF00FF")])
def test_actual_staged_render(tmp_path, tmp_path_factory, monkeypatch, style):
    ffprobe = _stage_config(tmp_path, monkeypatch)

    # Moving upper half (freeze detection has a real signal); solid black lower
    # half makes a burned subtitle independently detectable as bright pixels.
    from autoreels.orchestr import ingest, pipeline_gateway, render_targets
    (tmp_path / "incoming").mkdir()
    incoming = tmp_path / "incoming" / "DEMO.mp4"
    run("-hide_banner", "-loglevel", "error", "-nostdin",
        "-f", "lavfi", "-i", "testsrc2=size=640x240:rate=30:duration=4",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=4",
        "-vf", "pad=640:480:0:0:black", "-c:v", "libx264", "-threads", "2",
        "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac",
        "-ar", "48000", "-t", "4", "-movflags", "+faststart", incoming)
    source_sha = sha(incoming)
    target = render_targets.RenderTarget(target_id="ci-desktop", kind="desktop",
        platform="synthetic", availability="ready", authorized=True,
        adapter_version="fixture-v1", capabilities=["render"])
    inventory = render_targets.RenderInventory(schema_version=1, modes=[],
        targets=[target], execution_enabled=True)
    intent = ingest.SourceIntent(stem="DEMO", source_sha256=source_sha,
        source_size=incoming.stat().st_size, target_id="ci-desktop",
        target_kind="desktop", mode="manual")
    def verify_source(path):
        run("-v", "error", "-xerror", "-nostdin", "-i", path,
            "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-")
    binding = pipeline_gateway.register_fixture_source(tmp_path, intent=intent,
        inventory=inventory, workspace_target_id="ci-desktop", verify=verify_source)
    source = tmp_path / "inputs" / binding.source_name
    assert source.is_file() and sha(source) == sha(incoming) == source_sha
    manifest = Manifest(
        source=source.name, source_sha256=source_sha,
        duration_preset="shorts", run_key="synthetic",
        setup=SetupProfile(setup_id="synthetic", crop=Crop(x=184, y=0, w=270, h=480),
                           frame=[640, 480], scale=[360, 640]),
        reels=[
            Reel(id="r01", start=0.5, end=3.5, score=80, hook="h",
                 title="synthetic", description="synthetic",
                 subtitles=[Word(word="ПРИВЕТ", t0=0.9, t1=2.8)], subtitle_style=style),
            Reel(id="r02", start=0.0, end=3.0, score=70, hook="h",
                 title="unused", description="unused"),
        ],
    )
    plan = tmp_path / "reviews" / "DEMO.review.json"
    plan.write_text(manifest.model_dump_json(), encoding="utf-8")
    plan_sha = sha(plan)
    config_before = {p.name: sha(p) for p in (tmp_path / "config").iterdir()}

    bound = staged_executor.bind_registered_fixture(tmp_path, source_binding=binding,
        inventory=inventory, workspace_target_id="ci-desktop", accepted_plan_sha256=plan_sha,
        job_id="fixture-job", clip="r01", gate="ui-ffmpeg")
    assert bound.request.plan_sha256 == plan_sha
    observed = {}

    def validate(output):
        assert output == tmp_path / "reels-out/DEMO/_gate/ui-ffmpeg/r01.mp4"
        assert sha(source) == source_sha and sha(plan) == plan_sha
        assert {p.name: sha(p) for p in (tmp_path / "config").iterdir()} == config_before
        assert not (tmp_path / "inputs-archive").exists()
        assert sorted(p.name for p in output.parent.glob("*.mp4")) == ["r01.mp4"]

        info = json.loads(run("-v", "error", "-show_streams", "-show_format",
                              "-of", "json", output, binary=ffprobe))
        video = next(s for s in info["streams"] if s["codec_type"] == "video")
        audio = next(s for s in info["streams"] if s["codec_type"] == "audio")
        assert video["codec_name"] == "h264" and audio["codec_name"] == "aac"
        assert (video["width"], video["height"]) == (360, 640)
        vd, ad = float(video["duration"]), float(audio["duration"])
        assert abs(vd - 3.0) <= 0.10
        assert abs(ad - vd) <= 0.05
        # All video and audio packets must decode, not just container metadata.
        run("-v", "error", "-xerror", "-nostdin", "-i", output,
            "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-")
        def bright_pixels(at):
            data = run("-v", "error", "-nostdin", "-ss", str(at), "-i", output,
                       "-frames:v", "1", "-vf", "crop=360:280:0:360,format=gray",
                       "-threads", "1", "-f", "rawvideo", "-")
            assert len(data) == 360 * 280
            return sum(x > 200 for x in data)
        before, during = bright_pixels(0.1), bright_pixels(1.0)
        if style is None:
            assert during > before + 50, (before, during)
        if style=="accent" or isinstance(style,dict):
            rgb=run("-v","error","-nostdin","-ss","1","-i",output,"-frames:v","1",
                    "-vf","crop=360:280:0:360,format=rgb24","-threads","1","-f","rawvideo","-")
            colors=zip(rgb[0::3],rgb[1::3],rgb[2::3])
            pixels=sum(r>150 and b>150 and g<100 for r,g,b in colors) if isinstance(style,dict) else sum(r>150 and g>120 and b<90 for r,g,b in colors)
            assert pixels>50, pixels
            print(f"FUNC-02 PASS: explicit caption color pixels={pixels}")
        observed.update(video=vd, audio=ad, before=before, during=during, sha=sha(output))

    with closing(sqlite3.connect(tmp_path / "fixture-jobs.sqlite")) as db:
        ledger = execution.Ledger(db)
        queued = ledger.submit(bound.request)
        assert queued.status == "queued"
        job = staged_executor.run_supervised_bound(
            ledger, bound, worker_id="ci-worker", clock_ms=lambda: time.monotonic_ns() // 1_000_000,
            fixture_argv=(sys.executable, str(Path(__file__).with_name("staged_fixture_child.py")),
                          str(tmp_path), "DEMO", "r01", "ui-ffmpeg"),
            verify=validate, timeout_sec=30,
        )
        assert job.status == "success" and job.artifact_sha256 == observed["sha"]
        assert ledger.get("fixture-job") == job
        assert ledger.submit(bound.request) == job
        if style is None:
            second = staged_executor.bind_registered_fixture(tmp_path, source_binding=binding,
                inventory=inventory, workspace_target_id="ci-desktop", accepted_plan_sha256=plan_sha,
                job_id="fixture-job-2", clip="r02", gate="ui-ffmpeg-2")
            invoked = []
            def validate_second(output):
                assert output.name == "r02.mp4"
                streams = json.loads(run("-v", "error", "-show_streams", "-of", "json",
                                         output, binary=ffprobe))["streams"]
                assert {s["codec_name"] for s in streams} == {"h264", "aac"}
                run("-v", "error", "-xerror", "-nostdin", "-i", output,
                    "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-")
            def run_next(item):
                invoked.append(item.clip)
                return staged_executor.run_supervised_bound(ledger, item, worker_id="ci-worker",
                    clock_ms=lambda:time.monotonic_ns()//1_000_000,
                    fixture_argv=(sys.executable, str(Path(__file__).with_name("staged_fixture_child.py")),
                                  str(tmp_path), item.stem, item.clip, item.gate),
                    verify=validate_second, timeout_sec=30)
            result = staged_executor.run_fixture_batch(ledger, (bound, second), run_one=run_next)
            assert result.blocked_job_id is None and [j.status for j in result.jobs] == ["success", "success"]
            assert invoked == ["r02"]
            assert staged_executor.run_fixture_batch(ledger, (bound, second), run_one=run_next) == result
            assert invoked == ["r02"] and sha(source) == source_sha and sha(plan) == plan_sha
            print("FUNC-06A PASS: two exact H.264/AAC clips, no duplicate execution")
            # INT-06A: the same accepted plan is edited in the existing Store;
            # render exact edited bytes in a separate registered test workspace.
            from autoreels.orchestr import accepted_editor, editor_revisions
            export_root = tmp_path_factory.mktemp("int06a")
            _stage_config(export_root, monkeypatch)
            (export_root / "incoming").mkdir()
            shutil.copyfile(incoming, export_root / "incoming/DEMO.mp4")
            export_binding = pipeline_gateway.register_fixture_source(export_root,
                intent=intent, inventory=inventory, workspace_target_id="ci-desktop",
                verify=verify_source)
            assert export_binding == binding
            with closing(sqlite3.connect(tmp_path / "editor.sqlite")) as edb:
                store = editor_revisions.Store(edb)
                rev = accepted_editor.import_registered_plan(tmp_path, store,
                    project_id="int06a", source_binding=binding, inventory=inventory,
                    workspace_target_id="ci-desktop", accepted_plan_sha256=plan_sha)
                uid = dict(rev.clip_uids)["r01"]
                corrected = store.correct(editor_revisions.Correction(
                    op_id="word-edit", project_id="int06a", clip_uid=uid,
                    base_revision=0, base_plan_sha256=rev.plan_sha256,
                    word_index=0, expected_text="ПРИВЕТ", replacement="МИР"))
                def prepare(revision):
                    return accepted_editor.prepare_registered_export(tmp_path, export_root, store,
                        project_id="int06a", source_binding=binding, inventory=inventory,
                        workspace_target_id="ci-desktop", initial_plan_sha256=plan_sha,
                        expected_revision=revision.number, expected_plan_sha256=revision.plan_sha256,
                        clip_uid=uid, job_id="edited-fixture", gate="ui-ffmpeg")
                with pytest.raises(editor_revisions.Conflict, match="stale export revision"):
                    prepare(rev)
                assert not (export_root / "reviews/DEMO.review.json").exists()
                prepared = prepare(corrected)
                assert prepared == prepare(corrected)
                assert prepared.revision == 1 and prepared.bound.request.plan_sha256 == corrected.plan_sha256
                assert (export_root / "reviews/DEMO.review.json").read_bytes() == corrected.plan_bytes
                assert sha(plan) == plan_sha and store.current("int06a") == corrected
                assert corrected.manifest().reels[0].subtitles[0].word == "МИР"
                # INT-08A: one accepted editor revision, two distinct clips,
                # one existing Ledger. Reuse the generated-media fixture.
                uid2=dict(corrected.clip_uids)["r02"]
                def prepare_batch(selections):
                    return accepted_editor.prepare_registered_batch(tmp_path,export_root,store,
                        project_id="int06a",source_binding=binding,inventory=inventory,
                        workspace_target_id="ci-desktop",initial_plan_sha256=plan_sha,
                        expected_revision=corrected.number,expected_plan_sha256=corrected.plan_sha256,
                        selections=selections)
                with pytest.raises(ValueError,match="duplicate batch identity"):
                    prepare_batch(((uid,"one","ui-ffmpeg"),(uid,"two","ui-ffmpeg-2")))
                with pytest.raises(editor_revisions.Conflict,match="unknown batch clip"):
                    prepare_batch(((uid,"one","ui-ffmpeg"),("0"*64,"two","ui-ffmpeg-2")))
                selections=((uid,"edited-fixture","ui-ffmpeg"),
                            (uid2,"edited-fixture-2","ui-ffmpeg-2"))
                batch=prepare_batch(selections)
                assert batch.items[0]==prepared and batch==prepare_batch(selections)
                assert all(item.revision==corrected.number and item.plan_sha256==corrected.plan_sha256
                           for item in batch.items)
                # Further editor change must not silently replace the frozen
                # stage. Exact accepted revision remains independently renderable.
                store.correct(editor_revisions.Correction(
                    op_id="word-undo", project_id="int06a", clip_uid=uid,
                    base_revision=1, base_plan_sha256=corrected.plan_sha256,
                    word_index=0, expected_text="МИР", replacement="ПРИВЕТ", action="undo"))
                with pytest.raises(editor_revisions.Conflict, match="stale export revision"):
                    prepare(corrected)
                with pytest.raises(editor_revisions.Conflict, match="another plan"):
                    prepare(store.current("int06a"))
                assert sha(export_root / "reviews/DEMO.review.json") == corrected.plan_sha256
            with closing(sqlite3.connect(export_root / "jobs.sqlite")) as xdb:
                xledger = execution.Ledger(xdb)
                reserved=staged_executor.admit_fixture_batch(xledger,batch.bounds)
                assert [j.status for j in reserved]==["queued","queued"]
                assert all(j.request.plan_sha256==corrected.plan_sha256 for j in reserved)
                def validate_edited(output):
                    verify_source(output)
                    streams = json.loads(run("-v","error","-show_streams","-of","json",
                                             output,binary=ffprobe))["streams"]
                    assert {s["codec_name"] for s in streams} == {"h264","aac"}
                    # Same source, timing and style, different exact subtitle.
                    # Compare decoded lower-frame pixels, not only plan metadata.
                    def pixels(path):
                        return run("-v","error","-nostdin","-ss","1","-i",path,
                            "-frames:v","1","-vf","crop=360:280:0:360,format=gray",
                            "-threads","1","-f","rawvideo","-")
                    original = pixels(tmp_path / "reels-out/DEMO/_gate/ui-ffmpeg/r01.mp4")
                    edited = pixels(output)
                    assert len(original) == len(edited) == 360*280
                    assert sum(x>200 for x in edited)>50
                    assert sum(abs(a-b)>40 for a,b in zip(original,edited))>50
                batch_launches=[]
                def run_batch_item(bound):
                    batch_launches.append(bound.clip)
                    return staged_executor.run_supervised_bound(xledger,bound,
                        worker_id="ci-worker",clock_ms=lambda:time.monotonic_ns()//1_000_000,
                        fixture_argv=(sys.executable,str(Path(__file__).with_name("staged_fixture_child.py")),
                                      str(export_root),bound.stem,bound.clip,bound.gate),
                        verify=validate_edited if bound.clip=="r01" else validate_second,timeout_sec=30)
                finished=staged_executor.run_fixture_batch(xledger,batch.bounds,run_one=run_batch_item)
                assert finished.blocked_job_id is None and [j.status for j in finished.jobs]==["success","success"]
                assert batch_launches==["r01","r02"]
                assert staged_executor.run_fixture_batch(xledger,batch.bounds,run_one=run_batch_item)==finished
                assert batch_launches==["r01","r02"]
                print("INT-08A PASS: one accepted editor revision, atomic two-clip admission, real MP4s, no replay")
                assert sha(plan)==plan_sha and sha(source)==source_sha
                assert sha(export_root/"reviews/DEMO.review.json")==corrected.plan_sha256
                print("INT-06A PASS: exact corrected editor revision rendered, original unchanged, later edits not substituted")

    print(f"UI-204B PASS: 360x640 H264/AAC; video={observed['video']:.3f}s "
          f"audio={observed['audio']:.3f}s; full decode; subtitle pixels "
          f"{observed['before']}->{observed['during']}; source/plan/config unchanged; "
          f"artifact_sha256={observed['sha']}; supervised child and ledger success")


def test_static_synthetic_preview_asset():
    # Fixed generated three-second fixture, not user media. Verify the exact
    # bytes, duration and full decoder acceptance once in the existing job.
    path = Path(__file__).resolve().parents[2] / "ui/public/synthetic-editor-preview.mp4"
    assert sha(path) == "c87ea2fffefd6d17905ec71cef3ad94659ff1fbee110fb670aab2ac1e43d3848"
    info = json.loads(run("-v","error","-show_streams","-of","json",path,binary="ffprobe"))
    video, = info["streams"]
    assert video["codec_name"] == "h264"
    assert (video["width"],video["height"],int(video["nb_frames"])) == (96,160,45)
    assert float(video["duration"]) == 3.0
    run("-v","error","-xerror","-nostdin","-i",path,"-f","null","-")


@pytest.mark.parametrize("reorder,trim,rated", [(False, False, False), (True, False, False), (True, True, False), (True, False, True)])
def test_render_removed_sentence_audio_is_absent(tmp_path, monkeypatch, reorder, trim, rated):
    """Planner-selected audio cut reaches actual decoded FFmpeg output.

    Three generated audio tones represent distinct artificial sentences.
    No recorded speech or owner footage. Verify the omitted middle tone
    against both retained tones, not merely plan metadata or subtitles.
    """
    import numpy as np
    from autoreels.cloud.plan import ManualPlanParams, build_manual_plan
    from autoreels.orchestr import sentence_edit

    ffprobe = _stage_config(tmp_path, monkeypatch)
    # Disable optional seam dissolves for a measurable hard-cut fixture.
    cfg = tmp_path / "config/render.local.yaml"
    overlay = yaml.safe_load(cfg.read_text())
    overlay.update(same_shot_dissolve_frames=0, two_shot_xfade=False)
    overlay["audio_processing"]["video_xfade_sec"] = 0.0
    cfg.write_text(yaml.safe_dump(overlay), encoding="utf-8")
    source = tmp_path / "inputs/DEMO.mp4"
    tones = (440, 880, 1320)
    args = ["-hide_banner", "-loglevel", "error", "-nostdin",
            "-f", "lavfi", "-i", "testsrc2=size=640x240:rate=30:duration=6"]
    for hz in tones:
        args += ["-f", "lavfi", "-i", f"sine=frequency={hz}:sample_rate=48000:duration=1.6"]
    filters = ";".join(
        f"[{i}:a]adelay=200:all=1,apad=pad_dur=0.2[a{i}]" for i in range(1,4)
    ) + ";[a1][a2][a3]concat=n=3:v=0:a=1[a]"
    run(*args, "-filter_complex", filters, "-map", "0:v:0", "-map", "[a]",
        "-vf", "pad=640:480:0:0:black", "-c:v", "libx264", "-threads", "2",
        "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac",
        "-ar", "48000", "-t", "6", "-movflags", "+faststart", source)
    source_sha = sha(source)

    words = [Word(word=text,t0=i*2.0,t1=i*2.0+1.9)
             for i,text in enumerate(("НАЧАЛО.","УБИРАЕМ.","КОНЕЦ."))]
    sentences = [[w] for w in words]
    smap = {"words":[{"idx":i,"t0":w.t0,"t1":w.t1,"audible_start":i*2.0+0.2,
                      "audible_end":i*2.0+1.8} for i,w in enumerate(words)], "boundaries":[]}
    params = ManualPlanParams(seam_pad_sec=0.15) if trim else ManualPlanParams()
    order = (1,2,3)
    args = dict(sentences=sentences,words=words,smap=smap,params=params,source_duration=6.0)
    baseline = build_manual_plan(**args,play=order)
    base = Reel(id="r01",start=baseline.start,end=baseline.end,score=80,hook="",
                title="fixture",description="fixture",planned=True,
                segments=[s for w in baseline.body for s in w.segments()],
                subtitles=baseline.subtitles, tail_last_word_end=baseline.last_audible_end,
                tail_next_word_start=baseline.next_onset)
    proposal = sentence_edit.remove_sentences(base,play=order,selected=(2,),**args)
    cut = proposal.plan
    segments = [s for w in cut.body for s in w.segments()]
    assert len(segments)==2 and [w.word for w in cut.subtitles]==["НАЧАЛО.","КОНЕЦ."]
    reel = base.model_copy(update={"start":cut.start,"end":cut.end,
        "segments":segments,"subtitles":cut.subtitles,
        "tail_last_word_end":cut.last_audible_end,"tail_next_word_start":cut.next_onset})
    if reorder:
        reel = sentence_edit.reorder_sentences(reel, play=(1,3), order=(3,1), **args)
        assert [w.word for w in reel.subtitles] == ["КОНЕЦ.","НАЧАЛО."]
        if trim:
            before = reel.playback_duration()
            old = reel.effective_segments()[0]
            reel = sentence_edit.trim_silence(reel, play=(3,1), segment_index=0,
                                             start=max(old.start,4.125),
                                             end=min(old.end,5.875), **args)
            assert reel.playback_duration() < before - 0.10
            assert [w.word for w in reel.subtitles] == ["КОНЕЦ.","НАЧАЛО."]
    else:
        reel = reel.model_copy(update={"head_first_word_start":0.2,"subtitle_gate":cut.end})
    if rated:
        # Exact source/output frame grid, inside the verified 200 ms silence.
        segments = [s.model_copy(update={"start":st,"end":en})
                    for s,(st,en) in zip(reel.effective_segments(),[(4.1,5.9),(0.1,1.9)])]
        reel = reel.model_copy(update={"start":segments[0].start,"end":segments[-1].end,
            "segments":segments,"window_rates":[0.5,2.0]})
    segments = reel.effective_segments()
    reel.check_segments()
    manifest = Manifest(source=source.name,source_sha256=source_sha,
        duration_preset="shorts",run_key="synthetic-cut",
        setup=SetupProfile(setup_id="synthetic",crop=Crop(x=184,y=0,w=270,h=480),
                           frame=[640,480],scale=[360,640]),reels=[reel])
    plan = tmp_path / "reviews/DEMO.review.json"
    plan.write_text(manifest.model_dump_json(), encoding="utf-8")
    plan_sha = sha(plan)
    expected = sum((s.end-s.start)/rate for s,rate in zip(segments,reel.window_rates or [1]*len(segments)))

    def decode(path):
        pcm = run("-v","error","-nostdin","-i",path,"-map","0:a:0",
                  "-ac","1","-ar","48000","-f","s16le","-")
        return np.frombuffer(pcm,dtype="<i2").astype(np.float64)/32768

    def peaks(samples):
        # Integrate energy close to each tone across overlapping 100 ms
        # analysis windows, rather than a single FFT across cut boundaries.
        n = 4800
        win = np.hanning(n)
        bins = [round(hz*n/48000) for hz in tones]
        energy = np.zeros(3)
        for start in range(0,len(samples)-n+1,n//2):
            spec = np.abs(np.fft.rfft(samples[start:start+n]*win))**2
            energy += [float(spec[k-1:k+2].sum()) for k in bins]
        return energy

    source_energy = peaks(decode(source))
    assert min(source_energy)>0.1*max(source_energy), source_energy
    bound = staged_executor.bind(tmp_path,job_id="cut-fixture",target_id="ci-desktop",
                                stem="DEMO",clip="r01",gate="ui-ffmpeg")
    observed={}
    def validate(output):
        info=json.loads(run("-v","error","-show_streams","-of","json",output,binary=ffprobe))
        v=next(s for s in info["streams"] if s["codec_type"]=="video")
        a=next(s for s in info["streams"] if s["codec_type"]=="audio")
        assert v["codec_name"]=="h264" and a["codec_name"]=="aac"
        vd,ad=float(v["duration"]),float(a["duration"])
        assert abs(vd-expected)<=0.15, (vd,expected)
        assert abs(vd-ad)<=0.05, (vd,ad)
        run("-v","error","-xerror","-nostdin","-i",output,"-map","0:v:0","-map","0:a:0","-f","null","-")
        samples=decode(output)
        energy=peaks(samples)
        # Both kept tones must be substantially present. Check the first and
        # last half separately as well, so reorder/duplication cannot pass.
        assert energy[0]>0.25*source_energy[0] and energy[2]>0.25*source_energy[2], energy
        assert energy[1]<0.001*min(energy[0],energy[2]), energy
        split=round((segments[0].end-segments[0].start)/(reel.window_rates[0] if rated else 1)*48000) if rated else len(samples)//2
        first=peaks(samples[:split])
        last=peaks(samples[split:])
        a_idx,b_idx=(2,0) if reorder else (0,2)
        assert first[a_idx]>10*first[b_idx] and last[b_idx]>10*last[a_idx], (first,last)
        assert sha(source)==source_sha and sha(plan)==plan_sha
        assert not (tmp_path/"inputs-archive").exists()
        observed.update(duration=vd,removed_ratio=float(energy[1]/min(energy[0],energy[2])),
                        artifact=sha(output))

    with closing(sqlite3.connect(tmp_path/"cut-jobs.sqlite")) as db:
        ledger=execution.Ledger(db)
        ledger.submit(bound.request)
        job=staged_executor.run_supervised_bound(
            ledger,bound,worker_id="ci-worker",clock_ms=lambda:time.monotonic_ns()//1_000_000,
            fixture_argv=(sys.executable,str(Path(__file__).with_name("staged_fixture_child.py")),
                          str(tmp_path),"DEMO","r01","ui-ffmpeg"),
            verify=validate,timeout_sec=30)
        assert job.status=="success" and job.artifact_sha256==observed["artifact"]
    print(f"UI-402D/402C/303E PASS: reorder={reorder}, trim={trim}, rated={rated}; cut fixture duration={observed['duration']:.3f}s; "
          f"removed/kept tone energy={observed['removed_ratio']:.8f}; "
          "kept tones in order; A/V decode and ledger success")


def test_variable_speed_ffmpeg_hard_cut_primitive(tmp_path):
    """Actual FFmpeg experiment, not yet a production-renderer integration."""
    import numpy as np
    from autoreels.core.models import Segment
    from autoreels.core.playback_timing import build_window_timing
    from autoreels.local.subtitles import remap_to_output

    windows=[Segment(start=2,end=4),Segment(start=0,end=2)]
    rates=(0.5,2.0)
    timing=build_window_timing(windows,rates)
    words=[Word(word="A",t0=0.5,t1=1),Word(word="B",t0=2.5,t1=3)]
    cues=remap_to_output(words,windows,window_rates=rates)
    assert [(w.word,w.t0,w.t1) for w in cues]==[("B",1,2),("A",4.25,4.5)]
    out=tmp_path/"variable-speed.mp4"
    filters=["[0:v]split=2[v0][v1]",
             "[1:a][2:a]concat=n=2:v=0:a=1[a]",
             "[a]asplit=2[a0][a1]"]
    for w in timing:
        i=w.index
        duration=w.output_end-w.output_start
        filters.extend([
            f"[v{i}]trim=start={w.source_start}:end={w.source_end},setpts=(PTS-STARTPTS)/{w.rate},"
            f"fps=30,tpad=stop_mode=clone:stop_duration=0.1,trim=duration={duration},setpts=PTS-STARTPTS[vo{i}]",
            f"[a{i}]atrim=start={w.source_start}:end={w.source_end},asetpts=PTS-STARTPTS,"
            f"atempo={w.rate},apad=pad_dur=0.1,atrim=duration={duration},asetpts=PTS-STARTPTS[ao{i}]",
        ])
    filters.append("[vo0][ao0][vo1][ao1]concat=n=2:v=1:a=1[vout][aout]")
    run("-hide_banner","-loglevel","error","-nostdin",
        "-f","lavfi","-i","testsrc2=size=160x96:rate=30:duration=4",
        "-f","lavfi","-i","sine=frequency=440:sample_rate=48000:duration=2",
        "-f","lavfi","-i","sine=frequency=880:sample_rate=48000:duration=2",
        "-filter_complex",";".join(filters),"-map","[vout]","-map","[aout]",
        "-c:v","libx264","-threads","2","-pix_fmt","yuv420p","-c:a","aac",out)
    info=json.loads(run("-v","error","-show_streams","-of","json",out,binary="ffprobe"))
    v=next(s for s in info["streams"] if s["codec_type"]=="video")
    a=next(s for s in info["streams"] if s["codec_type"]=="audio")
    vd,ad=float(v["duration"]),float(a["duration"])
    assert abs(vd-timing[-1].output_end)<=0.08
    assert abs(ad-vd)<=0.05
    run("-v","error","-xerror","-nostdin","-i",out,"-f","null","-")
    pcm=np.frombuffer(run("-v","error","-nostdin","-i",out,"-map","0:a:0",
                          "-ac","1","-ar","48000","-f","s16le","-"),dtype="<i2").astype(np.float64)
    def energy(at,hz):
        n=4800
        data=pcm[round(at*48000):round(at*48000)+n]
        assert len(data)==n
        fft=np.abs(np.fft.rfft(data*np.hanning(n)))**2
        k=round(hz*n/48000)
        return float(fft[k-1:k+2].sum())
    for at,hz,other in [(0.5,880,440),(3.5,880,440),(4.5,440,880)]:
        assert energy(at,hz)>100*max(energy(at,other),1)
    print(f"UI-403A PASS: independent 0.5x/2x hard-cut primitive, video={vd:.3f}s audio={ad:.3f}s; pitch/order preserved")


def test_framed_render_uses_saved_source_rectangle(tmp_path, monkeypatch):
    """Actual renderer, fixed synthetic regions; verify position as well as output size."""
    import numpy as np
    from autoreels.core.config import load_render_config
    from autoreels.local.render import render_crop

    ffprobe = _stage_config(tmp_path, monkeypatch)
    source = tmp_path / "inputs" / "FRAME.mp4"
    run("-hide_banner", "-loglevel", "error", "-nostdin",
        "-f", "lavfi", "-i", "testsrc2=size=96x160:rate=30:duration=3",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=3",
        "-vf", "drawbox=x=0:y=0:w=24:h=160:color=red:t=fill,drawbox=x=72:y=0:w=24:h=160:color=blue:t=fill",
        "-c:v", "libx264", "-threads", "2", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-t", "3", source)
    original = sha(source)
    base = Manifest(source=source.name, source_sha256=original,
        duration_preset="shorts", run_key="frame-fixture",
        setup=SetupProfile(setup_id="synthetic", crop=Crop(x=0,y=0,w=96,h=160),
                           frame=[96,160], scale=[360,640]),
        reels=[Reel(id="r01",start=0,end=3,score=80,hook="",title="",description="")])
    cfg=load_render_config(tmp_path/"config/render.yaml",local_path=tmp_path/"config/render.local.yaml")
    for name,x in (("left",0),("right",36)):
        setup=base.setup.model_copy(update={"crop":Crop(x=x,y=30,w=60,h=100)})
        manifest=base.model_copy(update={"setup":setup})
        manifest=Manifest.model_validate_json(manifest.model_dump_json())
        outputs=render_crop(manifest,inputs_dir=tmp_path/"inputs",out_dir=tmp_path/name,
                            render_cfg=cfg,encoder="libx264",zoom=False)
        assert len(outputs)==1
        path=outputs[0]
        info=json.loads(run("-v","error","-show_streams","-of","json",path,binary=ffprobe))
        v=next(s for s in info["streams"] if s["codec_type"]=="video")
        assert (v["width"],v["height"])==(360,640)
        raw=run("-v","error","-ss","1","-i",path,"-frames:v","1","-pix_fmt","rgb24",
                "-threads","1","-f","rawvideo","-")
        rgb=np.frombuffer(raw,dtype=np.uint8).reshape(640,360,3).astype(float)
        patch=rgb[80:240,:60] if name=="left" else rgb[80:240,-60:]
        mean=patch.mean(axis=(0,1))
        assert (mean[0]-mean[2] if name=="left" else mean[2]-mean[0])>80, mean
    assert sha(source)==original
    assert base.setup.crop.model_dump()==dict(x=0,y=0,w=96,h=160)


@pytest.mark.parametrize("dip,kind", [(None,"none"),(200,"solid"),(200,"image"),(200,"video"),(200,"stack"),(200,"mixed"),(200,"motion"),(200,"smooth"),(200,"scale"),(200,"video-scale")])
def test_bound_soundtrack_mixes_with_retimed_speech(tmp_path, monkeypatch, dip, kind):
    import numpy as np
    from autoreels.core.models import AudioAsset, BackgroundTrack, GraphicLayer, ImageAsset, Segment, VideoAsset
    from autoreels.core.config import load_render_config
    from autoreels.local.assets import resolve_audio_asset
    from autoreels.local.render import render_crop

    ffprobe=_stage_config(tmp_path,monkeypatch)
    cfg_path=tmp_path/"config/render.local.yaml"
    overlay=yaml.safe_load(cfg_path.read_text())
    overlay.update(same_shot_dissolve_frames=0,two_shot_xfade=False)
    overlay["audio_processing"]["video_xfade_sec"]=0
    cfg_path.write_text(yaml.safe_dump(overlay))
    cfg=load_render_config(tmp_path/"config/render.yaml",local_path=cfg_path)
    source=tmp_path/"inputs/DEMO.mp4"
    run("-hide_banner","-loglevel","error","-nostdin",
        "-f","lavfi","-i","testsrc2=size=96x160:rate=30:duration=5",
        "-f","lavfi","-i","sine=frequency=440:sample_rate=48000:duration=5",
        "-c:v","libx264","-threads","2","-pix_fmt","yuv420p","-c:a","aac","-t","5",source)
    assets=tmp_path/"assets"
    assets.mkdir()
    wav=assets/"tone.wav"
    run("-hide_banner","-loglevel","error","-nostdin","-f","lavfi","-i",
        "sine=frequency=880:sample_rate=48000:duration=1","-c:a","pcm_s16le",wav)
    asset=AudioAsset(sha256=sha(wav),label="Synthetic tone",rights="synthetic",rights_note="generated in CI")
    path=assets/(asset.sha256+".wav")
    wav.rename(path)
    assert resolve_audio_asset(assets,asset)==path
    track=BackgroundTrack(asset=asset,volume=0.25,fade_seconds=0.0,ducking=False,final_normalize=False)
    image = video = None
    if kind in ("image","mixed","motion","smooth","scale"):
        png = assets/"test.png"
        run("-v","error","-f","lavfi","-i","color=red:s=36x64",
            "-vf","drawbox=x=18:y=0:w=18:h=64:color=blue:t=fill",
            "-frames:v","1","-threads","1",png)
        image = ImageAsset(sha256=sha(png),label="Two color still",width=36,height=64,
                           rights="synthetic",rights_note="generated in CI")
        image_path = assets/(image.sha256+".png")
        png.rename(image_path)
    if kind in ("video","mixed","video-scale"):
        clip = assets/"test.mp4"
        run("-v","error","-f","lavfi","-i","color=red:s=36x64:r=30:d=0.5",
            "-f","lavfi","-i","color=blue:s=36x64:r=30:d=0.5",
            "-filter_complex","[0:v][1:v]concat=n=2:v=1:a=0[v]","-map","[v]",
            "-c:v","libx264","-threads","2","-pix_fmt","yuv420p",clip)
        video=VideoAsset(sha256=sha(clip),label="Two color video",width=36,height=64,
                         duration_ms=1000,rights="synthetic",rights_note="generated in CI")
        video_path=assets/(video.sha256+".mp4")
        clip.rename(video_path)
        with pytest.raises(ValueError):
            GraphicLayer(x_pct=10,y_pct=10,width_pct=20,height_pct=20,
                         start_ms=1000,end_ms=2100,video=video)
    graphic = GraphicLayer(x_pct=10,y_pct=10,width_pct=20,height_pct=20,
                           start_ms=1000,end_ms=2000,color=None if image or video else "white",
                           image=image,video=video) if dip and kind!="mixed" else None
    if kind in ("motion","smooth"):
        from autoreels.core.models import LayerMotion
        graphic=graphic.model_copy(update={"motion":LayerMotion(end_x_pct=70,end_y_pct=10,
            easing="smoothstep" if kind=="smooth" else "linear")})
    if kind in ("scale","video-scale"):
        from autoreels.core.models import LayerMotion
        graphic=graphic.model_copy(update={"motion":LayerMotion(end_x_pct=10,end_y_pct=10,end_scale_pct=150)})
    layers = None
    if kind=="stack":
        layers=[graphic,GraphicLayer(x_pct=20,y_pct=10,width_pct=20,height_pct=20,
                                    start_ms=1400,end_ms=1800,color="blue")]
        graphic=None
    if kind=="mixed":
        layers=[
            GraphicLayer(x_pct=10,y_pct=10,width_pct=20,height_pct=20,
                         start_ms=1000,end_ms=2000,image=image),
            GraphicLayer(x_pct=20,y_pct=10,width_pct=20,height_pct=20,
                         start_ms=1200,end_ms=2000,video=video),
            GraphicLayer(x_pct=10,y_pct=10,width_pct=10,height_pct=20,
                         start_ms=1400,end_ms=1700,color="white"),
        ]
    if image:
        with pytest.raises(ValueError):
            GraphicLayer(x_pct=10,y_pct=10,width_pct=20,height_pct=20,
                         start_ms=1000,end_ms=2000,color="white",image=image)
    reel=Reel(id="r01",start=0,end=5,score=80,hook="",title="",description="",
              planned=True,segments=[Segment(start=0,end=2),Segment(start=3,end=5)],
              window_rates=[0.5,2.0],background_track=track,seam_dip_ms=dip,graphic_layer=graphic,graphic_layers=layers)
    manifest=Manifest(source=source.name,source_sha256=sha(source),duration_preset="shorts",run_key="music-fixture",
        setup=SetupProfile(setup_id="synthetic",crop=Crop(x=0,y=0,w=96,h=160),
                           frame=[96,160],scale=[360,640]),reels=[reel])
    if graphic or layers:
        from autoreels.__main__ import _reel_render_fingerprint
        def fingerprint(r):
            return _reel_render_fingerprint(r,setup=manifest.setup,palette="neutral",
                                            profile="h264",zoom_on=False,music_path=None)
        if graphic:
            assert fingerprint(reel)!=fingerprint(reel.model_copy(update={"graphic_layer":None}))
            assert fingerprint(reel)!=fingerprint(reel.model_copy(
                update={"graphic_layer":graphic.model_copy(update={"start_ms":1100})}))
        else:
            assert fingerprint(reel)!=fingerprint(reel.model_copy(update={"graphic_layers":None}))
            assert fingerprint(reel)!=fingerprint(reel.model_copy(update={"graphic_layers":list(reversed(layers))}))
    plan=tmp_path/"reviews/DEMO.review.json"
    plan.write_text(manifest.model_dump_json())
    bound=staged_executor.bind(tmp_path,job_id="music",target_id="local",stem="DEMO",clip="r01",gate="ui-ffmpeg")
    observed={}
    def verify(output):
        info=json.loads(run("-v","error","-show_streams","-of","json",output,binary=ffprobe))
        v=next(s for s in info["streams"] if s["codec_type"]=="video")
        a=next(s for s in info["streams"] if s["codec_type"]=="audio")
        assert abs(float(v["duration"])-5.0)<=0.08
        assert abs(float(a["duration"])-float(v["duration"]))<=0.05
        pcm=np.frombuffer(run("-v","error","-i",output,"-map","0:a:0","-ac","1","-ar","48000",
                              "-f","s16le","-"),dtype="<i2").astype(float)
        for t in (0.5,1.2,1.7,2.5,4.4):
            chunk=pcm[round(t*48000):round(t*48000)+4800]
            assert len(chunk)==4800
            spec=np.abs(np.fft.rfft(chunk*np.hanning(4800)))**2
            voice=spec[43:46].sum()
            music=spec[87:90].sum()
            assert 0.01 < music/voice < 0.2,(t,voice,music)
        if dip:
            def brightness(t):
                frame=run("-v","error","-ss",str(t),"-i",output,"-frames:v","1",
                          "-vf","format=gray","-threads","1","-f","rawvideo","-")
                assert len(frame)==360*640
                return float(np.frombuffer(frame,dtype=np.uint8).mean())
            assert brightness(3.5)>35 and brightness(4.5)>35
            assert brightness(4.0)<25
        if graphic:
            def white_share(t):
                frame=run("-v","error","-ss",str(t),"-i",output,"-frames:v","1",
                          "-pix_fmt","rgb24","-threads","1","-f","rawvideo","-")
                rgb=np.frombuffer(frame,dtype=np.uint8).reshape(640,360,3)
                # Inner rectangle, away from chroma interpolation at its edges.
                if image:
                    left=rgb[72:184,42:64].astype(float)
                    right=rgb[72:184,80:102].astype(float)
                    return min(float((left[:,:,0]-left[:,:,2]>120).mean()),
                               float((right[:,:,2]-right[:,:,0]>120).mean()))
                patch=rgb[72:184,42:102].astype(float)
                if video:
                    return (float((patch[:,:,0]-patch[:,:,2]>120).mean()),
                            float((patch[:,:,2]-patch[:,:,0]>120).mean()))
                return float(np.all(patch>230,axis=2).mean())
            if kind in ("motion","smooth"):
                def moving_patch(t,x):
                    frame=run("-v","error","-ss",str(t),"-i",output,"-frames:v","1",
                              "-pix_fmt","rgb24","-threads","1","-f","rawvideo","-")
                    p=np.frombuffer(frame,dtype=np.uint8).reshape(640,360,3)[80:180,x+8:x+28].astype(float)
                    q=np.frombuffer(frame,dtype=np.uint8).reshape(640,360,3)[80:180,x+44:x+64].astype(float)
                    return float((p[:,:,0]-p[:,:,2]>120).mean()),float((q[:,:,2]-q[:,:,0]>120).mean())
                samples=((1.1,42),(1.5,144),(1.8,229)) if kind=="smooth" else ((1.1,58),(1.5,144),(1.8,209))
                for t,x in samples:
                    assert min(moving_patch(t,x))>0.95
                assert min(moving_patch(1.8,36))<0.7
                assert min(moving_patch(2.5,252))<0.7
            elif kind in ("scale","video-scale"):
                def edge_share(t):
                    frame=run("-v","error","-ss",str(t),"-i",output,"-frames:v","1",
                              "-pix_fmt","rgb24","-threads","1","-f","rawvideo","-")
                    patch=np.frombuffer(frame,dtype=np.uint8).reshape(640,360,3)[90:150,120:126].astype(float)
                    return float((np.abs(patch[:,:,0]-patch[:,:,2])>120).mean())
                assert edge_share(1.1)<0.2
                assert edge_share(1.8)>0.9
                assert edge_share(2.5)<0.2
            elif video:
                assert white_share(1.2)[0]>0.95
                assert white_share(1.7)[1]>0.95
                assert max(white_share(0.5))<0.9 and max(white_share(2.5))<0.9
            else:
                assert white_share(1.5)>0.95
                assert white_share(0.5)<0.5 and white_share(2.5)<0.5
        if layers:
            def patch(t,x0,x1):
                frame=run("-v","error","-ss",str(t),"-i",output,"-frames:v","1",
                          "-pix_fmt","rgb24","-threads","1","-f","rawvideo","-")
                return np.frombuffer(frame,dtype=np.uint8).reshape(640,360,3)[80:180,x0:x1].astype(float)
            if kind=="mixed":
                def red(p): return float((p[:,:,0]-p[:,:,2]>120).mean())
                def blue(p): return float((p[:,:,2]-p[:,:,0]>120).mean())
                # The photo is visible before the movie. Movie covers its
                # blue half with red, then plays blue. Top white box is timed.
                assert red(patch(1.1,42,63))>0.95 and blue(patch(1.1,80,100))>0.95
                assert red(patch(1.3,80,100))>0.95
                assert np.all(patch(1.5,42,63)>230,axis=2).mean()>0.95
                assert blue(patch(1.85,80,100))>0.95 and red(patch(1.85,42,63))>0.95
                assert np.all(patch(2.5,42,63)>230,axis=2).mean()<0.5
            else:
                # Later blue layer overlaps white, but only in its own interval.
                assert np.all(patch(1.2,80,100)>230,axis=2).mean()>0.95
                overlap=patch(1.6,80,100)
                assert (overlap[:,:,2]-overlap[:,:,0]>120).mean()>0.95
                assert np.all(patch(1.6,45,65)>230,axis=2).mean()>0.95
                assert np.all(patch(1.9,80,100)>230,axis=2).mean()>0.95
                assert np.all(patch(2.5,80,100)>230,axis=2).mean()<0.5
        observed["sha"]=sha(output)
    with closing(sqlite3.connect(tmp_path/"music-jobs.sqlite")) as db:
        ledger=execution.Ledger(db)
        ledger.submit(bound.request)
        job=staged_executor.run_supervised_bound(ledger,bound,worker_id="ci-worker",
            clock_ms=lambda:time.monotonic_ns()//1_000_000,
            fixture_argv=(sys.executable,str(Path(__file__).with_name("staged_fixture_child.py")),
                          str(tmp_path),"DEMO","r01","ui-ffmpeg"),verify=verify,timeout_sec=30)
        assert job.status=="success" and job.artifact_sha256==observed["sha"]
    if image:
        original_image=image_path.read_bytes()
        image_path.write_bytes(original_image+b"changed")
        with pytest.raises(ValueError):
            staged_executor.bind(tmp_path,job_id="music",target_id="local",stem="DEMO",clip="r01",gate="ui-ffmpeg")
        image_path.write_bytes(original_image)
    if video:
        original_video=video_path.read_bytes()
        video_path.write_bytes(original_video+b"changed")
        with pytest.raises(ValueError):
            staged_executor.bind(tmp_path,job_id="music",target_id="local",stem="DEMO",clip="r01",gate="ui-ffmpeg")
        video_path.write_bytes(original_video)
    old=path.read_bytes()
    path.write_bytes(old+b"changed")
    with pytest.raises(ValueError):
        staged_executor.bind(tmp_path,job_id="music",target_id="local",stem="DEMO",clip="r01",gate="ui-ffmpeg")
    path.unlink()
    replacement=assets/"replacement.wav"
    replacement.write_bytes(old)
    path.symlink_to(replacement)
    with pytest.raises(ValueError):
        resolve_audio_asset(assets,asset)
    print(f"UI-501/502/503A PASS: dip={dip}; exact soundtrack asset, retained tones, loop, A/V sync, stale and symlink rejection")


@pytest.mark.parametrize("with_broll", [False, True, "mixed"])
def test_export_exact_saved_editor_revision(tmp_path, monkeypatch, with_broll):
    """Actual editor command -> immutable snapshot -> existing staged renderer."""
    from autoreels.orchestr import saved_cut_export, saved_cut_runner, synthetic_cut, editor_revisions
    editor=tmp_path/"editor"
    editor.mkdir()
    stage=tmp_path/"stage"
    stage.mkdir()
    ffprobe=_stage_config(stage,monkeypatch)
    cfg=stage/"config/render.local.yaml"
    overlay=yaml.safe_load(cfg.read_text())
    overlay.update(same_shot_dissolve_frames=0,two_shot_xfade=False)
    overlay["audio_processing"]["video_xfade_sec"]=0.0
    cfg.write_text(yaml.safe_dump(overlay),encoding="utf-8")
    public=Path(__file__).resolve().parents[2]/"ui/public"
    assert sha(public/"synthetic-editor-preview.mp4")==saved_cut_export.PREVIEW_SHA256

    def choose(view,target,op_id):
        return synthetic_cut.command(editor,True,synthetic_cut.CutCommand(
            op_id=op_id,base_revision=view.revision,base_plan_sha256=view.plan_sha256,
            clip_uid=view.clip_uid,candidate_plan_sha256=target.plan_sha256,
            removed=target.removed,order=target.order if target.order!=sorted(target.order) else None,
            crop=target.crop,trim=target.trim,rates=target.rates,music=target.music,dip_ms=target.dip_ms,graphic=target.graphic))

    view=synthetic_cut.view(editor,True)
    base=next(p for p in view.plans if p.plan_sha256==view.plan_sha256)
    cut=next(p for p in view.plans if p.removed==[2] and p.order==[3,1]
             and not p.rates and not p.trim and not p.music and not p.crop)
    view=choose(view,cut,"export-reorder")
    framed=next(p for p in view.plans if p.removed==[2] and p.order==[3,1]
                and p.crop==[18,30,60,100] and not p.rates and not p.trim and not p.music)
    view=choose(view,framed,"export-frame")
    music=next(p for p in view.plans if p.removed==[2] and p.order==[3,1]
               and p.crop==framed.crop and p.music==[1,20,0,0] and not p.rates and not p.trim)
    view=choose(view,music,"export-music")
    dip=next(p for p in view.plans if p.dip_ms==200 and p.music==music.music
             and p.crop==framed.crop and p.order==[3,1] and p.removed==[2]
             and not p.rates and not p.trim)
    view=choose(view,dip,"export-transition")
    from autoreels.orchestr.synthetic_image import IMAGE, IMAGE_NAME
    assert sha(public/IMAGE_NAME)==IMAGE.sha256
    from autoreels.orchestr.synthetic_video import VIDEO, VIDEO_NAME
    assert sha(public/VIDEO_NAME)==VIDEO.sha256
    code=[10,10,25,25,0,1000,4] if with_broll else [10,10,25,25,0,500,3]
    if with_broll=="mixed":
        code=[10,10,25,25,0,500,3,40,10,25,25,0,1000,4]
        graphic=synthetic_cut.preview_graphic(editor,True,view.revision,view.plan_sha256,view.clip_uid,",".join(map(str,code)))
    else:
        graphic=next(p for p in view.plans if p.graphic==code)
    view=choose(view,graphic,"export-graphic")
    assert synthetic_cut.view(editor,True)==view
    db_path=editor/".ui-synthetic-editor.sqlite3"
    db_before=sha(db_path)
    with pytest.raises(editor_revisions.Conflict):
        saved_cut_export.prepare_saved_cut(editor,stage,public,revision=0,
            plan_sha256=base.plan_sha256,job_id="stale")
    assert not (stage/"preview-original.mp4").exists()
    prepared=saved_cut_export.prepare_saved_cut(editor,stage,public,revision=view.revision,
        plan_sha256=view.plan_sha256,job_id="saved-cut-export")
    assert prepared.editor_plan_sha256==view.plan_sha256
    assert prepared.editor_revision==5
    assert sha(db_path)==db_before
    plan=stage/"reviews/SYNTHETIC_CUT.review.json"
    manifest=Manifest.model_validate_json(plan.read_bytes())
    assert manifest.source_sha256==prepared.staged_source_sha256
    assert manifest.setup.crop.model_dump()==dict(x=18,y=30,w=60,h=100)
    reel=manifest.reels[0]
    assert [w.word for w in reel.subtitles]==["Продолжение.","Начало."]
    assert reel.background_track.volume==0.2 and reel.seam_dip_ms==200
    if with_broll=="mixed":
        assert reel.graphic_layer is None
        assert [layer.image or layer.video for layer in reel.graphic_layers]==[IMAGE,VIDEO]
        assert sha(stage/"assets"/(IMAGE.sha256+".png"))==IMAGE.sha256
        assert sha(stage/"assets"/(VIDEO.sha256+".mp4"))==VIDEO.sha256
    elif with_broll:
        assert reel.graphic_layer.color is None
        assert reel.graphic_layer.video==VIDEO
        assert sha(stage/"assets"/(VIDEO.sha256+".mp4"))==VIDEO.sha256
    else:
        assert reel.graphic_layer.image==IMAGE
        assert sha(stage/"assets"/(IMAGE.sha256+".png"))==IMAGE.sha256
    assert sha(plan)==prepared.staged_plan_sha256
    with pytest.raises(ValueError):
        saved_cut_export.prepare_saved_cut(editor,stage,public,revision=view.revision,
            plan_sha256=view.plan_sha256,job_id="duplicate")

    with closing(sqlite3.connect(stage/"saved-cut-jobs.sqlite")) as db:
        ledger=execution.Ledger(db)
        job=saved_cut_runner.execute_prepared(prepared,ledger,worker_id="ci-worker",ffprobe=ffprobe)
        output=stage/"reels-out/SYNTHETIC_CUT/_gate/ui-editor-export/r01.mp4"
        assert job.status=="success" and job.artifact_sha256==sha(output)
        pcm=run("-v","error","-nostdin","-i",output,"-map","0:a:0","-ac","1","-ar","48000","-f","s16le","-")
        assert any(pcm),"selected background track must be audible"
        import numpy as np
        frame=run("-v","error","-ss","0.2","-i",output,"-frames:v","1",
                  "-vf","scale=360:640","-pix_fmt","rgb24","-threads","1","-f","rawvideo","-")
        rgb=np.frombuffer(frame,dtype=np.uint8).reshape(640,360,3)
        left=rgb[80:200,45:65].astype(float)
        # At native 96x160, scaling and 4:2:0 edge chroma spread across
        # several comparison pixels. Sample the interior, not the letterbox edge.
        right=rgb[80:200,90:105].astype(float)
        assert (left[:,:,0]-left[:,:,2]>120).mean()>0.9
        if with_broll=="mixed":
            assert (right[:,:,2]-right[:,:,0]>120).mean()>0.9
            movie=rgb[80:200,165:205].astype(float)
            assert (movie[:,:,0]-movie[:,:,2]>120).mean()>0.9
            frame=run("-v","error","-ss","0.7","-i",output,"-frames:v","1",
                      "-vf","scale=360:640","-pix_fmt","rgb24","-threads","1","-f","rawvideo","-")
            movie=np.frombuffer(frame,dtype=np.uint8).reshape(640,360,3)[80:200,165:205].astype(float)
            assert (movie[:,:,2]-movie[:,:,0]>120).mean()>0.9
        elif with_broll:
            assert (right[:,:,0]-right[:,:,2]>120).mean()>0.9
            frame=run("-v","error","-ss","0.7","-i",output,"-frames:v","1",
                      "-vf","scale=360:640","-pix_fmt","rgb24","-threads","1","-f","rawvideo","-")
            patch=np.frombuffer(frame,dtype=np.uint8).reshape(640,360,3)[80:200,55:100].astype(float)
            assert (patch[:,:,2]-patch[:,:,0]>120).mean()>0.9
        else:
            assert (right[:,:,2]-right[:,:,0]>120).mean()>0.9
        assert ledger.get("saved-cut-export")==job
    assert not (stage/"inputs-archive").exists()
    assert sha(db_path)==db_before
    assert synthetic_cut.view(editor,True)==view
    assert sha(plan)==prepared.staged_plan_sha256
    assert sha(public/"synthetic-editor-preview.mp4")==prepared.preview_sha256
    print("UI-504A PASS: saved revision 5, cut+reorder+crop+music+dip+graphic -> actual decoded MP4; editor unchanged")

def test_whole_source_saved_revision_actual_export(tmp_path,monkeypatch):
    """20-second source, two nonadjacent confirmed removals, real A/V output."""
    import numpy as np
    from autoreels.orchestr import synthetic_whole as whole, synthetic_whole_export as exporter
    editor=tmp_path/"editor"
    editor.mkdir()
    stage=tmp_path/"stage"
    stage.mkdir()
    ffprobe=_stage_config(stage,monkeypatch)
    cfg=stage/"config/render.local.yaml"
    overlay=yaml.safe_load(cfg.read_text())
    overlay.update(same_shot_dissolve_frames=0,two_shot_xfade=False)
    overlay["audio_processing"]["video_xfade_sec"]=0.0
    cfg.write_text(yaml.safe_dump(overlay),encoding="utf-8")
    initial=whole.view(editor,True)
    target=next(p for p in initial.plans if p.removed==[2,4])
    state=whole.command(editor,True,whole.WholeCommand(op_id="whole-export",base_revision=0,
        base_plan_sha256=initial.plan_sha256,clip_uid=initial.clip_uid,
        candidate_plan_sha256=target.plan_sha256,removed=[2,4]))
    original=whole.snapshot(editor,state.revision,state.plan_sha256).manifest()
    db_path=editor/".ui-synthetic-editor.sqlite3"
    db_before=sha(db_path)
    with pytest.raises(whole.revisions.Conflict):
        exporter.prepare(editor,stage,revision=0,digest=initial.plan_sha256,job_id="stale")
    assert not (stage/"inputs/DEMO.mp4").exists()
    prepared=exporter.prepare(editor,stage,revision=state.revision,digest=state.plan_sha256,job_id="whole-export")
    source=stage/"inputs/DEMO.mp4"
    source_digest=sha(source)
    plan=stage/"reviews/DEMO.review.json"
    plan_digest=sha(plan)
    assert prepared.editor_plan_sha256==state.plan_sha256
    assert prepared.staged_source_sha256==source_digest
    assert prepared.bound.request.plan_sha256==plan_digest
    assert Manifest.model_validate_json(plan.read_bytes()).model_copy(
        update={"source_sha256":original.source_sha256})==original
    with pytest.raises(ValueError):
        exporter.prepare(editor,stage,revision=state.revision,digest=state.plan_sha256,job_id="duplicate")
    tones=exporter.TONES
    observed={}
    def energy(path):
        pcm=run("-v","error","-i",path,"-map","0:a:0","-ac","1","-ar","48000","-f","s16le","-")
        samples=np.frombuffer(pcm,dtype="<i2").astype(float)
        result=np.zeros(5)
        window=np.hanning(4800)
        for offset in range(0,len(samples)-4799,2400):
            spectrum=np.abs(np.fft.rfft(samples[offset:offset+4800]*window))**2
            result += [spectrum[round(hz/10)-1:round(hz/10)+2].sum() for hz in tones]
        return result
    reference=energy(source)
    def validate(output):
        info=json.loads(run("-v","error","-show_streams","-of","json",output,binary=ffprobe))
        v=next(s for s in info["streams"] if s["codec_type"]=="video")
        a=next(s for s in info["streams"] if s["codec_type"]=="audio")
        assert abs(float(v["duration"])-target.duration)<0.15
        assert abs(float(v["duration"])-float(a["duration"]))<0.05
        run("-v","error","-xerror","-i",output,"-f","null","-")
        actual=energy(output)
        assert all(actual[i]>0.25*reference[i] for i in (0,2,4))
        assert max(actual[1],actual[3])<0.001*min(actual[0],actual[2],actual[4])
        assert sha(source)==source_digest and sha(plan)==plan_digest
        observed["sha"]=sha(output)
    with closing(sqlite3.connect(stage/"whole-jobs.sqlite")) as db:
        ledger=execution.Ledger(db)
        job=exporter.execute_prepared(prepared,ledger,worker_id="ci-worker",ffprobe=ffprobe)
        output=stage/"reels-out/DEMO/_gate/ui-whole-export/r01.mp4"
        validate(output)
        assert job.status=="success" and job.artifact_sha256==observed["sha"]
    assert sha(db_path)==db_before and whole.view(editor,True)==state
    assert not (stage/"inputs-archive").exists()
    print(f"UI-504G PASS: 20s -> {target.duration:.3f}s; two confirmed removals, retained tones and immutable saved revision")


def prepare_generated_autocut(root, seed, monkeypatch, *, target_id="ci-desktop", admit_first=False, analysis_ledger=None, prepare_only=False):
    """Generate an isolated fixture using existing offline Autocut; no real media."""
    import math
    from autoreels.orchestr import ingest, pipeline_gateway, render_targets, review_draft
    from tests.test_m231_trace import _montage_project
    # Reuse the already-tested deterministic offline input, then stamp its
    # artificial transcript/map with the actual generated source's full hash.
    seed.mkdir()
    proj = _montage_project(seed)
    cli = proj["cli"]
    ffprobe = _stage_config(root, monkeypatch)
    shutil.copyfile(seed / "config/r0.yaml", root / "config/r0.yaml")
    for folder in ("incoming", "manifests", "transcripts", "cache"):
        (root / folder).mkdir()
    tx_file, = (seed / "cache").glob("*.transcript.json")
    tx = json.loads(tx_file.read_text(encoding="utf-8"))
    duration = math.ceil(max(w["t1"] for w in tx["words"])) + 2
    assert 60 < duration < 600
    incoming = root / "incoming/v.mp4"
    generated = root / "generated.mp4" if admit_first else incoming
    run("-v", "error", "-nostdin",
        "-f", "lavfi", "-i", f"testsrc2=size=320x240:rate=30:duration={duration}",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={duration}",
        "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast",
        "-b:v", "300k", "-maxrate", "400k", "-bufsize", "800k",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k", "-t", duration,
        generated)
    source_sha = sha(generated)
    if admit_first:
        # This is the actual intake implementation, not a forged receipt.
        # Only the trusted generated-source test harness can use fixture-v1
        # below. No general local/real-media execution authorization is added.
        import asyncio
        from uuid import uuid4
        from fastapi import HTTPException, Request
        from autoreels.orchestr import local_intake
        size = generated.stat().st_size
        with generated.open("rb") as handle:
            async def receive():
                block = handle.read(1024 * 1024)
                return {"type": "http.request", "body": block, "more_body": bool(block)}
            request = Request({"type": "http", "method": "PUT",
                "headers": [(b"content-length", str(size).encode("ascii"))]}, receive)
            view = asyncio.run(local_intake.admit(root, True, "generated.mp4",
                                                 str(uuid4()), request))
        assert view.source_id and view.source_sha256 == source_sha and view.size_bytes == size
        assert local_intake.view(root, True) == view
        for enabled, sid, digest, status in (
                (False, view.source_id, source_sha, 404),
                (True, "wrong-id", source_sha, 409),
                (True, view.source_id, "0"*64, 409)):
            with pytest.raises(HTTPException) as exc:
                local_intake.verified_source(root, enabled, source_id=sid, source_sha256=digest)
            assert exc.value.status_code == status
        receipt, admitted = local_intake.verified_source(root, True,
            source_id=view.source_id, source_sha256=source_sha)
        assert receipt.binding.intent.source_size == size
        assert receipt.binding.adapter_version == "local-intake-v1"
        assert sha(admitted) == source_sha
        # The existing narrow synthetic Autocut fixture expects stem v.
        # Map only this generated fixture to that alias, not arbitrary imports.
        with admitted.open("rb") as src, incoming.open("xb") as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
        assert incoming.stat().st_size == size and sha(incoming) == source_sha
        assert local_intake.verified_source(root, True,
            source_id=view.source_id, source_sha256=source_sha) == (receipt, admitted)
    target = render_targets.RenderTarget(target_id=target_id, kind="desktop",
        platform="synthetic", availability="ready", authorized=True,
        adapter_version="fixture-v1", capabilities=["render"])
    inventory = render_targets.RenderInventory(schema_version=1, modes=[],
        targets=[target], execution_enabled=True)
    intent = ingest.SourceIntent(stem="v", source_sha256=source_sha,
        source_size=incoming.stat().st_size, target_id=target_id,
        target_kind="desktop", mode="auto")
    def decode(path):
        run("-v", "error", "-xerror", "-nostdin", "-i", path,
            "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-")
    binding = pipeline_gateway.register_fixture_source(root, intent=intent,
        inventory=inventory, workspace_target_id=target_id, verify=decode)
    source = root / "inputs/v.mp4"
    assert sha(source) == source_sha
    tx["source_sha256"] = source_sha
    (root / "cache" / tx_file.name).write_text(json.dumps(tx), encoding="utf-8")
    thoughtmap = json.loads((seed / "transcripts/v.map.json").read_text())
    thoughtmap["source_sha256"] = source_sha
    (root / "transcripts/v.map.json").write_text(json.dumps(thoughtmap), encoding="utf-8")
    base = Manifest.model_validate_json((seed / "manifests/v.json").read_text())
    base = base.model_copy(update={"source_sha256": source_sha, "source_hash_scheme": "full",
        "source_path": "", "setup": SetupProfile(setup_id="synthetic", frame=[320, 240],
            crop=Crop(x=92, y=0, w=136, h=240), scale=[360, 640])})
    base_path = root / "manifests/v.json"
    base_path.write_text(base.model_dump_json(), encoding="utf-8")
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected provider, archive or pull")
    monkeypatch.setattr(cli, "_make_pool", forbidden)
    monkeypatch.setattr(cli, "_git_pull", forbidden)
    monkeypatch.setattr(cli, "_archive_video", forbidden)
    monkeypatch.delenv("ARL_AUTOCUT_TRACE", raising=False)
    if prepare_only:
        assert admit_first and analysis_ledger is None
        return (cli, ffprobe, source_sha, source, incoming, intent, inventory, binding,
                None, base_path, decode, forbidden)
    if analysis_ledger is None:
        assert cli.cmd_autocut("v", root=root, cache_dir=str(root / "cache"),
            check=False, clips=2, llm="none", scenario=False) == 0
        snapshot = review_draft.read_draft(root, "v")
    else:
        from autoreels.orchestr import local_analysis
        assert admit_first
        bound = local_analysis.bind(root, enabled=True, source_id=view.source_id,
                                    source_sha256=source_sha)
        draft = root / local_analysis.DRAFT
        assert not draft.exists()
        queued = local_analysis.submit(analysis_ledger, bound)
        assert queued.status == "queued" and queued.fence == 0
        assert local_analysis.submit(analysis_ledger, bound) == queued
        assert not draft.exists()
        with pytest.raises(execution.Conflict):
            local_analysis.result(analysis_ledger, bound)
        completed = local_analysis.worker_once(analysis_ledger, bound)
        assert completed.status == "success", completed
        assert completed.artifact_sha256 == sha(draft)
        snapshot = local_analysis.result(analysis_ledger, bound)
        signature = draft.stat().st_mtime_ns
        assert local_analysis.worker_once(analysis_ledger, bound) == completed
        assert draft.stat().st_mtime_ns == signature
        assert not (root / "reviews/v.review.json").exists()
        assert not (root / "reviews/v_selected.txt").exists()
        print("UX-B2A PASS: explicit queued analysis, actual supervised offline Autocut, validated draft, no automatic approval or replay")
    assert snapshot.candidates and snapshot.recorded_source_id == "full:" + source_sha
    return (cli, ffprobe, source_sha, source, incoming, intent, inventory, binding,
            snapshot, base_path, decode, forbidden)


def test_int04b_registered_autocut_to_actual_mp4(tmp_path, monkeypatch):
    """One exact synthetic source -> Autocut -> owner subset -> editor revision -> FFmpeg.

    Transcript and thought map are generated text fixtures, not ASR of the
    artificial sine tone. All actual video encoding/decoding is unmocked.
    """
    from autoreels.orchestr import ingest, pipeline_gateway, render_targets, review_draft
    from autoreels.orchestr import accepted_editor, autocut_editor_bridge, editor_revisions, registered_history

    root = tmp_path / "executor"
    root.mkdir()
    # One existing execution Ledger for proposal generation and later render.
    export = tmp_path / "export"
    export.mkdir()
    with closing(sqlite3.connect(export / "jobs.sqlite")) as db:
        analysis_ledger = execution.Ledger(db)
        (cli, ffprobe, source_sha, source, incoming, intent, inventory, binding,
         snapshot, base_path, decode, forbidden) = prepare_generated_autocut(
             root, tmp_path / "seed", monkeypatch, admit_first=True, analysis_ledger=analysis_ledger)
    choice = snapshot.candidates[0]
    selection = review_draft.prepare_selection(root, snapshot, (choice.label,))
    plan = root / "reviews/v.review.json"
    # The explicit existing selection becomes an immutable initial editor
    # revision, never an automatically re-scored choice.
    _stage_config(export, monkeypatch)
    shutil.copyfile(root / "config/r0.yaml", export / "config/r0.yaml")
    (export / "incoming").mkdir()
    shutil.copyfile(incoming, export / "incoming/v.mp4")
    assert pipeline_gateway.register_fixture_source(export, intent=intent,
        inventory=inventory, workspace_target_id="ci-desktop", verify=decode) == binding
    with closing(sqlite3.connect(root / "editor.sqlite")) as db:
        store = editor_revisions.Store(db)
        # Reject a changed selection without writing an accepted plan.
        from dataclasses import replace
        with pytest.raises(ValueError):
            autocut_editor_bridge.accept_selection(root, store, binding=binding,
                inventory=inventory, selection=replace(selection, sha256="0"*64))
        assert not plan.exists()
        initial = autocut_editor_bridge.accept_selection(root, store, binding=binding,
            inventory=inventory, selection=selection)
        assert initial.number == 0 and initial.plan_sha256 == sha(plan)
        assert sha(root / "reviews/v_selected.txt") == selection.sha256
        accepted = initial.manifest()
        assert len(accepted.reels) == 1 and accepted.reels[0].id == "r01"
        reel = accepted.reels[0]
        assert accepted.source_sha256 == source_sha and accepted.source_hash_scheme == "full"
        assert reel.planned and reel.montage and reel.subtitles
        assert review_draft.read_draft(root, "v") == snapshot
        plan_sha = sha(plan)
        uid = initial.clip_uids[0][1]
        projected = accepted_editor.project_current(store, project_id=initial.project_id,
            clip_uid=uid, expected_revision=0, expected_plan_sha256=plan_sha)
        assert 10 < projected.plan.planned_duration_s <= 60
        index = next(i for i in projected.word_indices
            if len(reel.subtitles[i].word) < 100 and not any(c.isspace() for c in reel.subtitles[i].word))
        original = reel.subtitles[index].word
        correction = editor_revisions.Correction(project_id=initial.project_id, op_id="int04b-edit",
            clip_uid=uid, base_revision=0, base_plan_sha256=plan_sha, word_index=index,
            expected_text=original, replacement=original+"!", action="edit")
        registered_history.apply(store, correction, max_revision=100)
        edited = store.current(initial.project_id)
        assert edited.number == 1 and edited.plan_sha256 != plan_sha
        assert edited.clip_uids == initial.clip_uids
        assert edited.manifest().reels[0].subtitles[index].word == original+"!"
        assert sha(plan) == plan_sha
        current = accepted_editor.project_current(store, project_id=initial.project_id,
            clip_uid=uid, expected_revision=1, expected_plan_sha256=edited.plan_sha256)
        assert current.plan.planned_duration_s == projected.plan.planned_duration_s
        assert any(c.word == original+"!" and i == index for c, i in zip(current.plan.words, current.word_indices))
        with pytest.raises(editor_revisions.Conflict):
            accepted_editor.prepare_registered_export(root, export, store,
                project_id=initial.project_id, source_binding=binding, inventory=inventory,
                workspace_target_id="ci-desktop", initial_plan_sha256=plan_sha,
                expected_revision=0, expected_plan_sha256=plan_sha,
                clip_uid=uid, job_id="stale", gate="ui-int04b")
        assert not (export / "reviews/v.review.json").exists()
        frozen = accepted_editor.prepare_registered_export(root, export, store,
            project_id=initial.project_id, source_binding=binding, inventory=inventory,
            workspace_target_id="ci-desktop", initial_plan_sha256=plan_sha,
            expected_revision=1, expected_plan_sha256=edited.plan_sha256,
            clip_uid=uid, job_id="int04b", gate="ui-int04b")
        assert frozen.bound.request.plan_sha256 == edited.plan_sha256
        assert sha(export / "reviews/v.review.json") == edited.plan_sha256
        # A further edit cannot replace the frozen revision or CLI plan.
        registered_history.apply(store, correction.model_copy(update={"op_id":"int04b-edit-2",
            "base_revision":1,"base_plan_sha256":edited.plan_sha256,
            "expected_text":original+"!","replacement":original+"?"}),max_revision=100)
        assert store.current(initial.project_id).number == 2
        assert sha(export / "reviews/v.review.json") == edited.plan_sha256
        assert sha(plan) == plan_sha
    bound = frozen.bound
    with closing(sqlite3.connect(export / "jobs.sqlite")) as db:
        ledger = execution.Ledger(db)
        assert ledger.submit(bound.request).status == "queued"
        def validate(output):
            info = json.loads(run("-v", "error", "-show_streams", "-of", "json", output,
                                  binary=ffprobe))
            video = next(s for s in info["streams"] if s["codec_type"] == "video")
            audio = next(s for s in info["streams"] if s["codec_type"] == "audio")
            assert (video["codec_name"], audio["codec_name"]) == ("h264", "aac")
            assert (video["width"], video["height"]) == (360, 640)
            assert 10 < float(video["duration"]) <= 60
            assert abs(float(video["duration"]) - current.plan.planned_duration_s) <= 0.25
            assert abs(float(video["duration"]) - float(audio["duration"])) <= 0.1
            decode(output)
        job = staged_executor.run_supervised_bound(ledger, bound, worker_id="ci-worker",
            clock_ms=lambda: time.monotonic_ns() // 1_000_000,
            fixture_argv=(sys.executable, str(Path(__file__).with_name("staged_fixture_child.py")),
                          str(export), "v", "r01", "ui-int04b"), verify=validate, timeout_sec=60)
        output = export / "reels-out/v/_gate/ui-int04b/r01.mp4"
        assert job.status == "success" and job.artifact_sha256 == sha(output)
        assert ledger.submit(bound.request) == job
        with pytest.raises(execution.Conflict):
            staged_executor.run_bound(ledger, bound, worker_id="ci-worker",
                clock_ms=lambda:time.monotonic_ns()//1_000_000,
                run_render=forbidden, verify=validate)
    assert sha(incoming) == sha(source) == sha(export / "inputs/v.mp4") == source_sha
    assert sha(plan) == plan_sha and sha(base_path) == snapshot.base_sha256
    assert not (root / "inputs-archive").exists() and not (export / "inputs-archive").exists()
    assert sha(export / "reviews/v.review.json") == edited.plan_sha256
    # Recheck the accepted original after rendering: the source of the
    # fixture was the actual immutable intake, not an unrelated demo.
    from autoreels.orchestr import local_intake
    view = local_intake.view(root, True)
    receipt, admitted = local_intake.verified_source(root, True,
        source_id=view.source_id, source_sha256=source_sha)
    assert receipt.binding.intent.source_sha256 == source_sha
    assert sha(admitted) == sha(root / "generated.mp4") == source_sha
    print("UX-B1 PASS: actual local intake -> verified source -> existing generated Autocut -> edit -> decoded MP4")
    print("WORK-02 PASS: real Autocut selection -> source-bound editor -> edit -> exact frozen revision -> decoded MP4")
    print("INT-04B PASS: registered full source -> Autocut -> owner selection -> exact Manifest -> ledger -> decoded H264/AAC")


@pytest.mark.parametrize("supervised", [False, True, "editor"])
def test_b2c_local_transcription_preparation(tmp_path, monkeypatch, supervised):
    _exercise_local_pipeline(tmp_path, monkeypatch, supervised)


def _exercise_local_pipeline(tmp_path, monkeypatch, supervised, *, prepare_only=False):
    """Actual imported MP4 and audio extraction; only ASR inference is a spy.

    CI has no installed Whisper model. Do not claim recognition quality.
    Check the exact input audio, offline model arguments, transcript identity
    and existing Manifest/cache contract without any external request.
    """
    import asyncio
    import sys
    from types import SimpleNamespace
    from uuid import uuid4
    from fastapi import Request
    from autoreels.orchestr import local_intake, local_transcription
    from autoreels.cloud.transcribe import transcript_identity
    from autoreels import __main__ as cli
    root = tmp_path / "intake"
    root.mkdir()
    work = tmp_path / "analysis"
    work.mkdir()
    _stage_config(work, monkeypatch)
    # The preparation workspace is intentionally fresh apart from config.
    (work / "inputs").rmdir()
    (work / "reviews").rmdir()
    # Optional morphology is not installed in the synthetic CI job.
    # Explicit fixture setting only; actual --apply checks remain enabled.
    r0 = work / "config/r0.yaml"
    r0.write_text(r0.read_text(encoding="utf-8").replace("start_morph: true", "start_morph: false"),
                  encoding="utf-8")
    monkeypatch.delenv("ARL_AUTOCUT_TRACE", raising=False)
    source = tmp_path / "generated.mp4"
    owner_case = supervised == "owner"
    editor_case = supervised in ("editor", "owner")
    duration = 3
    if editor_case:
        # Long deterministic synthetic text, never an actual recording or
        # fabricated production transcript. Use existing montage fixture
        # word timestamps, with fixture-only selection parameters.
        from tests.test_montage import _source
        seed = tmp_path / "seed"
        seed.mkdir()
        _source(seed)
        seed_tx, = (seed / "cache").glob("*.transcript.json")
        words = json.loads(seed_tx.read_text())["words"]
        duration = int(max(w["t1"] for w in words)) + 3
        cfg = yaml.safe_load(r0.read_text())
        cfg["autocut"].update(min_sec=12, target_sec=30, max_sec=45,
                              start_pause_min=0.0, clips=3, clips_every_min=0,
                              seed_punch=3, fill_seed_punch=2)
        r0.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    run("-v", "error", "-nostdin", "-f", "lavfi", "-i", f"testsrc2=s=320x240:r=24:d={duration}",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={duration}",
        "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast", "-b:v", "300k",
        "-maxrate", "400k", "-bufsize", "800k", "-pix_fmt", "yuv420p", "-c:a", "aac",
        "-t", str(duration), source)
    raw = source.read_bytes()
    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}
    request = Request({"type": "http", "method": "PUT",
        "headers": [(b"content-length", str(len(raw)).encode())]}, receive)
    if owner_case:
        from autoreels.orchestr import local_library, owner_context
        library=tmp_path/"library"
        library.mkdir()
        project=asyncio.run(local_library.admit(library,True,"generated.mp4",str(uuid4()),request))
        imported=project.view
        owner_context.prepare(library,source_id=imported.source_id,
            source_sha256=imported.source_sha256,template=work/"config",enabled=True)
        root,work=project.intake,project.analysis
    else:
        imported = asyncio.run(local_intake.admit(root, True, "generated.mp4", str(uuid4()), request))
    model = tmp_path / "model"
    model.mkdir()
    args = dict(enabled=True, source_id=imported.source_id,
                source_sha256=imported.source_sha256, model_dir=model)
    with pytest.raises(ValueError, match="complete local"):
        local_transcription.prepare(root, work, **args)
    assert sorted(p.name for p in work.iterdir()) == ["config"]
    for name in ("model.bin", "config.json", "tokenizer.json"):
        (model / name).write_bytes(b"test-only placeholder")
    # Both neural inference engines are test doubles, never production
    # evidence. Run real alignment chunk planning and audio reads around the
    # fixture's known word timestamps. Real Praat prosody is exercised.
    with pytest.raises(ValueError, match="MMS_FA"):
        local_transcription.prepare_and_propose(root, work, **args)
    assert sorted(p.name for p in work.iterdir()) == ["config"]
    (model / "mms-fa.pt").write_bytes(b"test-only placeholder")
    words_for_align = words if editor_case else [
        {"word":"Тест.","t0":0.1,"t1":0.8},
        {"word":"Проверка.","t0":1.0,"t1":1.8}]
    stubs = tmp_path / "test-asr"
    stubs.mkdir()
    (stubs / "alignment_words.json").write_text(json.dumps(words_for_align), encoding="utf-8")
    (stubs / "fixture_mms.py").write_text(
        "from pathlib import Path\n"
        "import json\n"
        "from autoreels.local.align import plan_chunks,romanize,SR\n"
        "class FixtureMMS:\n"
        "    def __init__(self,*,local_model_dir):\n"
        "        assert (local_model_dir/'mms-fa.pt').is_file()\n"
        "        self.words=json.loads(Path(__file__).with_name('alignment_words.json').read_text())\n"
        "        self.chunks=iter(plan_chunks([(w['t0'],w['t1']) for w in self.words],[True]*len(self.words)))\n"
        "    def align(self,audio,seq):\n"
        "        ch=next(self.chunks)\n"
        "        expected=['*']\n"
        "        spans=[[]]\n"
        "        for i in ch.idx:\n"
        "            w=self.words[i]\n"
        "            expected.extend([romanize(w['word']),'*'])\n"
        "            a,b=round((w['t0']-ch.start)*SR),round((w['t1']-ch.start)*SR)\n"
        "            assert 0<=a<b<=len(audio)\n"
        "            spans.extend([[(a,b,0.95)],[]])\n"
        "        assert seq==expected\n"
        "        return len(audio),spans\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(stubs))
    from autoreels.local import align
    import importlib.util
    spec = importlib.util.spec_from_file_location("fixture_mms", stubs / "fixture_mms.py")
    fake = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fake)
    monkeypatch.setattr(align, "MMSBackend", fake.FixtureMMS)
    (stubs / "sitecustomize.py").write_text(
        "from autoreels.local import align\nfrom fixture_mms import FixtureMMS\nalign.MMSBackend=FixtureMMS\n",
        encoding="utf-8")
    calls = []
    class Model:
        def __init__(self, path, **kwargs):
            assert path == str(model)
            assert kwargs == dict(device="cpu", compute_type="int8", local_files_only=True)
        def transcribe(self, audio, **kwargs):
            assert kwargs == dict(language="ru", word_timestamps=True)
            assert Path(audio).stem == imported.source_sha256
            assert Path(audio).stat().st_size > 0
            run("-v", "error", "-xerror", "-i", audio, "-map", "0:a:0", "-f", "null", "-")
            calls.append(audio)
            return [SimpleNamespace(words=[
                SimpleNamespace(word="Тест.", start=0.1, end=0.8),
                SimpleNamespace(word="Проверка.", start=1.0, end=1.8)])], SimpleNamespace(language="ru")
    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=Model))
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected provider, archive or pull")
    monkeypatch.setattr(cli, "_make_pool", forbidden)
    monkeypatch.setattr(cli, "build_pool", forbidden)
    monkeypatch.setattr(cli, "_git_pull", forbidden)
    monkeypatch.setattr(cli, "_archive_video", forbidden)
    if supervised:
        # Child uses a test-only import directory with a small inference spy.
        # Actual process supervisor, FFmpeg and CLI maps/Autocut are unchanged.
        from autoreels.orchestr import local_pipeline, review_draft
        (stubs / "faster_whisper.py").write_text(
            "from pathlib import Path\n"
            "from types import SimpleNamespace as N\n"
            "import subprocess\n"
            "class WhisperModel:\n"
            "    def __init__(self, path, **kwargs):\n"
            "        assert kwargs == dict(device='cpu', compute_type='int8', local_files_only=True)\n"
            "    def transcribe(self, audio, **kwargs):\n"
            "        assert kwargs == dict(language='ru', word_timestamps=True)\n"
            "        assert Path(audio).stat().st_size > 0\n"
            "        subprocess.run(['ffmpeg','-v','error','-xerror','-i',audio,'-map','0:a:0','-f','null','-'],check=True)\n"
            "        return [N(words=[N(word='Тест.',start=0.1,end=0.8),N(word='Проверка.',start=1.0,end=1.8)])],N(language='ru')\n",
            encoding="utf-8")
        if editor_case:
            # Inject the existing word fixture into the test-only child.
            # Actual speech map, thought map, Autocut and apply remain real.
            (stubs / "words.json").write_text(json.dumps(words), encoding="utf-8")
            stub = stubs / "faster_whisper.py"
            stub.write_text(stub.read_text().replace(
                "return [N(words=[N(word='Тест.',start=0.1,end=0.8),N(word='Проверка.',start=1.0,end=1.8)])],N(language='ru')",
                "import json; return [N(words=[N(word=w['word'],start=w['t0'],end=w['t1']) for w in json.loads(Path(__file__).with_name('words.json').read_text())])],N(language='ru')"),
                encoding="utf-8")
        old_path = os.environ.get("PYTHONPATH", "")
        monkeypatch.setenv("PYTHONPATH", str(stubs) + (os.pathsep + old_path if old_path else ""))
        if owner_case:
            from autoreels.orchestr import (owner_editor,owner_export_source,owner_export_plan,
                owner_render,editor_revisions,registered_editor,registered_history)
            bound,job=owner_editor.analyze_generated(library,model_dir=model,
                source_id=imported.source_id,source_sha256=imported.source_sha256,enabled=True)
            assert job.status=="success",job
            with closing(sqlite3.connect(project.control/"jobs.sqlite")) as db:
                ledger=execution.Ledger(db,initialize=False)
                snapshot=local_pipeline.result(ledger,bound)
                initial=owner_editor.accept_generated(library,bound,label=snapshot.candidates[0].label,
                    artifact_sha256=job.artifact_sha256,enabled=True)
                uid=initial.clip_uids[0][1]
                from autoreels.orchestr import accepted_editor
                view=accepted_editor.project_current
                with closing(sqlite3.connect(project.editor/registered_editor.DB)) as edb:
                    store=editor_revisions.Store(edb,initialize=False)
                    projection=view(store,project_id=initial.project_id,clip_uid=uid,
                        expected_revision=initial.number,expected_plan_sha256=initial.plan_sha256)
                    reel=initial.manifest().reels[0]
                    index=next(i for i in projection.word_indices if len(reel.subtitles[i].word)<100
                               and not any(c.isspace() for c in reel.subtitles[i].word))
                    word=reel.subtitles[index].word
                    registered_history.apply(store,editor_revisions.Correction(
                        project_id=initial.project_id,op_id="owner-edit",clip_uid=uid,
                        base_revision=initial.number,base_plan_sha256=initial.plan_sha256,
                        word_index=index,expected_text=word,replacement=word+"!"),max_revision=100)
                    edited=store.current(initial.project_id)
                assert edited.number==initial.number+1
                ids=dict(source_id=bound.source_id,source_sha256=bound.source_sha256,enabled=True)
                owner_export_source.stage(library,**ids)
                owner_export_plan.freeze(library,expected_revision=edited.number,
                    expected_plan_sha256=edited.plan_sha256,clip_uid=uid,**ids)
                result=owner_render.run_generated(ledger,project.control,bound.source_id,enabled=True)
                assert result.status=="success",result
                output=project.control/"reels-out"/bound.source_id/"_gate"/owner_render.GATE/"r01.mp4"
                assert sha(output)==result.artifact_sha256
                _,original=local_library.verified_source(library,True,
                    source_id=bound.source_id,source_sha256=bound.source_sha256)
                assert sha(original)==sha(source)==bound.source_sha256
                print("D4-C4 PASS: real import, offline analysis with inference spies, selection, edit, frozen revision, supervised decoded MP4")
            return
        control = tmp_path / "control"
        control.mkdir()
        bound = local_pipeline.bind(root, work, control, **args)
        db_path = control / "jobs.sqlite"
        with closing(sqlite3.connect(db_path)) as db:
            ledger = execution.Ledger(db)
            if prepare_only:
                return bound,db_path,source,stubs
            queued = local_pipeline.submit(ledger, bound)
            assert queued.status == "queued" and queued.fence == 0
            assert local_pipeline.submit(ledger, bound) == queued
            assert sorted(p.name for p in work.iterdir()) == ["config"]
        # Restart/open existing Ledger before launch; no second scheduler.
        with closing(sqlite3.connect(db_path)) as db:
            ledger = execution.Ledger(db, initialize=False)
            job = local_pipeline.worker_once(ledger, bound)
            assert job.status == ("success" if editor_case else "empty"), job
            assert job.fence == 1
            assert (job.artifact_sha256 is not None) == editor_case
            assert local_pipeline.worker_once(ledger, bound) == job
            assert local_pipeline.submit(ledger, bound) == job
            if editor_case:
                from autoreels.orchestr import (local_pipeline_editor, editor_revisions,
                    render_targets, accepted_editor, registered_history, pipeline_gateway)
                from autoreels.core.models import Transcript
                snapshot = local_pipeline.result(ledger, bound)
                assert snapshot.candidates
                # Status does not hash original/model/staged media. Actual
                # acceptance continues through the full verifier.
                def forbidden_hash(*args, **kwargs):
                    raise AssertionError("full input verification invoked")
                with monkeypatch.context() as mp:
                    mp.setattr(local_pipeline, "_file_digest", forbidden_hash)
                    mp.setattr(local_intake.reviews, "artifact_hash", forbidden_hash)
                    assert local_pipeline.result_for_view(ledger, bound) == snapshot
                    with pytest.raises(AssertionError, match="full input verification invoked"):
                        local_pipeline.result(ledger, bound)
                # Change a bounded output record without changing its source
                # identity. A prior Ledger success must not bless new bytes.
                speech_path = work / "transcripts" / (bound.source_id + ".speechmap.json")
                raw_speech = speech_path.read_bytes()
                try:
                    speech_path.write_bytes(raw_speech + b" ")
                    with pytest.raises(execution.Conflict, match="output records changed"):
                        local_pipeline.result_for_view(ledger, bound)
                finally:
                    speech_path.write_bytes(raw_speech)
                assert local_pipeline.result_for_view(ledger, bound) == snapshot
                print("UX-D3C-A PASS: exact bounded artifact metadata without full media/model hashing; changed record rejected")
                editor = tmp_path / "editor"
                editor.mkdir()
                export = tmp_path / "export"
                export.mkdir()
                _stage_config(export, monkeypatch)
                target = render_targets.RenderTarget(target_id="ci-desktop", kind="desktop",
                    platform="synthetic", availability="ready", authorized=True,
                    adapter_version="fixture-v1", capabilities=["render"])
                inventory = render_targets.RenderInventory(schema_version=1, modes=[],
                    targets=[target], execution_enabled=True)
                def decode(path):
                    run("-v", "error", "-xerror", "-nostdin", "-i", path,
                        "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-")
                label = snapshot.candidates[0].label
                with closing(sqlite3.connect(control / "editor.sqlite")) as edb:
                    store = editor_revisions.Store(edb)
                    kwargs = dict(label=label, inventory=inventory, verify=decode)
                    with pytest.raises(execution.Conflict):
                        local_pipeline_editor.accept(ledger, bound, store, editor,
                            artifact_sha256="0"*64, **kwargs)
                    assert not any(editor.iterdir())
                    initial, binding, plan_sha = local_pipeline_editor.accept(
                        ledger, bound, store, editor, artifact_sha256=job.artifact_sha256, **kwargs)
                    assert initial.number == 0 and initial.plan_sha256 == plan_sha
                    assert initial.manifest().source_sha256 == imported.source_sha256
                    assert local_pipeline.result(ledger, bound) == snapshot
                    uid = initial.clip_uids[0][1]
                    projected = accepted_editor.project_current(store, project_id=initial.project_id,
                        clip_uid=uid, expected_revision=0, expected_plan_sha256=plan_sha)
                    reel = initial.manifest().reels[0]
                    index = next(i for i in projected.word_indices if len(reel.subtitles[i].word)<100
                                 and not any(c.isspace() for c in reel.subtitles[i].word))
                    original = reel.subtitles[index].word
                    correction = editor_revisions.Correction(project_id=initial.project_id,
                        op_id="c1-edit", clip_uid=uid, base_revision=0, base_plan_sha256=plan_sha,
                        word_index=index, expected_text=original, replacement=original+"!")
                    registered_history.apply(store, correction, max_revision=100)
                    edited = store.current(initial.project_id)
                    assert edited.number == 1 and edited.plan_sha256 != plan_sha
                    replay, _, _ = local_pipeline_editor.accept(ledger, bound, store, editor,
                        artifact_sha256=job.artifact_sha256, **kwargs)
                    assert replay == edited
                    # Existing exact revision export, same full source, same Ledger.
                    (export / "incoming").mkdir()
                    shutil.copyfile(source, export / "incoming" / binding.source_name)
                    assert pipeline_gateway.register_fixture_source(export, intent=binding.intent,
                        inventory=inventory, workspace_target_id="ci-desktop", verify=decode) == binding
                    frozen = accepted_editor.prepare_registered_export(editor, export, store,
                        project_id=initial.project_id, source_binding=binding, inventory=inventory,
                        workspace_target_id="ci-desktop", initial_plan_sha256=plan_sha,
                        expected_revision=1, expected_plan_sha256=edited.plan_sha256,
                        clip_uid=uid, job_id="c1-export", gate="ui-c1")
                    assert frozen.bound.request.plan_sha256 == edited.plan_sha256
                ledger.submit(frozen.bound.request)
                def validate(output):
                    decode(output)
                    assert output.stat().st_size <= 64 * 1024**2
                rendered = staged_executor.run_supervised_bound(ledger, frozen.bound,
                    worker_id="ci-worker", clock_ms=lambda: time.monotonic_ns() // 1_000_000,
                    fixture_argv=(sys.executable, str(Path(__file__).with_name("staged_fixture_child.py")),
                                  str(export), imported.source_id, "r01", "ui-c1"),
                    verify=validate, timeout_sec=60)
                output = export / "reels-out" / imported.source_id / "_gate/ui-c1/r01.mp4"
                assert rendered.status == "success" and rendered.artifact_sha256 == sha(output)
                assert local_pipeline.result(ledger, bound) == snapshot
                assert not (work / "reviews" / (imported.source_id + ".review.json")).exists()
                print("UX-C1 PASS: full queued pipeline (ASR spy) -> explicit proposal -> editor revision -> decoded MP4")
                return
            with pytest.raises(execution.Conflict):
                local_pipeline.result(ledger, bound)
        path = work / "manifests" / (imported.source_id + ".json")
        tx_path, = (work / "cache").glob("*.transcript.json")
        from autoreels.core.models import Transcript
        tx = Transcript.model_validate_json(tx_path.read_bytes())
        snapshot = review_draft.read_draft(work, imported.source_id)
        assert not calls  # only child invoked its separate test-only spy
        print("UX-B2E PASS: durable explicit full pipeline queue -> actual supervised child -> truthful empty, replay without restart")
    else:
        path, tx, snapshot = local_transcription.prepare_and_propose(root, work, **args)
        assert len(calls) == 1
    assert tx.provider == "faster_whisper" and tx.source_sha256 == imported.source_sha256
    assert [w.word for w in tx.words] == ["Тест.", "Проверка."]
    manifest = Manifest.model_validate_json(path.read_bytes())
    assert manifest.source_sha256 == sha(source) == imported.source_sha256
    assert manifest.source_hash_scheme == "full" and manifest.source_path == ""
    assert manifest.transcript_params_key == transcript_identity(tx)
    assert cli._resolve_cached_transcript(manifest, work / "cache") == tx
    assert not manifest.reels
    assert snapshot is not None
    assert snapshot.recorded_source_id == "full:" + imported.source_sha256
    assert not snapshot.candidates  # 3 seconds cannot meet existing clip duration rules
    speech = json.loads((work / "transcripts" / (imported.source_id + ".speechmap.json")).read_text())
    thought = json.loads((work / "transcripts" / (imported.source_id + ".map.json")).read_text())
    assert speech["source_sha256"] == thought["source_sha256"] == imported.source_sha256
    assert thought["transcript_key"] == manifest.transcript_params_key
    al = json.loads((work / "transcripts" / (imported.source_id + ".align.json")).read_text())
    pros = json.loads((work / "transcripts" / (imported.source_id + ".prosody.json")).read_text())
    assert al["source_sha256"] == pros["source_sha256"] == imported.source_sha256
    assert len(al["words"]) == len(tx.words) and not al["failed_chunks"]
    assert pros["align_transcript"] == al["transcript"]
    assert not (work / "reviews" / (imported.source_id + ".review.json")).exists()
    assert sha(work / "inputs" / manifest.source) == sha(source)
    receipt, original = local_intake.verified_source(root, True,
        source_id=imported.source_id, source_sha256=imported.source_sha256)
    assert sha(original) == receipt.binding.intent.source_sha256
    with pytest.raises(ValueError, match="fresh trusted"):
        local_transcription.prepare(root, work, **args)
    assert len(calls) == (0 if supervised else 1)
    print("UX-B2C PASS: actual imported MP4/audio extraction -> offline ASR interface (inference spy) -> full-hash transcript/Manifest")
    print("UX-B2D PASS: same-source acoustic map -> offline thought map -> checked Autocut draft; truthful empty result")


def test_d3a_persistent_local_library(tmp_path, monkeypatch):
    """Two actual generated uploads; no fake recognition or execution grant."""
    import asyncio
    from uuid import uuid4
    from fastapi import HTTPException, Request
    from autoreels.orchestr import local_library, local_intake
    root = tmp_path / "library"
    root.mkdir()
    def upload(path, rid):
        with path.open("rb") as handle:
            async def receive():
                block = handle.read(1024 * 1024)
                return {"type":"http.request","body":block,"more_body":bool(block)}
            request = Request({"type":"http","method":"PUT",
                "headers":[(b"content-length",str(path.stat().st_size).encode())]}, receive)
            return asyncio.run(local_library.admit(root, True, "same-name.mp4", rid, request))
    inputs = []
    for i, freq in enumerate((440, 660)):
        path = tmp_path / f"generated-{i}.mp4"
        run("-v","error","-nostdin","-f","lavfi","-i","testsrc2=s=160x120:r=24:d=2",
            "-f","lavfi","-i",f"sine=frequency={freq}:sample_rate=48000:duration=2",
            "-c:v","libx264","-threads","2","-preset","ultrafast","-pix_fmt","yuv420p",
            "-c:a","aac","-shortest",path)
        inputs.append(path)
    assert local_library.projects(root, True) == ()
    assert not (root / local_library.DIRECTORY).exists()
    with pytest.raises(HTTPException) as e:
        local_library.projects(root, False)
    assert e.value.status_code == 404
    first = upload(inputs[0], str(uuid4()))
    # Preserve a marker in the first work directory; this is a storage
    # isolation assertion, not a claim that analysis or export ran.
    first.editor.mkdir()
    marker = first.editor / "preserve.txt"
    marker.write_text("first project stays", encoding="utf-8")
    second = upload(inputs[1], str(uuid4()))
    assert first.directory != second.directory
    assert first.view.source_id != second.view.source_id
    assert first.view.source_sha256 != second.view.source_sha256
    assert first.view.filename == second.view.filename
    assert marker.read_text() == "first project stays"
    # Stateless reconstruction, as after restarting the application.
    restored = {p.view.source_id:p for p in local_library.projects(root, True)}
    assert restored == {first.view.source_id:first,second.view.source_id:second}
    for project, original in zip((first,second),inputs):
        p, source = local_library.verified_source(root, True,
            source_id=project.view.source_id,source_sha256=project.view.source_sha256)
        assert p == project and sha(source) == sha(original)
        assert project.analysis.parent == project.control.parent == project.editor.parent == project.directory
    # Ordinary metadata inspection must not reread the large originals.
    def forbidden(*args, **kwargs):
        raise AssertionError("metadata must not hash media")
    with monkeypatch.context() as mp:
        mp.setattr(local_intake.reviews,"artifact_hash",forbidden)
        assert len(local_library.projects(root, True)) == 2
        assert local_library.lookup(root, True, source_id=first.view.source_id,
            source_sha256=first.view.source_sha256) == first
    with pytest.raises(HTTPException) as e:
        upload(inputs[1], first.request_id)
    assert e.value.status_code == 409
    with pytest.raises(HTTPException) as e:
        local_library.lookup(root,True,source_id=first.view.source_id,source_sha256=second.view.source_sha256)
    assert e.value.status_code == 409
    with pytest.raises(HTTPException) as e:
        upload(inputs[0], "../escape")
    assert e.value.status_code == 422
    # A failed/incomplete upload never removes existing accepted projects.
    pending = root / local_library.DIRECTORY / str(uuid4())
    pending.mkdir()
    assert len(local_library.projects(root, True)) == 2
    assert marker.read_text() == "first project stays"
    p, source = local_library.verified_source(root, True,
        source_id=first.view.source_id,source_sha256=first.view.source_sha256)
    assert sha(source) == sha(inputs[0])
    # Capacity remains bounded; no silently evicted source or reservation.
    with monkeypatch.context() as mp:
        mp.setattr(local_library,"MAX_PROJECTS",3)
        with pytest.raises(HTTPException) as e:
            upload(inputs[1], str(uuid4()))
        assert e.value.status_code == 409
        assert len(local_library.projects(root,True)) == 2
    print("UX-D3A PASS: two actual generated imports, isolated workspaces, receipt reopen, exact source binding and no overwrite")

    # D3C-B: only explicitly provisioned synthetic projects gain a control.
    # Reuse the two actual admitted sources and existing storage adapters.
    from autoreels.orchestr import (local_library_control, local_pipeline,
        local_analysis_http, registered_editor, registered_render,
        editor_revisions, ingest, pipeline_gateway)
    from autoreels.core.media_input import restricted_input
    model = tmp_path / "library-model"
    model.mkdir()
    for name in ("model.bin", "config.json", "tokenizer.json", "mms-fa.pt"):
        (model / name).write_bytes(b"synthetic placeholder only")
    for project in (first,second):
        with pytest.raises(HTTPException) as e:
            local_library_control.recover(root,True,source_id=project.view.source_id,
                source_sha256=project.view.source_sha256,model_dir=model)
        assert e.value.status_code == 404
    # The marker above proves first-workspace retention. Remove only that
    # test-owned marker before provisioning the fresh editor Store.
    marker.unlink()
    controls = []
    for project in (first,second):
        project.analysis.mkdir()
        _stage_config(project.analysis,monkeypatch)
        (project.analysis/"inputs").rmdir()
        (project.analysis/"reviews").rmdir()
        project.control.mkdir()
        _stage_config(project.control,monkeypatch)
        (project.control/"incoming").mkdir()
        _, original = local_library.verified_source(root,True,source_id=project.view.source_id,
            source_sha256=project.view.source_sha256)
        intent = ingest.SourceIntent(stem=project.view.source_id,
            source_sha256=project.view.source_sha256,source_size=project.view.size_bytes,
            target_id=registered_editor.TARGET,target_kind="desktop",mode="auto")
        shutil.copyfile(original,project.control/"incoming"/(intent.stem+".mp4"))
        def decode(path):
            run("-v","error","-nostdin","-xerror",*restricted_input(path,"mov"),
                "-map","0:v:0","-map","0:a:0","-f","null","-")
        pipeline_gateway.register_fixture_source(project.control,intent=intent,
            inventory=registered_editor.inventory(),workspace_target_id=registered_editor.TARGET,verify=decode)
        (project.control/registered_render.CONTROL/"worker").mkdir(parents=True)
        project.editor.mkdir(exist_ok=True)
        with closing(sqlite3.connect(project.editor/registered_editor.DB)) as db:
            editor_revisions.Store(db)
        with closing(sqlite3.connect(project.control/"jobs.sqlite")) as db:
            execution.Ledger(db)
        bound=local_pipeline.bind(project.intake,project.analysis,project.control,enabled=True,
            source_id=project.view.source_id,source_sha256=project.view.source_sha256,model_dir=model)
        control=local_library_control.seal(root,True,bound=bound)
        assert local_library_control.seal(root,True,bound=bound)==control
        controls.append(control)
    one,two=controls
    assert one.ledger_path!=two.ledger_path and one.editor_root!=two.editor_root
    assert local_analysis_http.view(one).status=="ready"
    assert local_analysis_http.view(two).status=="ready"
    body=local_analysis_http.LocalAnalysisStart(source_id=one.bound.source_id,source_sha256=one.bound.source_sha256)
    assert local_analysis_http.start(one,body).status=="queued"
    assert local_analysis_http.view(two).status=="ready"
    with pytest.raises(HTTPException) as e:
        local_analysis_http.start(two,body)
    assert e.value.status_code==409
    # Fresh process state is not necessary for reconstructing the exact
    # controls. Ordinary recovery never rehashes the original or model.
    with monkeypatch.context() as mp:
        mp.setattr(local_pipeline,"_file_digest",forbidden)
        mp.setattr(local_intake.reviews,"artifact_hash",forbidden)
        for expected,status in ((one,"queued"),(two,"ready")):
            recovered=local_library_control.recover(root,True,source_id=expected.bound.source_id,
                source_sha256=expected.bound.source_sha256,model_dir=model)
            assert recovered==expected
            assert local_analysis_http.view(recovered).status==status
    # A receipt copied from another project must not route to its Ledger.
    path=second.control/local_library_control.RECEIPT
    saved=path.read_bytes()
    path.chmod(0o600)
    try:
        path.write_bytes((first.control/local_library_control.RECEIPT).read_bytes())
        with pytest.raises(HTTPException) as e:
            local_library_control.recover(root,True,source_id=two.bound.source_id,
                source_sha256=two.bound.source_sha256,model_dir=model)
        assert e.value.status_code==409
    finally:
        path.write_bytes(saved)
        path.chmod(0o400)
    assert local_analysis_http.view(one).status=="queued"
    assert local_analysis_http.view(two).status=="ready"
    # No worker was started, no ASR or output is asserted by this check.
    print("UX-D3C-B PASS: two explicitly sealed source controls, separate Ledger/Store, exact recovery and cross-project rejection")

    # D3C-C1: actual authenticated ASGI routing, no worker or real media.
    from fastapi.testclient import TestClient
    from pydantic import SecretStr
    from autoreels.orchestr import settings
    from autoreels.orchestr.app import app
    origin="https://127.0.0.1:8768"
    password="synthetic-library-routing-test"
    async def loopback(scope,receive,send):
        if scope["type"]=="http":
            scope=dict(scope,client=("127.0.0.1",12345))
        await app(scope,receive,send)
    def selector(control):
        return dict(source_id=control.bound.source_id,source_sha256=control.bound.source_sha256)
    with monkeypatch.context() as mp:
        mp.setattr(settings,"settings",settings.Settings(root=root,port=8768,local_intake=True,
            local_library=True,local_library_model_dir=model,private_origin=origin,
            owner_digest=SecretStr(hashlib.sha256(password.encode()).hexdigest())))
        with TestClient(loopback,base_url=origin) as client:
            assert client.get("/api/local-analysis",params=selector(one)).status_code==401
            client.auth=("owner",password)
            assert client.get("/api/local-analysis").status_code==404
            assert client.get("/api/local-analysis",params={"source_id":one.bound.source_id}).status_code==422
            mixed=dict(source_id=one.bound.source_id,source_sha256=two.bound.source_sha256)
            assert client.get("/api/local-analysis",params=mixed).status_code==409
            duplicate=[*selector(one).items(),("source_id",two.bound.source_id)]
            assert client.get("/api/local-analysis",params=duplicate).status_code==422
            for control,status in ((one,"queued"),(two,"ready")):
                query=selector(control)
                response=client.get("/api/local-analysis",params=query)
                assert response.status_code==200,response.text
                assert response.json()["source_id"]==control.bound.source_id
                assert response.json()["status"]==status
                for route in ("/api/registered-editor","/api/registered-export"):
                    response=client.get(route,params=query)
                    assert response.status_code==200,response.text
                    assert response.json()["enabled"] is False
            headers={"Origin":origin}
            assert client.put("/api/local-analysis",params=selector(two),json=selector(two)).status_code==403
            assert client.put("/api/local-analysis",json=selector(two),headers=headers).status_code==404
            assert client.put("/api/local-analysis",params=selector(two),json=selector(one),headers=headers).status_code==409
            assert client.get("/api/local-analysis",params=selector(two)).json()["status"]=="ready"
            response=client.put("/api/local-analysis",params=selector(two),json=selector(two),headers=headers)
            assert response.status_code==200,response.text
            assert response.json()["status"]=="queued"
            assert client.get("/api/local-analysis",params=selector(one)).json()["status"]=="queued"
            for route in ("/api/registered-editor","/api/registered-export","/api/autocut-proposal"):
                assert client.get(route,params=mixed).status_code==409
    print("UX-D3C-C1 PASS: authenticated source-scoped analysis admission and editor/export routing, no cross-project fallback")



def test_owner_render_generated_mp4(tmp_path, monkeypatch):
    from autoreels.orchestr import (owner_render, owner_context, owner_export_source,
        owner_export_plan, owner_resource_policy as policy, editor_revisions, registered_editor)
    root=tmp_path/"control"
    root.mkdir()
    _stage_config(root,monkeypatch)
    stem="local-"+"a"*32
    source=root/"inputs"/(stem+".mp4")
    run("-v","error","-nostdin","-f","lavfi","-i","testsrc2=s=640x480:r=30:d=4",
        "-f","lavfi","-i","sine=frequency=440:sample_rate=48000:duration=4",
        "-c:v","libx264","-threads","2","-pix_fmt","yuv420p","-c:a","aac","-t","4",source)
    digest=sha(source)
    manifest=Manifest(source=source.name,source_sha256=digest,source_hash_scheme="full",
        duration_preset="shorts",run_key="synthetic",
        setup=SetupProfile(setup_id="synthetic",crop=Crop(x=184,y=0,w=270,h=480),
            frame=[640,480],scale=[360,640]),
        reels=[Reel(id="r01",start=0.5,end=3.5,score=80,hook="h",planned=True,
            title="synthetic",description="synthetic",
            subtitles=[Word(word="ПРИВЕТ",t0=0.9,t1=2.8)])])
    raw=manifest.model_dump_json().encode()
    plan_sha=hashlib.sha256(raw).hexdigest()
    editor=tmp_path/"editor"
    editor.mkdir()
    with closing(sqlite3.connect(editor/registered_editor.DB)) as db:
        store=editor_revisions.Store(db)
        rev=store.import_initial("project",raw,expected_sha256=plan_sha)
    # Use actual Store revision and actual rendering. Intake/owner preparation
    # are tested separately; this harness constructs their exact receipt shape.
    hashes={p.name:sha(p) for p in (root/"config").iterdir()}
    base=dict(profile=policy.PROFILE,source_id=stem,source_sha256=digest,execution_enabled=False)
    (root/owner_context.RECEIPT).write_text(json.dumps(base|dict(config_sha256=hashes,
        fps=30.,minimum_free_bytes=0)))
    (root/owner_export_source.RECEIPT).write_text(json.dumps(base|dict(size_bytes=source.stat().st_size)))
    (root/owner_export_plan.RECEIPT).write_text(json.dumps(base|dict(config_sha256=hashes,
        project_id="project",revision=rev.number,plan_sha256=plan_sha,clip_uid=rev.clip_uids[0][1])))
    plan=root/"reviews"/(stem+".review.json")
    plan.write_bytes(raw)
    with closing(sqlite3.connect(root/"jobs.sqlite")) as db:
        ledger=execution.Ledger(db)
        with pytest.raises(ValueError,match="disabled"):
            owner_render.run_generated(ledger,root,stem)
        job=owner_render.run_generated(ledger,root,stem,enabled=True)
        assert job.status=="success",job
        output=root/"reels-out"/stem/"_gate"/owner_render.GATE/"r01.mp4"
        assert sha(output)==job.artifact_sha256
        assert sha(source)==digest and sha(plan)==plan_sha
        with pytest.raises(execution.Conflict):
            owner_render.run_generated(ledger,root,stem,enabled=True)


def test_owner_full_pipeline_generated(tmp_path, monkeypatch):
    _exercise_local_pipeline(tmp_path, monkeypatch, "owner")
