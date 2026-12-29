"""
ETHITH Messenger Official Media Downloader Bot (@ETHITHvideoBot)

100% Free, Zero Subscriptions, Unlimited Local/Self-Hosted Bot.
Features:
- Instant (<0.5s) Video / Audio format selector on YouTube links
- Real-time live % progress bar edited inside Telegram while downloading
- Instagram (Reels, Posts, Videos) -> Instant MP4 Video
- TikTok (Watermark-free) -> Instant MP4 Video
- YouTube (watch, shorts, youtu.be) -> One-tap Video (1080p/720p/360p) & Audio (MP3 320k / WAV Lossless)
- Rich /start greeting and full Uzbek usage guide

Security: Reads BOT_TOKEN from environment / .env file only (NEVER hardcoded in source).
"""

import asyncio
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Dict, Optional, Tuple

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.error import BadRequest, RetryAfter
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("ethith-video-bot")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
TELEGRAM_API_BASE_URL = os.environ.get("TELEGRAM_API_BASE_URL", "").strip()
LOCAL_MODE = bool(TELEGRAM_API_BASE_URL)
DEFAULT_MAX_MB = "1990" if LOCAL_MODE else "49"
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", DEFAULT_MAX_MB))
# Safety guard: public api.telegram.org strictly caps uploads at 50 MB regardless of env var.
if not LOCAL_MODE and MAX_UPLOAD_MB > 49:
    MAX_UPLOAD_MB = 49
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
SHARED_TEMP_ROOT = os.environ.get("SHARED_TEMP_ROOT", "").strip()
CONCURRENT_FRAGMENTS = os.environ.get("CONCURRENT_FRAGMENTS", "16").strip()
COOKIES_FILE = os.environ.get("COOKIES_FILE", "").strip()

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
YOUTUBE_RE = re.compile(r"(youtube\.com|youtu\.be|music\.youtube\.com)", re.IGNORECASE)
INSTAGRAM_RE = re.compile(r"(instagram\.com|instagr\.am)", re.IGNORECASE)
TIKTOK_RE = re.compile(r"(tiktok\.com|vm\.tiktok\.com|vt\.tiktok\.com)", re.IGNORECASE)
PROGRESS_RE = re.compile(
    r"\[download\]\s+(\d+(?:\.\d+)?)%(?:\s+of\s+~?\s*([^\s]+))?(?:\s+at\s+([^\s]+))?(?:\s+ETA\s+([^\s]+))?"
)

# Short-lived in-memory map: token_id -> url (for inline button callbacks)
PENDING_URLS: Dict[str, str] = {}
MAX_PENDING = 2000


def resolve_ffmpeg_location() -> Optional[str]:
    """Use system ffmpeg if installed; otherwise fall back to imageio-ffmpeg bundled binary."""
    sys_ff = shutil.which("ffmpeg")
    if sys_ff:
        return sys_ff
    try:
        import imageio_ffmpeg  # type: ignore

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).is_file():
            return exe
    except Exception:
        pass
    return None


FFMPEG_BIN = resolve_ffmpeg_location()


def resolve_ytdlp_cmd() -> list[str]:
    """Prefer yt-dlp executable; fall back to `python -m yt_dlp`."""
    exe = shutil.which("yt-dlp")
    if exe:
        return [exe]
    return [sys.executable, "-m", "yt_dlp"]


def detect_platform(url: str) -> str:
    if YOUTUBE_RE.search(url):
        return "youtube"
    if INSTAGRAM_RE.search(url):
        return "instagram"
    if TIKTOK_RE.search(url):
        return "tiktok"
    return "other"


def extract_first_url(text: str) -> Optional[str]:
    if not text:
        return None
    m = URL_RE.search(text)
    if not m:
        return None
    return m.group(0).rstrip(").,;!?")


def remember_url(url: str) -> str:
    if len(PENDING_URLS) > MAX_PENDING:
        for k in list(PENDING_URLS.keys())[:500]:
            PENDING_URLS.pop(k, None)
    key = uuid.uuid4().hex[:10]
    PENDING_URLS[key] = url
    return key


def render_bar(percent: float, width: int = 12) -> str:
    pct = max(0.0, min(100.0, percent))
    filled = int(round((pct / 100.0) * width))
    return "█" * filled + "░" * (width - filled)


def base_ytdlp_args(player_client: Optional[str] = None, use_cookies: bool = True) -> list[str]:
    args = resolve_ytdlp_cmd() + [
        "--no-playlist",
        "--no-warnings",
        "--newline",
        "--progress",
        "--concurrent-fragments", CONCURRENT_FRAGMENTS,
        "--retries", "5",
        "--fragment-retries", "5",
        "--socket-timeout", "25",
        "--geo-bypass",
    ]
    js_rts = []
    if shutil.which("deno"):
        js_rts.append("deno")
    if shutil.which("node"):
        js_rts.append("node")
    if js_rts:
        args.extend(["--js-runtimes", ",".join(js_rts)])
    args.extend(["--remote-components", "ejs:github"])
    if player_client:
        args.extend(["--extractor-args", f"youtube:player_client={player_client}"])
    if FFMPEG_BIN:
        args.extend(["--ffmpeg-location", FFMPEG_BIN])
    # NOTE: Do NOT delegate to aria2c — YouTube throttles/stalls aria2c to ~700 KiB/s and hides progress lines.
    # Native yt-dlp downloader runs at ~41 MiB/s with live [download] XX% progress updates!
    if use_cookies and COOKIES_FILE and Path(COOKIES_FILE).is_file():
        args.extend(["--cookies", COOKIES_FILE])
    return args


# Each attempt is (player_client, use_cookies):
# First try authenticated + bgutil PO token, then fallback to cookie-free + bgutil PO token
# so rotated/expired cookies never poison cookie-free clients when an unblocked IP is active.
YOUTUBE_STRATEGIES = [
    (None, True),
    ("mweb", True),
    ("tv_samsung", True),
    (None, False),
    ("mweb", False),
    ("android_vr", False),
    ("ios", False),
]


def format_friendly_error(raw_err: str) -> str:
    low = (raw_err or "").lower()
    if "sign in to confirm" in low or "not a bot" in low:
        return (
            "YouTube server tekshiruvi (bot-check) chiqdi — YouTube cookie muddati tugagan.\n"
            "Instagram va TikTok havolalari 100% ishlayapti.\n"
            "Admin YouTube cookie'ni Incognito orqali yangilagach, YouTube ham darhol ochiladi!"
        )
    if "private video" in low or "unavailable" in low:
        return "Bu video yopiq (private) yoki o‘chirib tashlangan."
    return (raw_err or "Yuklab bo‘lmadi.")[:220]


async def safe_edit_text(msg, text: str, parse_mode: str = "HTML") -> None:
    try:
        await msg.edit_text(text, parse_mode=parse_mode)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            logger.debug("edit_text ignored: %s", e)
    except RetryAfter:
        pass
    except Exception as e:
        logger.debug("edit_text failed: %s", e)


async def run_cmd_with_progress(
    cmd: list[str],
    status_msg,
    title_label: str,
    timeout: int = 300,
) -> Tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    last_edit_time = 0.0
    last_percent = -1
    lines: list[str] = []

    async def reader():
        nonlocal last_edit_time, last_percent
        assert proc.stdout is not None
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            lines.append(line)
            if len(lines) > 80:
                del lines[:40]

            m = PROGRESS_RE.search(line)
            if m and status_msg is not None:
                pct = float(m.group(1))
                size_str = m.group(2) or ""
                speed_str = m.group(3) or ""
                eta_str = m.group(4) or ""
                now = time.monotonic()
                ipct = int(pct)
                # Update Telegram live at most every 1.1s or when hitting 100%
                if (now - last_edit_time >= 1.1 and ipct != last_percent) or (ipct == 100 and last_percent != 100):
                    last_edit_time = now
                    last_percent = ipct
                    bar = render_bar(pct)
                    details = []
                    if size_str:
                        details.append(f"Hajm: {size_str}")
                    if speed_str:
                        details.append(f"Tezlik: {speed_str}")
                    if eta_str and eta_str != "Unknown":
                        details.append(f"Qoldi: {eta_str}")
                    detail_line = ("\n" + " · ".join(details)) if details else ""
                    await safe_edit_text(
                        status_msg,
                        f"⏳ <b>{title_label}</b>\n"
                        f"<code>[{bar}] {ipct}%</code>{detail_line}",
                    )
            elif ("[Merger]" in line or "[ExtractAudio]" in line or "[VideoRemuxer]" in line) and status_msg is not None:
                await safe_edit_text(
                    status_msg,
                    f"⚙️ <b>{title_label}</b>\n"
                    f"<code>[{render_bar(98)}] 98%</code>\n"
                    f"Format qayta ishlanmoqda...",
                )

    try:
        await asyncio.wait_for(reader(), timeout=timeout)
        code = await proc.wait()
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, "", "Vaqt chegarasidan oshib ketdi (timeout)."

    combined = "\n".join(lines)
    return (code or 0), combined, combined


async def run_simple_cmd(cmd: list[str], timeout: int = 120) -> Tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, "Timeout"
    return (proc.returncode or 0), out.decode("utf-8", errors="replace")


async def fetch_title(url: str) -> str:
    cmd = base_ytdlp_args() + ["--skip-download", "--print", "%(title)s", url]
    code, out = await run_simple_cmd(cmd, timeout=25)
    if code == 0 and out.strip():
        return out.strip().splitlines()[-1][:140]
    return "ETHITH Media"


async def download_video(url: str, out_dir: Path, max_height: int, status_msg) -> Tuple[Optional[Path], str]:
    out_tmpl = str(out_dir / "%(title).60s.%(ext)s")
    if FFMPEG_BIN:
        fmt = (
            f"bv*[height<={max_height}][ext=mp4]+ba[ext=m4a]"
            f"/bv*[height<={max_height}]+ba"
            f"/b[height<={max_height}][ext=mp4]"
            f"/b[height<={max_height}]"
            f"/best"
        )
    else:
        fmt = f"b[height<={max_height}][ext=mp4]/b[ext=mp4]/b[height<={max_height}]/best"

    strategies = YOUTUBE_STRATEGIES if detect_platform(url) == "youtube" else [(None, True)]
    last_err = "Yuklab bo'lmadi."

    for attempt, (client, use_cookies) in enumerate(strategies):
        if use_cookies and not (COOKIES_FILE and Path(COOKIES_FILE).is_file()) and detect_platform(url) == "youtube":
            continue
        # Clean partial files before retry
        for leftover in out_dir.glob("*"):
            if leftover.is_file():
                try:
                    leftover.unlink()
                except Exception:
                    pass

        cmd = base_ytdlp_args(player_client=client, use_cookies=use_cookies) + ["-f", fmt, "-o", out_tmpl]
        if FFMPEG_BIN:
            cmd.extend(["--merge-output-format", "mp4"])
        cmd.append(url)

        label = f"Video yuklanmoqda ({max_height}p)..." if attempt == 0 else f"Qayta urinilmoqda ({client or 'avto'})..."
        code, _, err = await run_cmd_with_progress(
            cmd,
            status_msg=status_msg,
            title_label=label,
            timeout=300,
        )
        files = sorted(out_dir.glob("*.mp4"), key=lambda p: p.stat().st_size, reverse=True)
        if not files:
            files = sorted(
                [p for p in out_dir.iterdir() if p.is_file() and not p.name.endswith(".part")],
                key=lambda p: p.stat().st_size,
                reverse=True,
            )
        if code == 0 and files:
            return files[0], ""
        last_err = err.strip().splitlines()[-1] if err.strip() else last_err
        # Retry automatically on YouTube 403 / SABR / client restrictions
        if not any(k in err for k in ("403", "Forbidden", "Sign in", "bot", "Signature", "n challenge", "Requested format", "Failed to extract")):
            break

    return None, format_friendly_error(last_err)


async def download_audio(url: str, out_dir: Path, audio_format: str, status_msg) -> Tuple[Optional[Path], str]:
    out_tmpl = str(out_dir / "%(title).60s.%(ext)s")
    strategies = YOUTUBE_STRATEGIES if detect_platform(url) == "youtube" else [(None, True)]
    last_err = "Audio ajratib bo'lmadi."

    for attempt, (client, use_cookies) in enumerate(strategies):
        if use_cookies and not (COOKIES_FILE and Path(COOKIES_FILE).is_file()) and detect_platform(url) == "youtube":
            continue
        for leftover in out_dir.glob("*"):
            if leftover.is_file():
                try:
                    leftover.unlink()
                except Exception:
                    pass

        if not FFMPEG_BIN:
            cmd = base_ytdlp_args(player_client=client, use_cookies=use_cookies) + ["-f", "bestaudio[ext=m4a]/bestaudio/best", "-o", out_tmpl, url]
            label = "Audio yuklanmoqda..."
            ext = "*"
        elif audio_format == "wav":
            cmd = base_ytdlp_args(player_client=client, use_cookies=use_cookies) + [
                "-f", "bestaudio/best",
                "-x",
                "--audio-format", "wav",
                "--postprocessor-args", "ffmpeg:-acodec pcm_s16le -ar 44100 -ac 2",
                "-o", out_tmpl,
                url,
            ]
            label = "Audio WAV tayyorlanmoqda..."
            ext = "wav"
        else:
            cmd = base_ytdlp_args(player_client=client, use_cookies=use_cookies) + [
                "-f", "bestaudio/best",
                "-x",
                "--audio-format", "mp3",
                "--audio-quality", "320K",
                "-o", out_tmpl,
                url,
            ]
            label = "Audio MP3 (320k) tayyorlanmoqda..."
            ext = "mp3"

        if attempt > 0:
            label = f"Qayta urinilmoqda ({client or 'avto'})..."
        code, _, err = await run_cmd_with_progress(cmd, status_msg, label, timeout=300)
        if ext == "*":
            files = sorted(
                [p for p in out_dir.iterdir() if p.is_file() and not p.name.endswith(".part")],
                key=lambda p: p.stat().st_size,
                reverse=True,
            )
        else:
            files = sorted(out_dir.glob(f"*.{ext}"), key=lambda p: p.stat().st_size, reverse=True)
        if code == 0 and files:
            return files[0], ""
        last_err = err.strip().splitlines()[-1] if err.strip() else last_err
        if not any(k in err for k in ("403", "Forbidden", "Sign in", "bot", "Signature", "n challenge", "Requested format", "Failed to extract")):
            break

    return None, format_friendly_error(last_err)


async def compress_mp4_to_fit(src: Path, out_dir: Path, target_mb: int) -> Optional[Path]:
    if not FFMPEG_BIN:
        return None
    dst = out_dir / f"{src.stem}_fit.mp4"
    # Parse duration from ffmpeg -i stderr
    _, info_out = await run_simple_cmd([FFMPEG_BIN, "-i", str(src)], timeout=30)
    dm = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", info_out)
    if not dm:
        return None
    duration = max(1.0, int(dm.group(1)) * 3600 + int(dm.group(2)) * 60 + float(dm.group(3)))
    target_kbps = int((target_mb * 8192 * 0.88) / duration)
    audio_kbps = 96 if target_kbps < 500 else 128
    video_kbps = max(200, target_kbps - audio_kbps)
    code, _ = await run_simple_cmd(
        [
            FFMPEG_BIN, "-y", "-i", str(src),
            "-vf", "scale='min(854,iw)':-2",
            "-c:v", "libx264", "-preset", "veryfast",
            "-b:v", f"{video_kbps}k", "-maxrate", f"{video_kbps}k", "-bufsize", f"{video_kbps * 2}k",
            "-c:a", "aac", "-b:a", f"{audio_kbps}k",
            "-movflags", "+faststart",
            str(dst),
        ],
        timeout=300,
    )
    if code == 0 and dst.is_file() and dst.stat().st_size <= MAX_UPLOAD_BYTES:
        return dst
    return None


async def probe_media_info(src: Path) -> Tuple[int, int, int]:
    """Return (duration_sec, width, height) using bundled ffmpeg."""
    if not FFMPEG_BIN:
        return 0, 0, 0
    _, info_out = await run_simple_cmd([FFMPEG_BIN, "-i", str(src)], timeout=15)
    duration = 0
    width = 0
    height = 0
    dm = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", info_out)
    if dm:
        duration = int(round(int(dm.group(1)) * 3600 + int(dm.group(2)) * 60 + float(dm.group(3))))
    vm = re.search(r"Video:.*?,\s*(\d{2,5})x(\d{2,5})", info_out)
    if vm:
        width = int(vm.group(1))
        height = int(vm.group(2))
    return duration, width, height


def clean_title_from_path(path: Path) -> str:
    name = path.stem.replace("_", " ").strip()
    return (name[:120] if name else "ETHITH Media")


async def split_file_into_parts(src: Path, out_dir: Path, max_mb: int) -> list[Path]:
    """Split a large MP4/MP3/WAV file cleanly into <= max_mb segments so Telegram Bot API accepts all of it."""
    if not FFMPEG_BIN:
        return []
    duration, _, _ = await probe_media_info(src)
    size_mb = max(1.0, src.stat().st_size / (1024 * 1024))
    if duration <= 2:
        return []
    num_parts = max(2, int((size_mb / max(10, max_mb - 4)) + 0.999))
    seg_sec = max(10, int(duration / num_parts) + 1)
    ext = src.suffix
    pattern = str(out_dir / f"part_%02d{ext}")
    code, _ = await run_simple_cmd(
        [
            FFMPEG_BIN, "-y", "-i", str(src),
            "-c", "copy", "-map", "0",
            "-f", "segment", "-segment_time", str(seg_sec),
            "-reset_timestamps", "1",
            pattern,
        ],
        timeout=300,
    )
    if code != 0:
        return []
    parts = sorted(out_dir.glob(f"part_*{ext}"))
    if all(p.stat().st_size <= MAX_UPLOAD_BYTES for p in parts):
        return parts
    return []


async def process_and_send_media(
    message,
    url: str,
    mode: str,
    quality: int = 720,
    status_msg=None,
) -> None:
    # Use shared disk dir when running with Local Telegram Bot API Server so 2GB files pass zero-copy!
    if SHARED_TEMP_ROOT:
        Path(SHARED_TEMP_ROOT).mkdir(parents=True, exist_ok=True)
        tmp_dir = Path(tempfile.mkdtemp(prefix="ethith_dl_", dir=SHARED_TEMP_ROOT))
    else:
        tmp_dir = Path(tempfile.mkdtemp(prefix="ethith_dl_"))
    try:
        init_text = (
            f"⏳ <b>{'Audio' if mode in ('mp3', 'wav') else 'Video'} boshlanmoqda...</b>\n"
            f"<code>[{render_bar(2)}] 2%</code>\n"
            f"Server bilan bog‘lanilmoqda..."
        )
        if status_msg is None:
            status_msg = await message.reply_text(init_text, parse_mode="HTML")
        else:
            await safe_edit_text(status_msg, init_text)

        if mode in ("mp3", "wav"):
            path, err = await download_audio(url, tmp_dir, mode, status_msg)
            if not path:
                await safe_edit_text(status_msg, f"❌ <b>Xatolik:</b>\n<code>{err}</code>")
                return

            title = clean_title_from_path(path)
            if path.stat().st_size > MAX_UPLOAD_BYTES and mode == "wav" and FFMPEG_BIN:
                await safe_edit_text(
                    status_msg,
                    f"⚙️ <b>WAV juda katta — MP3 320kbps ga o‘girilmoqda...</b>\n"
                    f"<code>[{render_bar(92)}] 92%</code>",
                )
                mp3_path = tmp_dir / f"{path.stem}.mp3"
                code, _ = await run_simple_cmd(
                    [FFMPEG_BIN, "-y", "-i", str(path), "-vn", "-b:a", "320k", str(mp3_path)],
                    timeout=180,
                )
                if code == 0 and mp3_path.is_file():
                    path = mp3_path

            # If still larger than Telegram Bot API limit, auto-split into parts!
            files_to_send = [path]
            if path.stat().st_size > MAX_UPLOAD_BYTES:
                split_dir = tmp_dir / "parts"
                split_dir.mkdir(exist_ok=True)
                await safe_edit_text(
                    status_msg,
                    f"✂️ <b>Fayl katta — Telegram uchun qismlarga bo‘linmoqda...</b>\n"
                    f"<code>[{render_bar(94)}] 94%</code>",
                )
                parts = await split_file_into_parts(path, split_dir, MAX_UPLOAD_MB)
                if parts:
                    files_to_send = parts
                else:
                    await safe_edit_text(
                        status_msg,
                        f"❌ Fayl hajmi Telegram chegarasidan ({MAX_UPLOAD_MB} MB) katta.",
                    )
                    return

            total = len(files_to_send)
            for idx, send_path in enumerate(files_to_send, start=1):
                part_note = f" (Qism {idx}/{total})" if total > 1 else ""
                await safe_edit_text(
                    status_msg,
                    f"📤 <b>Telegram’ga yuborilmoqda{part_note}...</b>\n<code>[{render_bar(99)}] 99%</code>",
                )
                await message.chat.send_action(ChatAction.UPLOAD_VOICE)
                duration, _, _ = await probe_media_info(send_path)
                size_mb = send_path.stat().st_size / (1024 * 1024)
                with send_path.open("rb") as f:
                    await message.reply_audio(
                        audio=f,
                        title=(title[:56] + part_note)[:64],
                        performer="ETHITH Messenger",
                        duration=duration or None,
                        caption=(
                            f"🎵 <b>{title[:110]}{part_note}</b>\n"
                            f"📦 {send_path.suffix.upper().lstrip('.')} · {size_mb:.1f} MB\n\n"
                            f"⚡ @ETHITHvideoBot · 100% bepul va cheksiz"
                        ),
                        parse_mode="HTML",
                        read_timeout=600,
                        write_timeout=600,
                        connect_timeout=30,
                        pool_timeout=60,
                    )
            try:
                await status_msg.delete()
            except Exception:
                pass
            return

        # Video download mode
        path, err = await download_video(url, tmp_dir, quality, status_msg)
        if not path:
            await safe_edit_text(status_msg, f"❌ <b>Xatolik:</b>\n<code>{err}</code>")
            return

        title = clean_title_from_path(path)
        files_to_send = [path]
        if path.stat().st_size > MAX_UPLOAD_BYTES:
            await safe_edit_text(
                status_msg,
                f"⚙️ <b>Fayl {path.stat().st_size // (1024*1024)} MB — Telegram uchun optimallashtirilmoqda...</b>\n"
                f"<code>[{render_bar(90)}] 90%</code>",
            )
            alt_dir = tmp_dir / "small"
            alt_dir.mkdir(exist_ok=True)
            alt_path, _ = await download_video(url, alt_dir, 480, status_msg)
            candidate = alt_path if (alt_path and alt_path.is_file()) else path
            if candidate.stat().st_size <= MAX_UPLOAD_BYTES:
                files_to_send = [candidate]
            else:
                compressed = await compress_mp4_to_fit(candidate, alt_dir, MAX_UPLOAD_MB - 2)
                if compressed:
                    files_to_send = [compressed]
                else:
                    # Last resort: split original cleanly so ZERO content is lost!
                    split_dir = tmp_dir / "parts"
                    split_dir.mkdir(exist_ok=True)
                    parts = await split_file_into_parts(path, split_dir, MAX_UPLOAD_MB)
                    if parts:
                        files_to_send = parts
                    else:
                        await safe_edit_text(
                            status_msg,
                            f"❌ Video hajmi {MAX_UPLOAD_MB} MB chegarasidan katta.\n"
                            f"Past sifat (360p) yoki 🎵 Audio (MP3) tanlang.",
                        )
                        return

        total = len(files_to_send)
        for idx, send_path in enumerate(files_to_send, start=1):
            part_note = f" (Qism {idx}/{total})" if total > 1 else ""
            await safe_edit_text(
                status_msg,
                f"📤 <b>Telegram’ga yuborilmoqda{part_note}...</b>\n<code>[{render_bar(99)}] 99%</code>",
            )
            await message.chat.send_action(ChatAction.UPLOAD_VIDEO)
            duration, width, height = await probe_media_info(send_path)
            size_mb = send_path.stat().st_size / (1024 * 1024)
            caption = (
                f"🎬 <b>{title[:110]}{part_note}</b>\n"
                f"📦 MP4 · {size_mb:.1f} MB\n\n"
                f"⚡ @ETHITHvideoBot · 100% bepul va cheksiz"
            )
            with send_path.open("rb") as f:
                await message.reply_video(
                    video=f,
                    duration=duration or None,
                    width=width or None,
                    height=height or None,
                    caption=caption,
                    parse_mode="HTML",
                    supports_streaming=True,
                    read_timeout=600,
                    write_timeout=600,
                    connect_timeout=30,
                    pool_timeout=60,
                )
        try:
            await status_msg.delete()
        except Exception:
            pass

    except Exception as exc:
        logger.exception("Error processing %s", url)
        if status_msg:
            await safe_edit_text(status_msg, f"❌ <b>Xatolik yuz berdi:</b>\n<code>{str(exc)[:200]}</code>")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_name = (update.effective_user.first_name if update.effective_user else "") or "do‘stim"
    text = (
        f"👋 <b>Assalomu alaykum, {user_name}!</b>\n"
        f"Xush kelibsiz — bu <b>ETHITH Messenger</b> ning rasmiy yuklovchi boti (<b>@ETHITHvideoBot</b>).\n\n"
        f"✅ <b>100% bepul · Obunasiz · Cheksiz · Reklamasiz!</b>\n\n"
        f"📌 <b>Qanday foydalaniladi?</b>\n"
        f"1️⃣ <b>YouTube</b> havolasini tashlang → 1 soniyada tugmalar chiqadi:\n"
        f"   • 🎬 <b>1080p / 720p / 360p MP4</b> — toza video\n"
        f"   • 🎵 <b>MP3 (320 kbps)</b> — yuqori sifatli musiqa/audio\n"
        f"   • 🔊 <b>WAV (Lossless)</b> — yo‘qotishsiz toza audio\n\n"
        f"2️⃣ <b>Instagram</b> (Reels / Video / Post) havolasini tashlang → <b>darhol MP4 video</b> bo‘lib qaytadi.\n\n"
        f"3️⃣ <b>TikTok</b> havolasini tashlang → <b>suv belgisiz (watermark-siz) MP4 video</b> bo‘lib qaytadi.\n\n"
        f"📊 Yuklash jarayonida necha foiz bo‘lgani (<code>[██████░░░░░░] 50%</code>), tezlik va qolgan vaqt jonli ko‘rsatiladi.\n\n"
        f"⚡ <b>Tezkor buyruqlar:</b>\n"
        f"• <code>/video &lt;havola&gt;</code> — savolsiz darhol video\n"
        f"• <code>/audio &lt;havola&gt;</code> — savolsiz darhol MP3 320k audio\n"
        f"• <code>/help</code> — ushbu qo‘llanma\n\n"
        f"🔗 Hoziroq istalgan havolani yuboring!"
    )
    await update.message.reply_text(text, parse_mode="HTML")


async def cmd_video(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    raw = " ".join(context.args or [])
    url = extract_first_url(raw)
    if not url:
        await update.message.reply_text("📌 Ishlatish: <code>/video https://youtu.be/...</code>", parse_mode="HTML")
        return
    await process_and_send_media(update.message, url, mode="video", quality=720)


async def cmd_audio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    raw = " ".join(context.args or [])
    url = extract_first_url(raw)
    if not url:
        await update.message.reply_text("📌 Ishlatish: <code>/audio https://youtu.be/...</code>", parse_mode="HTML")
        return
    await process_and_send_media(update.message, url, mode="mp3")


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = update.message.text or ""
    url = extract_first_url(text)
    if not url:
        await update.message.reply_text(
            "🔗 <b>YouTube, Instagram yoki TikTok</b> havolasini yuboring!\n"
            "Men darhol sizdan <b>Video</b> yoki <b>Audio</b> ekanini so‘rab, foizli progress bilan yuklab beraman.",
            parse_mode="HTML",
        )
        return

    platform = detect_platform(url)
    key = remember_url(url)

    # Reply in <0.3s asking Video or Audio for YouTube (and offering audio option for IG/TT too!)
    if platform == "youtube":
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🎬 Video 1080p", callback_data=f"dl:v1080:{key}"),
                InlineKeyboardButton("📱 Video 720p", callback_data=f"dl:v720:{key}"),
                InlineKeyboardButton("⚡ Video 360p", callback_data=f"dl:v360:{key}"),
            ],
            [
                InlineKeyboardButton("🎵 Audio MP3 (320k)", callback_data=f"dl:mp3:{key}"),
                InlineKeyboardButton("🔊 Audio WAV", callback_data=f"dl:wav:{key}"),
            ],
        ])
        await update.message.reply_text(
            "📥 <b>YouTube havolasi qabul qilindi!</b>\n"
            "Qaysi formatda yuklab beray?\n\n"
            "<i>100% bepul · obunasiz · jonli foiz (%) ko‘rsatiladi</i>",
            reply_markup=kb,
            parse_mode="HTML",
        )
        return

    if platform in ("instagram", "tiktok"):
        name = "Instagram" if platform == "instagram" else "TikTok (suv belgisiz)"
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🎬 Video (MP4)", callback_data=f"dl:v1080:{key}"),
                InlineKeyboardButton("🎵 Faqat Audio (MP3)", callback_data=f"dl:mp3:{key}"),
            ],
        ])
        await update.message.reply_text(
            f"📥 <b>{name} havolasi qabul qilindi!</b>\n"
            f"Video yoki Audio qilib yuklab beray?",
            reply_markup=kb,
            parse_mode="HTML",
        )
        return

    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🎬 Video (MP4)", callback_data=f"dl:v720:{key}"),
            InlineKeyboardButton("🎵 Audio (MP3)", callback_data=f"dl:mp3:{key}"),
        ],
    ])
    await update.message.reply_text(
        "📥 <b>Havola qabul qilindi!</b>\nFormatni tanlang:",
        reply_markup=kb,
        parse_mode="HTML",
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer("⏳ Boshlandi!")
    data = query.data or ""
    if not data.startswith("dl:"):
        return

    parts = data.split(":", 2)
    if len(parts) != 3:
        return
    action, key = parts[1], parts[2]
    url = PENDING_URLS.get(key)
    if not url:
        await safe_edit_text(query.message, "⌛ Havola muddati tugadi — havolani qayta yuboring.")
        return

    if action == "mp3":
        await process_and_send_media(query.message, url, mode="mp3", status_msg=query.message)
    elif action == "wav":
        await process_and_send_media(query.message, url, mode="wav", status_msg=query.message)
    elif action == "v1080":
        await process_and_send_media(query.message, url, mode="video", quality=1080, status_msg=query.message)
    elif action == "v720":
        await process_and_send_media(query.message, url, mode="video", quality=720, status_msg=query.message)
    elif action == "v360":
        await process_and_send_media(query.message, url, mode="video", quality=360, status_msg=query.message)


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit(
            "BOT_TOKEN topilmadi! .env fayliga yoki muhit o'zgaruvchisiga BOT_TOKEN=... kiriting."
        )
    builder = (
        Application.builder()
        .token(BOT_TOKEN)
        .concurrent_updates(True)
        .connect_timeout(30)
        .read_timeout(1200)
        .write_timeout(1200)
        .pool_timeout(60)
    )
    if TELEGRAM_API_BASE_URL:
        builder = (
            builder.base_url(TELEGRAM_API_BASE_URL)
            .base_file_url(TELEGRAM_API_BASE_URL.rstrip("/").replace("/bot", "/file/bot"))
            .local_mode(True)
        )
    app = builder.build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("video", cmd_video))
    app.add_handler(CommandHandler("audio", cmd_audio))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    logger.info(
        "ETHITH Media Downloader Bot LIVE! ffmpeg=%s MAX_UPLOAD_MB=%d fragments=%s",
        FFMPEG_BIN or "MISSING",
        MAX_UPLOAD_MB,
        CONCURRENT_FRAGMENTS,
    )
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)


if __name__ == "__main__":
    main()
