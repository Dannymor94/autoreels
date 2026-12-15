import pytest
from autoreels.orchestr import owner_resource_policy as p


def check(**changes):
    args = dict(source_bytes=p.MAX_SOURCE_BYTES, duration_seconds=1800,
                width=1920, height=1080, fps=60, codec="h264",
                container="mov", free_bytes=8*p.GIB)
    return p.budget(**(args | changes))


def test_exact_limits_and_storage():
    result = check()
    assert result.additional_bytes == 4*p.GIB + p.MAX_OUTPUT_BYTES
    assert result.minimum_free_bytes == result.additional_bytes + 2*p.GIB
    assert check(free_bytes=result.minimum_free_bytes) == result
    with pytest.raises(ValueError):
        check(free_bytes=result.minimum_free_bytes-1)


@pytest.mark.parametrize("changes", [
    {"source_bytes":0}, {"source_bytes":p.MAX_SOURCE_BYTES+1},
    {"source_bytes":True}, {"duration_seconds":1800.01},
    {"duration_seconds":float("nan")}, {"duration_seconds":float("inf")},
    {"duration_seconds":False}, {"fps":0}, {"fps":60.1},
    {"fps":float("nan")}, {"width":1921}, {"width":1920,"height":1081},
    {"height":0}, {"width":True}, {"codec":"vp9"}, {"container":"matroska"},
    {"free_bytes":False}, {"free_bytes":-1},
])
def test_reject_invalid_resource_metadata(changes):
    with pytest.raises(ValueError):
        check(**changes)


def test_portrait_hevc_and_small_file():
    result = check(width=1080,height=1920,codec="hevc",source_bytes=1)
    assert result.additional_bytes == 2+p.ANALYSIS_BUDGET+p.MAX_OUTPUT_BYTES
