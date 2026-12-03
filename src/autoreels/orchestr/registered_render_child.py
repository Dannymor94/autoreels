"""Fixed internal synthetic render child. No client argv or network operations."""
import sys
from pathlib import Path
from autoreels import __main__ as cli
from .registered_editor import STEM

GATE = "ui-registered-export"

def main():
    if len(sys.argv) not in (2,3):
        raise ValueError("fixed workspace required")
    root=Path(sys.argv[1])
    clip=sys.argv[2] if len(sys.argv)==3 else "r01"
    if clip not in tuple(f"r{i:02d}" for i in range(1,17)):
        raise ValueError("unsupported synthetic clip")
    gate=GATE if len(sys.argv)==2 else "ui-registered-batch-"+clip
    if not root.is_absolute() or not root.is_dir() or root!=root.resolve():
        raise ValueError("canonical workspace required")
    def forbidden(*args,**kwargs):
        raise RuntimeError("provider, pull or archive forbidden in synthetic pilot")
    cli._make_pool=forbidden
    cli._git_pull=forbidden
    cli._archive_video=forbidden
    from .registered_runtime import snapshot
    _,ffmpeg,_=snapshot(root)
    outputs=cli.cmd_render(root=root,ffmpeg=ffmpeg,
        _manifest_paths=[root/"reviews"/(STEM+".review.json")],
        reels_filter=clip,gate_name=gate,profile="h264",encoder="libx264",
        pull_first=False,archive_source=False,fallback=False,allow_stale=False,
        auto_recrop=False,_raise_on_failure=True,_registered_window_projection=True)
    if list(outputs)!=[root/"reels-out"/STEM/"_gate"/gate/(clip+".mp4")]:
        raise RuntimeError("unexpected synthetic output")

if __name__=="__main__":
    main()
