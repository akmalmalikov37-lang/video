import os
import re
import json
import time
import uuid
import asyncio
import logging
import tempfile
import subprocess
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request, HTTPException
from groq import Groq

# ============================================================
# AI VIDEO EDITOR PRO — Telegram bot
# Environment variables:
# BOT_TOKEN, GROQ_API_KEY, WEBHOOK_URL, WEBHOOK_SECRET
# ============================================================

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("ai-video-editor")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip().rstrip("/")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
PORT = int(os.getenv("PORT", "10000"))
MAX_DOWNLOAD_MB = int(os.getenv("MAX_DOWNLOAD_MB", "20"))
MAX_OUTPUT_MB = int(os.getenv("MAX_OUTPUT_MB", "49"))
GROQ_MODEL = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "whisper-large-v3-turbo")

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is missing")
if not GROQ_API_KEY:
    raise RuntimeError("GROQ_API_KEY environment variable is missing")

groq_client = Groq(api_key=GROQ_API_KEY)
app = FastAPI(title="AI Video Editor Pro")

# In-memory preferences. On Render restart these reset.
USER_SETTINGS: dict[int, dict[str, Any]] = {}
ACTIVE_JOBS: dict[int, asyncio.Task] = {}

STYLES = {
    "cinematic": "cinematic film look, dramatic contrast, tasteful color grade",
    "tiktok": "fast social-media edit, vertical framing, energetic pacing",
    "reels": "Instagram Reels style, vertical, polished and engaging",
    "shorts": "YouTube Shorts style, vertical, punchy pacing",
    "youtube": "clean YouTube landscape edit, balanced color",
    "vlog": "bright natural vlog look, friendly and smooth",
    "travel": "travel film look, vivid but natural colors",
    "gaming": "gaming montage, energetic pacing, strong contrast",
    "football": "sports highlight style, energetic and punchy",
    "anime": "stylized vivid look, high contrast",
    "dark": "dark moody grade, deeper shadows",
    "bright": "bright airy look, lifted exposure",
    "vintage": "warm vintage film-inspired color",
    "retro": "retro nostalgic color grade",
    "wedding": "soft elegant wedding-film look",
    "beauty": "clean beauty look, soft contrast",
    "product": "sharp clean product showcase",
    "car": "automotive cinematic look, crisp details",
    "nature": "natural greens, balanced highlights",
    "food": "warm appetizing food-video look",
    "fitness": "energetic fitness edit, crisp contrast",
    "podcast": "clean talking-head edit, readable subtitles",
    "education": "clear educational video, readable subtitles",
    "news": "clean news-style edit, neutral colors",
    "horror": "dark suspenseful mood",
    "romantic": "soft warm romantic look",
    "luxury": "premium elegant look, controlled highlights",
    "minimal": "minimal clean edit, natural colors",
    "speed": "fast-paced edit, energetic speed",
    "slowmo": "smooth slow-motion feel where possible",
}

DEFAULT_SETTINGS = {
    "style": "cinematic",
    "format": "9:16",
    "quality": "1080p",
    "subs": True,
    "prompt": "",
}

def settings_for(chat_id: int) -> dict[str, Any]:
    if chat_id not in USER_SETTINGS:
        USER_SETTINGS[chat_id] = DEFAULT_SETTINGS.copy()
    return USER_SETTINGS[chat_id]

async def tg(method: str, data: dict | None = None, files: dict | None = None):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    timeout = httpx.Timeout(120.0, connect=20.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(url, data=data, files=files)
        response.raise_for_status()
        result = response.json()
        if not result.get("ok"):
            raise RuntimeError(result.get("description", "Telegram API error"))
        return result.get("result")

async def send_text(chat_id: int, text: str, reply_to: int | None = None):
    payload = {"chat_id": chat_id, "text": text}
    if reply_to:
        payload["reply_to_message_id"] = reply_to
    return await tg("sendMessage", payload)

async def send_video(chat_id: int, path: Path, caption: str):
    async with httpx.AsyncClient(timeout=httpx.Timeout(180.0, connect=20.0)) as client:
        with path.open("rb") as f:
            response = await client.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendVideo",
                data={"chat_id": str(chat_id), "caption": caption, "supports_streaming": "true"},
                files={"video": (path.name, f, "video/mp4")},
            )
        response.raise_for_status()
        result = response.json()
        if not result.get("ok"):
            raise RuntimeError(result.get("description", "Could not send output video"))
        return result.get("result")

async def download_telegram_file(file_id: str, destination: Path):
    file_info = await tg("getFile", {"file_id": file_id})
    file_path = file_info["file_path"]
    url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}"
    async with httpx.AsyncClient(timeout=httpx.Timeout(180.0, connect=20.0)) as client:
        async with client.stream("GET", url) as response:
            response.raise_for_status()
            size = 0
            with destination.open("wb") as out:
                async for chunk in response.aiter_bytes(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_DOWNLOAD_MB * 1024 * 1024:
                        raise ValueError(
                            f"Video is larger than {MAX_DOWNLOAD_MB} MB. "
                            "Send a smaller/compressed file."
                        )
                    out.write(chunk)

def run_cmd(command: list[str], timeout: int = 900):
    result = subprocess.run(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, timeout=timeout
    )
    if result.returncode != 0:
        tail = result.stderr[-2500:]
        raise RuntimeError(f"FFmpeg error: {tail}")
    return result

def media_info(path: Path) -> dict:
    result = run_cmd([
        "ffprobe", "-v", "error", "-show_entries",
        "format=duration,size:stream=codec_type,width,height",
        "-of", "json", str(path)
    ], timeout=60)
    data = json.loads(result.stdout or "{}")
    duration = float(data.get("format", {}).get("duration", 0) or 0)
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = any(s.get("codec_type") == "audio" for s in streams)
    return {
        "duration": max(0.0, duration),
        "width": int(video.get("width", 0) or 0),
        "height": int(video.get("height", 0) or 0),
        "has_audio": audio,
    }

def ask_groq_for_plan(prompt: str, style: str, fmt: str, quality: str, info: dict) -> dict:
    system = """
You are an expert video editor assistant. Return ONLY valid JSON with keys:
start, end, speed, brightness, contrast, saturation, subtitle, crop.
Use conservative, safe values. start/end are seconds within the source duration.
speed must be 0.75 to 1.25. brightness -0.12 to 0.12.
contrast 0.85 to 1.25. saturation 0.75 to 1.35.
subtitle is boolean. crop is one of vertical, landscape, square, original.
Do not claim you visually inspected the video; you only know its metadata and user's request.
"""
    user = {
        "request": prompt[:1500],
        "style": style,
        "style_description": STYLES.get(style, STYLES["cinematic"]),
        "target_format": fmt,
        "quality": quality,
        "video_metadata": info,
        "instruction": "Create a sensible edit plan using metadata and request only. Keep the whole video unless the user asks to trim it."
    }
    try:
        response = groq_client.chat.completions.create(
            model=GROQ_MODEL,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": json.dumps(user, ensure_ascii=False)},
            ],
            temperature=0.25,
            response_format={"type": "json_object"},
        )
        plan = json.loads(response.choices[0].message.content or "{}")
    except Exception as exc:
        log.warning("Groq plan failed; using safe defaults: %s", exc)
        plan = {}

    duration = info["duration"]
    start = max(0.0, min(float(plan.get("start", 0) or 0), max(0, duration - 1)))
    end = float(plan.get("end", duration) or duration)
    end = max(start + 0.5, min(end, duration)) if duration else 0
    return {
        "start": start,
        "end": end,
        "speed": clamp(plan.get("speed", 1.0), 0.75, 1.25),
        "brightness": clamp(plan.get("brightness", 0.0), -0.12, 0.12),
        "contrast": clamp(plan.get("contrast", 1.05), 0.85, 1.25),
        "saturation": clamp(plan.get("saturation", 1.08), 0.75, 1.35),
        "subtitle": bool(plan.get("subtitle", True)),
        "crop": plan.get("crop", fmt if fmt in ("vertical", "landscape", "square") else "original"),
    }

def clamp(value, low, high):
    try:
        return max(low, min(float(value), high))
    except (TypeError, ValueError):
        return low

def make_srt(segments: list[dict], destination: Path):
    def stamp(seconds: float):
        ms = int(max(0, seconds) * 1000)
        h, ms = divmod(ms, 3600000)
        m, ms = divmod(ms, 60000)
        s, ms = divmod(ms, 1000)
        return f"{h:02}:{m:02}:{s:02},{ms:03}"
    lines = []
    for index, segment in enumerate(segments, 1):
        text = re.sub(r"\s+", " ", str(segment.get("text", "")).strip())
        if not text:
            continue
        start = float(segment.get("start", 0) or 0)
        end = float(segment.get("end", start + 2) or start + 2)
        lines.extend([str(index), f"{stamp(start)} --> {stamp(end)}", text, ""])
    destination.write_text("\n".join(lines), encoding="utf-8")

def transcribe_audio(path: Path) -> list[dict]:
    # Groq Whisper transcription. If it fails, video is still edited without subtitles.
    try:
        with path.open("rb") as f:
            result = groq_client.audio.transcriptions.create(
                file=(path.name, f.read()),
                model=WHISPER_MODEL,
                response_format="verbose_json",
                temperature=0.0,
            )
        segments = getattr(result, "segments", None)
        if segments is None and isinstance(result, dict):
            segments = result.get("segments", [])
        output = []
        for item in segments or []:
            if hasattr(item, "model_dump"):
                item = item.model_dump()
            elif not isinstance(item, dict):
                item = vars(item)
            output.append({
                "start": item.get("start", 0),
                "end": item.get("end", 0),
                "text": item.get("text", ""),
            })
        return output
    except Exception as exc:
        log.warning("Whisper transcription unavailable: %s", exc)
        return []

def build_video(source: Path, output: Path, workdir: Path, prefs: dict, plan: dict, info: dict):
    quality = prefs.get("quality", "1080p")
    dimensions = {
        "1080p": {"9:16": "1080:1920", "16:9": "1920:1080", "1:1": "1080:1080"},
        "720p": {"9:16": "720:1280", "16:9": "1280:720", "1:1": "720:720"},
        "480p": {"9:16": "480:854", "16:9": "854:480", "1:1": "480:480"},
    }
    fmt = prefs.get("format", "9:16")
    size = dimensions.get(quality, dimensions["1080p"]).get(fmt, "1080:1920")
    w, h = size.split(":")
    crop_mode = plan.get("crop", "vertical")
    if crop_mode == "original":
        vf = f"scale='min({w},iw)':-2"
    else:
        vf = (
            f"scale={w}:{h}:force_original_aspect_ratio=increase,"
            f"crop={w}:{h}"
        )
    vf += (
        f",eq=brightness={plan['brightness']}:contrast={plan['contrast']}:"
        f"saturation={plan['saturation']}"
    )

    srt_path = workdir / "captions.srt"
    subtitle_enabled = bool(prefs.get("subs")) and bool(plan.get("subtitle"))
    if subtitle_enabled:
        segments = transcribe_audio(source)
        if segments:
            make_srt(segments, srt_path)
            # The work directory is generated by tempfile and has no quote characters.
            escaped = str(srt_path).replace("\\", "\\\\").replace(":", "\\:")
            vf += f",subtitles='{escaped}':force_style='FontName=Arial,FontSize=18,Outline=2,Shadow=1,Alignment=2,MarginV=45'"

    speed = clamp(plan.get("speed", 1.0), 0.75, 1.25)
    atempo = f"atempo={speed:.3f},loudnorm=I=-16:TP=-1.5:LRA=11"
    duration = max(0.5, plan["end"] - plan["start"])
    command = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{plan['start']:.3f}", "-i", str(source),
        "-t", f"{duration:.3f}",
        "-vf", vf,
    ]
    if info.get("has_audio"):
        command += ["-filter:a", atempo, "-c:a", "aac", "-b:a", "160k"]
    else:
        command += ["-an"]
    command += [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(output)
    ]
    run_cmd(command, timeout=1200)

def format_bytes(path: Path) -> int:
    return path.stat().st_size if path.exists() else 0

async def process_video(chat_id: int, file_id: str, prompt: str, prefs: dict):
    workdir = Path(tempfile.mkdtemp(prefix="aivideo_"))
    source = workdir / "input_video"
    output = workdir / "edited_video.mp4"
    try:
        await send_text(chat_id, "📥 Videoni yuklab olyapman...")
        await download_telegram_file(file_id, source)
        await send_text(chat_id, "🔍 Video ma'lumotlarini tekshiryapman...")
        info = await asyncio.to_thread(media_info, source)
        if info["duration"] <= 0:
            raise ValueError("Video davomiyligini aniqlab bo‘lmadi.")
        if info["duration"] > 900:
            raise ValueError("Video 15 daqiqadan uzun. Iltimos, qisqaroq video yuboring.")

        await send_text(chat_id, "🧠 Groq AI montaj rejasini tuzyapti...")
        plan = await asyncio.to_thread(
            ask_groq_for_plan, prompt, prefs["style"], prefs["format"], prefs["quality"], info
        )
        await send_text(chat_id, "🎬 FFmpeg montajni boshladi. Subtitr kerak bo‘lsa, nutqni ham aniqlayman...")
        await asyncio.to_thread(build_video, source, output, workdir, prefs, plan, info)

        size_mb = format_bytes(output) / (1024 * 1024)
        if size_mb > MAX_OUTPUT_MB:
            await send_text(chat_id, "📦 Video Telegram limitiga sig‘ishi uchun siqilyapti...")
            await asyncio.to_thread(run_cmd, [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(output), "-c:v", "libx264", "-preset", "ultrafast",
                "-crf", "29", "-c:a", "aac", "-b:a", "96k",
                "-movflags", "+faststart", str(workdir / "compressed.mp4")
            ], 1200)
            compressed = workdir / "compressed.mp4"
            if compressed.exists():
                output = compressed

        if format_bytes(output) > MAX_OUTPUT_MB * 1024 * 1024:
            raise ValueError(
                f"Tayyor video {MAX_OUTPUT_MB} MB limitidan katta. "
                "Sifatni /quality 720p yoki /quality 480p qilib qayta urinib ko‘ring."
            )

        await send_text(chat_id, "✅ Montaj tayyor! Videoni yuboryapman...")
        await send_video(
            chat_id, output,
            f"🎬 AI VIDEO EDITOR PRO\nUslub: {prefs['style']}\nFormat: {prefs['format']}\nSifat: {prefs['quality']}"
        )
    except asyncio.CancelledError:
        await send_text(chat_id, "🛑 Montaj bekor qilindi.")
        raise
    except Exception as exc:
        log.exception("Video processing failed")
        await send_text(chat_id, f"❌ Xatolik: {str(exc)[:900]}")
    finally:
        for item in workdir.glob("*"):
            try:
                item.unlink(missing_ok=True)
            except Exception:
                pass
        try:
            workdir.rmdir()
        except Exception:
            pass
        ACTIVE_JOBS.pop(chat_id, None)

def parse_command(text: str):
    parts = text.strip().split(maxsplit=1)
    return parts[0].lower(), parts[1].strip() if len(parts) > 1 else ""

async def handle_message(message: dict):
    chat_id = message["chat"]["id"]
    message_id = message.get("message_id")
    text = message.get("text", "") or message.get("caption", "")
    prefs = settings_for(chat_id)

    if text.startswith("/start"):
        await send_text(
            chat_id,
            "🎬 AI VIDEO EDITOR PRO ga xush kelibsiz!\n\n"
            "Videoni yuboring — men uni AI reja + FFmpeg orqali montaj qilaman.\n\n"
            "Buyruqlar:\n"
            "/styles — 30 ta uslub\n"
            "/style cinematic — uslub tanlash\n"
            "/format 9:16 — 16:9 yoki 1:1 ham mumkin\n"
            "/quality 1080p — 720p yoki 480p ham mumkin\n"
            "/subs on — avtomatik subtitr, /subs off — o‘chirish\n"
            "/prompt matn — maxsus montaj topshirig‘i\n"
            "/settings — joriy sozlamalar\n"
            "/cancel — joriy montajni to‘xtatish\n"
            "/help — yordam\n\n"
            "Maslahat: videoni yuborayotganda caption ichiga qanday montaj kerakligini yozing."
        )
        return

    if text.startswith("/help"):
        await send_text(chat_id, "Videoni yuboring. Caption yoki /prompt orqali montaj talabini yozing. /styles barcha uslublarni ko‘rsatadi.")
        return

    if text.startswith("/styles"):
        rows = []
        for i, name in enumerate(STYLES, 1):
            rows.append(f"{i:02}. {name}")
        await send_text(chat_id, "🎨 30 TA MONTAJ USLUBI\n\n" + "\n".join(rows) + "\n\nTanlash: /style cinematic")
        return

    if text.startswith("/settings"):
        await send_text(chat_id, "⚙️ Joriy sozlamalar:\n" + json.dumps(prefs, ensure_ascii=False, indent=2))
        return

    if text.startswith("/style"):
        _, value = parse_command(text)
        if value not in STYLES:
            await send_text(chat_id, "Bunday uslub yo‘q. /styles orqali ro‘yxatni ko‘ring.")
        else:
            prefs["style"] = value
            await send_text(chat_id, f"✅ Uslub tanlandi: {value}")
        return

    if text.startswith("/format"):
        _, value = parse_command(text)
        if value not in ("9:16", "16:9", "1:1"):
            await send_text(chat_id, "Format: /format 9:16 yoki /format 16:9 yoki /format 1:1")
        else:
            prefs["format"] = value
            await send_text(chat_id, f"✅ Video formati: {value}")
        return

    if text.startswith("/quality"):
        _, value = parse_command(text)
        if value not in ("1080p", "720p", "480p"):
            await send_text(chat_id, "Sifat: /quality 1080p yoki /quality 720p yoki /quality 480p")
        else:
            prefs["quality"] = value
            await send_text(chat_id, f"✅ Sifat: {value}")
        return

    if text.startswith("/subs"):
        _, value = parse_command(text)
        if value.lower() not in ("on", "off"):
            await send_text(chat_id, "Subtitr: /subs on yoki /subs off")
        else:
            prefs["subs"] = value.lower() == "on"
            await send_text(chat_id, f"✅ Avtomatik subtitr: {'yoqildi' if prefs['subs'] else 'o‘chirildi'}")
        return

    if text.startswith("/prompt"):
        _, value = parse_command(text)
        if not value:
            await send_text(chat_id, "Masalan: /prompt Videoni 30 soniyalik dinamik TikTok montaj qil, boshiga kuchli hook qo‘y.")
        else:
            prefs["prompt"] = value[:1500]
            await send_text(chat_id, "✅ Maxsus montaj topshirig‘i saqlandi. Endi video yuboring.")
        return

    if text.startswith("/cancel"):
        task = ACTIVE_JOBS.get(chat_id)
        if task and not task.done():
            task.cancel()
            await send_text(chat_id, "🛑 Montajni bekor qilish so‘rovi yuborildi.")
        else:
            await send_text(chat_id, "Hozir faol montaj yo‘q.")
        return

    video = message.get("video")
    document = message.get("document")
    file_id = None
    if video:
        file_id = video.get("file_id")
        file_size = video.get("file_size", 0)
    elif document and str(document.get("mime_type", "")).startswith("video/"):
        file_id = document.get("file_id")
        file_size = document.get("file_size", 0)
    else:
        if text and not text.startswith("/"):
            prefs["prompt"] = text[:1500]
            await send_text(chat_id, "✅ Talab saqlandi. Endi videoni yuboring.")
        return

    if file_size and file_size > MAX_DOWNLOAD_MB * 1024 * 1024:
        await send_text(chat_id, f"❌ Fayl juda katta. Hozircha {MAX_DOWNLOAD_MB} MB gacha bo‘lgan videolarni yuboring.")
        return
    if chat_id in ACTIVE_JOBS and not ACTIVE_JOBS[chat_id].done():
        await send_text(chat_id, "⏳ Sizda montaj jarayoni bor. Tugashini kuting yoki /cancel yuboring.")
        return

    prompt = (message.get("caption") or prefs.get("prompt") or "Videoni chiroyli, professional va dinamik qilib montaj qil. Muhim joylarni saqla.")[:1500]
    task = asyncio.create_task(process_video(chat_id, file_id, prompt, prefs.copy()))
    ACTIVE_JOBS[chat_id] = task

async def handle_update(update: dict):
    message = update.get("message") or update.get("edited_message")
    if message:
        await handle_message(message)

@app.get("/")
async def health():
    return {"ok": True, "service": "AI VIDEO EDITOR PRO"}

@app.post("/webhook/{secret}")
async def telegram_webhook(secret: str, request: Request):
    if WEBHOOK_SECRET and secret != WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Forbidden")
    update = await request.json()
    # Respond quickly; video work continues in the background.
    asyncio.create_task(handle_update(update))
    return {"ok": True}

@app.on_event("startup")
async def startup():
    # Check FFmpeg exists before accepting work.
    try:
        subprocess.run(["ffmpeg", "-version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        subprocess.run(["ffprobe", "-version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    except Exception as exc:
        log.error("FFmpeg/FFprobe missing. Install ffmpeg in Render build command.")
        raise RuntimeError("FFmpeg and FFprobe must be installed") from exc

    if WEBHOOK_URL:
        if not WEBHOOK_SECRET:
            raise RuntimeError("Set WEBHOOK_SECRET to a long random value before deploying with WEBHOOK_URL")
        webhook = f"{WEBHOOK_URL}/webhook/{WEBHOOK_SECRET}"
        await tg("setWebhook", {"url": webhook, "drop_pending_updates": "true"})
        log.info("Telegram webhook configured: %s", webhook)
    else:
        log.warning("WEBHOOK_URL is empty. Set it to your Render service URL.")

@app.on_event("shutdown")
async def shutdown():
    for task in list(ACTIVE_JOBS.values()):
        task.cancel()
