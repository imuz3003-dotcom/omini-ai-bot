"""YouTube havoladan video yuklab olish (yt-dlp subprocess'ini boshqaradi).

Alohida modul: sof mantiq (URL tasnifi, qator qurish, xato tasnifi) Telegram
va subprocess'siz test qilinadi; bu yerda faqqat ishni bajarib beradi.
"""
import asyncio
import shutil
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path
from importlib.metadata import version as _pkg_version

MAX_MB = 45

_YT_HOSTS = {"youtube.com", "youtu.be", "m.youtube.com", "www.youtube.com", "www.youtu.be"}
_IG_HOSTS = {"instagram.com", "www.instagram.com"}
_TT_HOSTS = {"tiktok.com", "www.tiktok.com", "vm.tiktok.com", "vt.tiktok.com"}


def video_id(url: str):
    """YouTube/Instagram/TikTok video havolasidan ID/shortcode oladi; boshqasi — None."""
    try:
        parts = urllib.parse.urlsplit((url or "").strip())
    except ValueError:
        return None
    if parts.scheme not in ("http", "https"):
        return None
    host = parts.netloc.lower().split(":")[0]
    seg = [s for s in parts.path.split("/") if s]
    if host in _IG_HOSTS:
        if len(seg) >= 2 and seg[0] in ("reel", "p", "tv"):
            return seg[1]
        return None
    if host in _TT_HOSTS:
        if host.split(".")[0] in ("vm", "vt"):
            return seg[0] if len(seg) == 1 else None
        if len(seg) >= 3 and seg[0].startswith("@") and seg[1] == "video":
            return seg[2]
        return None
    if host not in _YT_HOSTS:
        return None
    if host.endswith("youtu.be"):
        return seg[0] if seg else None
    qs = urllib.parse.parse_qs(parts.query)
    if "v" in qs and qs["v"][0]:
        return qs["v"][0]
    if len(seg) >= 2 and seg[0] in ("shorts", "embed", "live"):
        return seg[1]
    return None


def build_args(url: str, outdir: str, node):
    """yt-dlp qator argumentlari. `node` — node.js yo'li yoki None."""
    args = [sys.executable, "-m", "yt_dlp", "--no-playlist",
            "--max-filesize", "%dM" % MAX_MB,
            "-f", "b[ext=mp4]/160+251/b",
            "--remux-video", "mp4",
            "-o", str(Path(outdir) / "%(title)s [%(id)s].%(ext)s")]
    if node:
        args += ["--js-runtimes", "node"]
    args.append(url)
    return args


FAILURE_MESSAGES = {
    "too_large": "❌ Bu video juda katta — 45 MB chegaradan oshadi "
                 "(Telegram bot upload limiti).",
    "blocked": "⚠ YouTube bizning server IP'mizni robot deb belgiladi. "
               "Birozdan keyin qayta urinib ko'ring.",
    "unavailable": "❌ Video mavjud emas — o'chirilgan yoki maxfiy.",
    "timeout": "⏱ Yuklash juda uzoq davom etdi, bekor qilindi. "
               "Qisqa video bilan urinib ko'ring.",
    "generic": "❌ Yuklab bo'lmadi. Havolani tekshirib, qayta urinib ko'ring.",
}

_MARKERS = (
    ("timeout", None),
    ("too_large", ("larger than max-filesize", "requested format is not available")),
    ("blocked", ("sign in to confirm", "not a bot", "captcha")),
    ("unavailable", ("video unavailable", "has been removed", "private video",
                     "login required", "page isn't available")),
)


def classify_failure(log, timed_out):
    if timed_out:
        return "timeout"
    low = (log or "").lower()
    for kind, markers in _MARKERS:
        if markers and any(m in low for m in markers):
            return kind
    return "generic"


def env_info():
    try:
        v = _pkg_version("yt_dlp")
    except Exception:
        v = None
    return {"yt_dlp": v, "node": shutil.which("node"), "ffmpeg": shutil.which("ffmpeg")}


def _tail(raw, n=1200):
    return (raw or b"").decode("utf-8", "replace")[-n:]


async def download(url, timeout=180):
    """Videoni vaqtinchalik papkaga yuklaydi. Natija:
    {ok, file, size, elapsed, error(None|kalit), log}."""
    outdir = Path(tempfile.mkdtemp(prefix="videodl_"))
    info = env_info()
    args = build_args(url, str(outdir), info["node"])
    t0 = time.time()
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    timed_out = False
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        out, _ = await proc.communicate()
        timed_out = True
    files = [p for p in outdir.glob("*.mp4") if p.stat().st_size > 10_000]
    video = max(files, key=lambda p: p.stat().st_size) if files else None
    ok = (not timed_out) and proc.returncode == 0 and video is not None
    return {"ok": ok,
            "file": str(video) if video else None,
            "size": video.stat().st_size if video else 0,
            "elapsed": time.time() - t0,
            "error": None if ok else classify_failure(_tail(out), timed_out),
            "log": _tail(out)}


def cleanup(result):
    if result.get("file"):
        shutil.rmtree(Path(result["file"]).parent, ignore_errors=True)
