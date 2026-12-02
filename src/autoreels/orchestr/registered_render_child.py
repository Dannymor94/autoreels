"""Fixed internal synthetic render child. No client argv or network operations."""
import sys
from pathlib import Path
from autoreels import __main__ as cli
from .registered_editor import STEM

GATE = "ui-registered-export"

def main():
    if len(sys.argv)!=2:
        raise ValueError("fixed workspace required")
    root=Path(sys.argv[1])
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
        reels_filter="r01",gate_name=GATE,profile="h264",encoder="libx264",
        pull_first=False,archive_source=False,fallback=False,allow_stale=False,
        auto_recrop=False,_raise_on_failure=True)
    if list(outputs)!=[root/"reels-out"/STEM/"_gate"/GATE/"r01.mp4"]:
        raise RuntimeError("unexpected synthetic output")

if __name__=="__main__":
    main()
