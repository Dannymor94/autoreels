"""Test-only foreground render child; not a public command or live worker."""
import sys
from contextlib import nullcontext
from autoreels.core.media_input import restrict_bound_source
import re
from pathlib import Path

from autoreels import __main__ as cli


def main():
    root, stem, clip, gate = sys.argv[1:]
    root = Path(root)
    # Only explicitly selected generated test clips are allowed.
    if ((stem, clip, gate) not in {("DEMO", "r01", "ui-ffmpeg"), ("DEMO", "r02", "ui-ffmpeg-2"), ("v", "r01", "ui-int04b")}
            and not (re.fullmatch(r"local-[0-9a-f]{32}", stem) and (clip, gate)==("r01", "ui-c1"))):
        raise ValueError("unsupported synthetic fixture")
    def forbidden(*args, **kwargs):
        raise AssertionError("unexpected git pull or source archive")
    cli._git_pull = forbidden
    cli._archive_video = forbidden
    scope = restrict_bound_source(root/"inputs"/(stem+".mp4")) if gate=="ui-c1" else nullcontext()
    with scope:
        outputs = cli.cmd_render(
            root=root, _manifest_paths=[root / "reviews" / (stem + ".review.json")],
            reels_filter=clip, gate_name=gate, profile="h264", encoder="libx264",
            pull_first=False, archive_source=False, fallback=False, allow_stale=False,
            auto_recrop=False, _raise_on_failure=True,
        )
    expected = root / "reels-out" / stem / "_gate" / gate / (clip + ".mp4")
    if list(outputs) != [expected]:
        raise RuntimeError("unexpected synthetic output")


if __name__ == "__main__":
    main()
