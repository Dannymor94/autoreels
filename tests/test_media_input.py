from pathlib import Path
import pytest
from autoreels.core.media_input import input_args, restricted_input

def test_explicit_restricted_local_input(tmp_path):
    p = tmp_path / "source.mp4"
    p.write_bytes(b"fixture")
    assert input_args("legacy.mp4") == ["-i", "legacy.mp4"]
    args = input_args(p, restricted_mp4=True)
    assert args == ["-protocol_whitelist", "file", "-max_alloc", "67108864",
                    "-probesize", "8388608", "-analyzeduration", "5000000",
                    "-f", "mov", "-enable_drefs", "0", "-use_absolute_path", "0", "-i", str(p)]
    assert "-enable_drefs" not in restricted_input(p, "matroska")
    for candidate in (Path("relative.mp4"), tmp_path / "missing.mp4"):
        with pytest.raises(ValueError):
            input_args(candidate, restricted_mp4=True)
    alias = tmp_path / "alias.mp4"
    alias.symlink_to(p)
    with pytest.raises(ValueError):
        input_args(alias, restricted_mp4=True)
    with pytest.raises(ValueError):
        restricted_input(p, "concat")
