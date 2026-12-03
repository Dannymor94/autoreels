"""Generated fixture only, no owner media."""
import hashlib
from pathlib import Path
from autoreels.core.models import Crop,Manifest,Reel,SetupProfile,Word,Segment
from autoreels.orchestr import ingest,pipeline_gateway,registered_editor

def provision(root:Path,raw:bytes,verify=lambda p:None,*,batch=False,multi_edit=False):
    for name in ("incoming","inputs","reviews"):
        (root/name).mkdir(exist_ok=True)
    (root/"incoming"/(registered_editor.STEM+".mp4")).write_bytes(raw)
    digest=hashlib.sha256(raw).hexdigest()
    intent=ingest.SourceIntent(stem=registered_editor.STEM,source_sha256=digest,source_size=len(raw),
        target_id=registered_editor.TARGET,target_kind="desktop",mode="auto")
    binding=pipeline_gateway.register_fixture_source(root,intent=intent,
        inventory=registered_editor.inventory(),workspace_target_id=registered_editor.TARGET,verify=verify)
    manifest=Manifest(source=binding.source_name,source_sha256=digest,duration_preset="shorts",run_key="registered-fixture",
        setup=SetupProfile(setup_id="synthetic",crop=Crop(x=92,y=0,w=136,h=240),frame=[320,240],scale=[360,640]),
        reels=[Reel(id="r01",start=0.0,end=3.0,score=80,hook="synthetic",title="fixture",description="fixture",
                    subtitles=[Word(word="Превет",t0=0.1,t1=0.8),Word(word="мир",t0=1.0,t1=2.0)])])
    if batch:
        second=manifest.reels[0].model_copy(update={"id":"r02","start":0.0,"end":2.0,"title":"second"})
        first=manifest.reels[0].model_copy(update={"planned":True,
            "segments":[Segment(start=0.0,end=2.1),Segment(start=2.2,end=3.0)],
            "subtitles":[*manifest.reels[0].subtitles,Word(word="снова",t0=2.3,t1=2.8)]})
        if multi_edit:
            second=second.model_copy(update={"planned":True,"end":3.0,
                "segments":[Segment(start=0.0,end=2.1),Segment(start=2.2,end=3.0)],
                "subtitles":[Word(word="Втарой",t0=0.1,t1=0.8),Word(word="клип",t0=1.0,t1=2.0),
                             Word(word="конец",t0=2.3,t1=2.8)]})
        manifest=manifest.model_copy(update={"reels":[first,second]})
    plan=manifest.model_dump_json().encode()
    (root/"reviews"/(registered_editor.STEM+".review.json")).write_bytes(plan)
    config=registered_editor.RegisteredEditorConfig(binding=binding,initial_plan_sha256=hashlib.sha256(plan).hexdigest(),batch_mode=batch)
    registered_editor.provision(root,config)
    return config
