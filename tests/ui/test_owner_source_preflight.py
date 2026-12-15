import json
from types import SimpleNamespace
import pytest
from autoreels.orchestr import owner_source_preflight as p
from autoreels.orchestr import owner_resource_policy as policy


def receipt():
    return SimpleNamespace(width=1920,height=1080,codec="h264",duration_s=60.,
        binding=SimpleNamespace(intent=SimpleNamespace(source_size=1024)))


def metadata():
    return {"streams":[{"codec_type":"video","codec_name":"h264","width":1920,
        "height":1080,"avg_frame_rate":"30000/1001","r_frame_rate":"30/1",
        "disposition":{"attached_pic":0}},{"codec_type":"audio","codec_name":"aac"}],
        "format":{"format_name":"mov,mp4,m4a,3gp,3g2,mj2","duration":"60.0"}}


def run(data):
    return p.inspect_metadata(json.dumps(data).encode(), receipt(), 8*policy.GIB)


def test_metadata_valid():
    fps,budget=run(metadata())
    assert fps==30
    assert budget.minimum_free_bytes>budget.additional_bytes


@pytest.mark.parametrize("rate",["0/0","0/1","61/1","1/0","1e2/1","-1/1",60])
def test_bad_rate(rate):
    data=metadata()
    data["streams"][0]["r_frame_rate"]=rate
    with pytest.raises(ValueError):
        run(data)


@pytest.mark.parametrize("field,value",[("width",1280),("codec_name","hevc"),
    ("disposition",{"attached_pic":1}),("avg_frame_rate","120/1")])
def test_bad_video(field,value):
    data=metadata()
    data["streams"][0][field]=value
    with pytest.raises(ValueError):
        run(data)


def test_extra_stream_and_no_audio():
    for streams in ([{"codec_type":"subtitle"}], []):
        data=metadata()
        data["streams"]=data["streams"][:1]+streams
        with pytest.raises(ValueError):
            run(data)


def test_audio_codec_and_container():
    data=metadata()
    data["streams"][1]["codec_name"]="opus"
    with pytest.raises(ValueError):
        run(data)
    data=metadata()
    data["format"]["format_name"]="matroska"
    with pytest.raises(ValueError):
        run(data)


def test_disabled_preflight_does_not_read():
    with pytest.raises(ValueError,match="disabled"):
        p.inspect_source(None,source_id="x",source_sha256="y")
