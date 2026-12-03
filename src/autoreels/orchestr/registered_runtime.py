"""Narrow trusted POSIX synthetic runtime identity.

Reject ambient render overrides rather than silently using them. Bind binary
bytes and the regular/bold fontconfig selections. This is not a full OS,
shared-library or production font-fallback fingerprint.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

from autoreels.core.config import load_render_config,load_subtitles_config


def _identity(path):
    p=Path(path).resolve(strict=True)
    if not p.is_file():
        raise ValueError("runtime file unavailable")
    before=p.stat()
    h=hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda:f.read(1024*1024),b""):
            h.update(chunk)
    after=p.stat()
    if (before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns)!=(after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns):
        raise ValueError("runtime file changed")
    return (str(p),h.hexdigest())


def snapshot(root):
    if any(k.startswith("RENDER_") or k in ("FFMPEG_BINARY","FFPROBE_BINARY",
            "FONTCONFIG_FILE","FONTCONFIG_PATH","LD_PRELOAD","DYLD_INSERT_LIBRARIES")
           for k in os.environ):
        raise ValueError("ambient renderer overrides forbidden")
    render=load_render_config(root/"config/render.yaml")
    subs=load_subtitles_config(root/"config/subtitles.yaml")
    if render.music.enabled or subs.font_metrics:
        raise ValueError("synthetic runtime requires no implicit music or font metrics")
    tools={}
    for key,name in (("ffmpeg",render.ffmpeg),("ffprobe","ffprobe"),("fc-match","fc-match")):
        path=shutil.which(name)
        if not path:
            raise ValueError("synthetic runtime tool unavailable")
        tools[key]=_identity(path)
    fonts=[]
    for weight in ("regular","bold"):
        result=subprocess.run([tools["fc-match"][0],"-f","%{file}\\n",subs.font+":weight="+weight],
            check=True,capture_output=True,text=True,timeout=5)
        path=result.stdout.strip()
        if not path or "\n" in path:
            raise ValueError("synthetic font unavailable")
        fonts.append(_identity(path))
    data={"tools":tools,"fonts":fonts}
    digest=hashlib.sha256(json.dumps(data,sort_keys=True,separators=(",",":")).encode()).hexdigest()
    return digest,tools["ffmpeg"][0],tools["ffprobe"][0]


def plain_subtitle(value):
    return not any(c in value for c in "{}\\")
