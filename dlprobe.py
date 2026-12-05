"""Spike (VAQTINCHALIK — test tugagach butun fayl o'chiriladi).

Savol: Render (AWS) IP'sidan YouTube videosini yt-dlp bilan yuklab bo'ladimi?
Javob «ha» bo'lsa «havoladan video» funksiyasi loyihalanadi; «yo'q» bo'lsa
funksiya Render Free'da umuman yurishmaydi.
"""
import asyncio
import shutil
import sys
import tempfile
import time
from pathlib import Path

MAX_MB = 45


def env_info():
    from importlib.metadata import version
    try:
        v = version("yt_dlp")
    except Exception:
        v = None
    return {"yt_dlp": v, "node": shutil.which("node"), "ffmpeg": shutil.which("ffmpeg")}


def _tail(raw, n=900):
    return (raw or b"").decode("utf-8", "replace")[-n:]


async def probe(url, timeout=180):
    outdir = Path(tempfile.mkdtemp(prefix="dlprobe_"))
    args = [sys.executable, "-m", "yt_dlp", "--no-playlist",
            "--max-filesize", "%dM" % MAX_MB,
            # avval bitta faylli (muxed) mp4 — ffmpeg'siz ham ishlaydi;
            # bo'lmasa 144p DASH jufti (ffmpeg kerak — Render'da yo'q bo'lishi mumkin).
            "-f", "b[ext=mp4]/160+251/b",
            "-o", str(outdir / "v.%(ext)s")]
    if shutil.which("node"):
        args += ["--js-runtimes", "node"]
    args.append(url)
    t0 = time.time()
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        out, _ = await proc.communicate()
        return {"ok": False, "elapsed": time.time() - t0, "size": 0,
                "file": None, "log": "TIMEOUT\n" + _tail(out)}
    files = [p for p in outdir.glob("v.*") if p.stat().st_size > 10_000]
    video = max(files, key=lambda p: p.stat().st_size) if files else None
    return {"ok": proc.returncode == 0 and video is not None,
            "elapsed": time.time() - t0,
            "size": video.stat().st_size if video else 0,
            "file": str(video) if video else None,
            "log": _tail(out)}


def cleanup(result):
    if result.get("file"):
        shutil.rmtree(Path(result["file"]).parent, ignore_errors=True)
