"""Fixed internal synthetic render child. No client argv or network operations."""
import sys
from contextlib import nullcontext
from autoreels.core.media_input import restrict_bound_source
from pathlib import Path
from autoreels import __main__ as cli
from .registered_editor import STEM
from . import autocut_policy

GATE = "ui-registered-export"

def main():
    if len(sys.argv) not in (2,3,4):
        raise ValueError("fixed workspace required")
    root=Path(sys.argv[1])
    autocut=len(sys.argv)==3 and sys.argv[2]=="--autocut-v1"
    local=len(sys.argv)==4 and sys.argv[2]=="--local-pipeline-v1"
    if len(sys.argv)==4 and not local:
        raise ValueError("unsupported local profile")
    stem=sys.argv[3] if local else autocut_policy.STEM if autocut else STEM
    clip=sys.argv[2] if len(sys.argv)==3 and not autocut else "r01"
    if clip not in tuple(f"r{i:02d}" for i in range(1,17)):
        raise ValueError("unsupported synthetic clip")
    gate=GATE if len(sys.argv)==2 or autocut or local else "ui-registered-batch-"+clip
    if not root.is_absolute() or not root.is_dir() or root!=root.resolve():
        raise ValueError("canonical workspace required")
    if local:
        autocut_policy.require_local_render_plan(root,stem)
    def forbidden(*args,**kwargs):
        raise RuntimeError("provider, pull or archive forbidden in synthetic pilot")
    cli._make_pool=forbidden
    cli._git_pull=forbidden
    cli._archive_video=forbidden
    from .registered_runtime import snapshot
    _,ffmpeg,_=snapshot(root)
    scope=restrict_bound_source(root/"inputs"/(stem+".mp4")) if local else nullcontext()
    with scope:
        outputs=cli.cmd_render(root=root,ffmpeg=ffmpeg,
            _manifest_paths=[root/"reviews"/(stem+".review.json")],
            reels_filter=clip,gate_name=gate,profile="h264",encoder="libx264",
            pull_first=False,archive_source=False,fallback=False,allow_stale=False,
            auto_recrop=False,_raise_on_failure=True,_registered_window_projection=True)
    if list(outputs)!=[root/"reels-out"/stem/"_gate"/gate/(clip+".mp4")]:
        raise RuntimeError("unexpected synthetic output")

if __name__=="__main__":
    main()
