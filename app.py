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
if WEBHOOK_SECRET and (len(WEBHOOK_SECRET) < 16 or len(WEBHOOK_SECRET) > 256 or not re.fullmatch(r"[A-Za-z0-9_-]+", WEBHOOK_SECRET)):
    raise RuntimeError("WEBHOOK_SECRET must be 16-256 chars using only A-Z, a-z, 0-9, _ or -")
MAX_DOWNLOAD_MB = min(19, max(1, int(os.getenv("MAX_DOWNLOAD_MB", "19"))))
MAX_OUTPUT_MB = min(19, max(1, int(os.getenv("MAX_OUTPUT_MB", "19"))))
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")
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
VIDEO_HISTORY: dict[int, list[dict[str, str]]] = {}
USER_MUSIC: dict[int, bytes] = {}
PREMIUM_PRICE_STARS = max(1, int(os.getenv("PREMIUM_PRICE_STARS", "100")))
ELEVENLABS_API_KEY = os.getenv("ELEVENLABS_API_KEY", "").strip()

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
    "language": "uz",
    "audio_enhance": True,
    "short_mode": False,
    "subtitle_style": "karaoke",
    "premium": False,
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

async def send_text(
    chat_id: int,
    text: str,
    reply_to: int | None = None,
    reply_markup: dict | None = None,
):
    payload = {"chat_id": chat_id, "text": text}
    if reply_to:
        payload["reply_to_message_id"] = reply_to
    if reply_markup:
        payload["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
    return await tg("sendMessage", payload)


def button(text: str, data: str) -> dict:
    return {"text": text, "callback_data": data}


def main_keyboard() -> dict:
    return {"inline_keyboard": [
        [button("🎨 AI montaj", "menu:styles"), button("✂️ 60s Shorts", "menu:shorts")],
        [button("💬 Professional subtitr", "menu:subs"), button("🌍 Tarjima", "menu:translate")],
        [button("🎵 Ovoz va musiqa", "menu:audio"), button("🖼 Muqova", "action:cover")],
        [button("📱 Reels / Shorts", "menu:format"), button("✨ Sifat", "menu:quality")],
        [button("🎙 AI ovoz", "menu:voice"), button("📝 Topshiriq", "menu:prompt")],
        [button("📁 Tarix", "menu:history"), button("⚙️ Sozlamalar", "menu:settings")],
        [button("👑 Premium", "menu:premium"), button("❓ Yordam", "menu:help")],
    ]}


def styles_keyboard() -> dict:
    names = list(STYLES.keys())
    rows = []
    for i in range(0, len(names), 2):
        rows.append([
            button(("✓ " if names[i] == "cinematic" else "") + names[i].title(), f"style:{names[i]}")
        ] if i + 1 >= len(names) else [
            button(names[i].title(), f"style:{names[i]}"),
            button(names[i + 1].title(), f"style:{names[i + 1]}"),
        ])
    rows.append([button("⬅️ Bosh menyu", "menu:home")])
    return {"inline_keyboard": rows}


def options_keyboard(kind: str, options: list[tuple[str, str]], current: str) -> dict:
    rows = []
    for label, value in options:
        mark = " ✓" if value == current else ""
        rows.append([button(label + mark, f"set:{kind}:{value}")])
    rows.append([button("⬅️ Bosh menyu", "menu:home")])
    return {"inline_keyboard": rows}


async def edit_or_send_menu(chat_id: int, text: str, markup: dict):
    return await send_text(chat_id, text, reply_markup=markup)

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


async def send_photo(chat_id: int, path: Path, caption: str = ""):
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=20.0)) as client:
        with path.open("rb") as f:
            response = await client.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto",
                data={"chat_id": str(chat_id), "caption": caption[:1000]},
                files={"photo": (path.name, f, "image/jpeg")},
            )
        response.raise_for_status()
        result = response.json()
        if not result.get("ok"):
            raise RuntimeError(result.get("description", "Could not send thumbnail"))
        return result.get("result")


async def send_audio(chat_id: int, path: Path, caption: str = ""):
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=20.0)) as client:
        with path.open("rb") as f:
            response = await client.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendAudio",
                data={"chat_id": str(chat_id), "caption": caption[:1000]},
                files={"audio": (path.name, f, "audio/mpeg")},
            )
        response.raise_for_status()
        result = response.json()
        if not result.get("ok"):
            raise RuntimeError(result.get("description", "Could not send audio"))
        return result.get("result")


def mix_background_music(video: Path, music: Path, output: Path):
    run_cmd([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(video), "-stream_loop", "-1", "-i", str(music),
        "-filter_complex", "[0:a]volume=1.0[voice];[1:a]volume=0.18[music];[voice][music]amix=inputs=2:duration=first:dropout_transition=2[mix]",
        "-map", "0:v:0", "-map", "[mix]", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-shortest", str(output)
    ], timeout=900)


async def send_premium_invoice(chat_id: int):
    await tg("sendInvoice", {
        "chat_id": chat_id,
        "title": "AI Video Studio Premium",
        "description": "AI Video Studio Premium uchun bir martalik to‘lov.",
        "payload": "aivideo-premium-lifetime",
        "currency": "XTR",
        "prices": json.dumps([{"label": "Premium", "amount": PREMIUM_PRICE_STARS}]),
    })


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
        "instruction": "Create a sensible edit plan using metadata and request only. Keep the whole video unless the user asks to trim it. Choose crop to match target_format: 9:16=vertical, 16:9=landscape, 1:1=square."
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
        "crop": (
            plan.get("crop")
            if plan.get("crop") in ("vertical", "landscape", "square", "original")
            else {"9:16": "vertical", "16:9": "landscape", "1:1": "square"}.get(fmt, "vertical")
        ),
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

def extract_audio_for_transcription(source: Path, destination: Path):
    """Extract a compact, widely supported FLAC audio track for Groq Whisper."""
    run_cmd([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(source), "-vn", "-ac", "1", "-ar", "16000",
        "-c:a", "flac", str(destination)
    ], timeout=600)



def transcribe_audio(path: Path, offset: float = 0.0) -> list[dict]:
    """Send a FLAC chunk to Groq Whisper and return timestamps in source-video time."""
    try:
        with path.open("rb") as f:
            result = groq_client.audio.transcriptions.create(
                file=(path.name if path.suffix else "audio.flac", f.read(), "audio/flac"),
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
                "start": float(item.get("start", 0) or 0) + offset,
                "end": float(item.get("end", 0) or 0) + offset,
                "text": item.get("text", ""),
            })
        return output
    except Exception as exc:
        log.warning("Whisper transcription unavailable: %s", exc)
        return []


def transcribe_video_audio(source: Path, workdir: Path, duration: float) -> list[dict]:
    """Transcribe in 8-minute chunks to stay below hosted speech API upload limits."""
    all_segments: list[dict] = []
    chunk_seconds = 8 * 60
    for index, offset in enumerate(range(0, int(duration) + 1, chunk_seconds)):
        chunk = workdir / f"speech_{index:02d}.flac"
        try:
            run_cmd([
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-ss", str(offset), "-i", str(source), "-t", str(chunk_seconds),
                "-vn", "-ac", "1", "-ar", "16000", "-c:a", "flac", str(chunk)
            ], timeout=600)
            if not chunk.exists() or chunk.stat().st_size == 0:
                continue
            # Groq's hosted transcription upload limit is 25 MB; split further if needed.
            if chunk.stat().st_size > 24 * 1024 * 1024:
                log.warning("Audio chunk exceeds 24 MB; skipping chunk %s", index)
                continue
            all_segments.extend(transcribe_audio(chunk, float(offset)))
        except Exception as exc:
            log.warning("Audio chunk %s failed: %s", index, exc)
        finally:
            chunk.unlink(missing_ok=True)
    return all_segments

def translate_segments(segments: list[dict], language: str) -> list[dict]:
    if not segments or language == "original":
        return segments
    language_names = {"uz": "Uzbek", "ru": "Russian", "en": "English"}
    target = language_names.get(language, "Uzbek")
    # Translate in small batches to avoid oversized prompts.
    translated = []
    for offset in range(0, len(segments), 35):
        batch = segments[offset:offset + 35]
        payload = [{"i": i, "text": x.get("text", "")} for i, x in enumerate(batch)]
        try:
            result = groq_client.chat.completions.create(
                model=GROQ_MODEL,
                messages=[
                    {"role": "system", "content": f"Translate each item into {target}. Return only JSON: {{\"items\":[{{\"i\":0,\"text\":\"...\"}}]}}. Preserve meaning and keep subtitles concise."},
                    {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
                ], temperature=0.1, response_format={"type": "json_object"},
            )
            items = json.loads(result.choices[0].message.content or "{}").get("items", [])
            mapping = {int(x["i"]): x["text"] for x in items if "i" in x and "text" in x}
            for i, seg in enumerate(batch):
                translated.append({**seg, "text": mapping.get(i, seg.get("text", ""))})
        except Exception as exc:
            log.warning("Subtitle translation failed: %s", exc)
            translated.extend(batch)
    return translated


def generate_social_copy(prompt: str, style: str) -> str:
    try:
        result = groq_client.chat.completions.create(
            model=GROQ_MODEL,
            messages=[
                {"role": "system", "content": "Write a short engaging Uzbek social-media video title and 5 relevant hashtags. Return plain text, no claims about unseen footage."},
                {"role": "user", "content": f"User brief: {prompt[:700]}\nEdit style: {style}"},
            ], temperature=0.6,
        )
        return (result.choices[0].message.content or "").strip()[:900]
    except Exception as exc:
        log.warning("Social copy generation failed: %s", exc)
        return ""


def create_thumbnail(source: Path, destination: Path, title: str = "AI VIDEO STUDIO"):
    # A clean frame-based cover with a readable title; no external image API required.
    safe_title = re.sub(r"[^A-Za-z0-9À-ž _-]", "", title)[:48].replace("'", "") or "AI VIDEO STUDIO"
    draw = f"drawtext=text='{safe_title}':fontcolor=white:fontsize=44:borderw=3:bordercolor=black:x=(w-text_w)/2:y=h-text_h-70:box=1:boxcolor=black@0.45:boxborderw=18"
    run_cmd(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", "1", "-i", str(source), "-frames:v", "1", "-vf", draw, "-q:v", "3", str(destination)], timeout=90)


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
    # The selected output format is authoritative; do not let a malformed AI
    # response silently turn a requested 9:16 export into an original-size file.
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
    if subtitle_enabled and info.get("has_audio"):
        try:
            segments = transcribe_video_audio(source, workdir, info.get("duration", 0))
        except Exception as exc:
            log.warning("Audio transcription failed; continuing without subtitles: %s", exc)
            segments = []
        if segments:
            segments = translate_segments(segments, prefs.get("language", "uz"))
            # Shift captions to the selected clip and keep them aligned after speed changes.
            clip_start = float(plan.get("start", 0))
            speed_for_subs = clamp(plan.get("speed", 1.0), 0.75, 1.25)
            adjusted = []
            for seg in segments:
                a = (float(seg["start"]) - clip_start) / speed_for_subs
                b = (float(seg["end"]) - clip_start) / speed_for_subs
                if b > 0 and a < (float(plan["end"]) - clip_start) / speed_for_subs:
                    adjusted.append({"start": max(0, a), "end": max(0.1, b), "text": seg["text"]})
            make_srt(adjusted, srt_path)
            # The work directory is generated by tempfile and has no quote characters.
            escaped = str(srt_path).replace("\\", "\\\\").replace(":", "\\:")
            subtitle_size = 22 if prefs.get('subtitle_style') == 'bold' else 18
            primary = '&H0000FFFF' if prefs.get('subtitle_style') == 'karaoke' else '&H00FFFFFF'
            vf += f",subtitles='{escaped}':force_style='FontName=Arial,FontSize={subtitle_size},PrimaryColour={primary},Outline=2,Shadow=1,Alignment=2,MarginV=45'"

    speed = clamp(plan.get("speed", 1.0), 0.75, 1.25)
    audio_filters = [f"atempo={speed:.3f}"]
    if prefs.get("audio_enhance", True):
        audio_filters += ["highpass=f=80", "lowpass=f=15000", "loudnorm=I=-16:TP=-1.5:LRA=11"]
    else:
        audio_filters += ["loudnorm=I=-16:TP=-1.5:LRA=11"]
    atempo = ",".join(audio_filters)
    source_duration = max(0.5, plan["end"] - plan["start"])
    output_duration = source_duration / speed
    vf += f",setpts=PTS/{speed:.6f}"
    command = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{plan['start']:.3f}", "-i", str(source),
        "-t", f"{output_duration:.3f}",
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
        max_duration = 900 if prefs.get("premium") else 900
        if info["duration"] > max_duration:
            raise ValueError("Video 15 daqiqadan uzun. Iltimos, qisqaroq video yuboring.")

        await send_text(chat_id, "🧠 Groq AI montaj rejasini tuzyapti...")
        plan = await asyncio.to_thread(
            ask_groq_for_plan, prompt, prefs["style"], prefs["format"], prefs["quality"], info
        )
        if prefs.get("short_mode") and info["duration"] > 60:
            plan["start"] = 0.0
            plan["end"] = min(60.0, info["duration"])
        await send_text(chat_id, "🎬 FFmpeg montajni boshladi. Subtitr kerak bo‘lsa, nutqni ham aniqlayman...")
        await asyncio.to_thread(build_video, source, output, workdir, prefs, plan, info)
        if chat_id in USER_MUSIC:
            music_path = workdir / "background_music"
            music_path.write_bytes(USER_MUSIC[chat_id])
            mixed = workdir / "music_mixed.mp4"
            if info.get("has_audio"):
                await asyncio.to_thread(mix_background_music, output, music_path, mixed)
            else:
                await asyncio.to_thread(run_cmd, [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(output),
                    "-stream_loop", "-1", "-i", str(music_path), "-map", "0:v:0", "-map", "1:a:0",
                    "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-shortest", str(mixed)
                ], 900)
            output = mixed

        size_mb = format_bytes(output) / (1024 * 1024)
        if size_mb > MAX_OUTPUT_MB:
            await send_text(chat_id, "📦 Video 19 MB dan kichik bo‘lishi uchun qayta siqilyapti...")
            compressed = workdir / "compressed.mp4"
            try:
                output_duration = max(1.0, (await asyncio.to_thread(media_info, output))["duration"])
            except Exception:
                output_duration = max(1.0, info["duration"])
            target_bytes = int(MAX_OUTPUT_MB * 0.88 * 1024 * 1024)
            audio_bitrate = 64_000 if info.get("has_audio") else 0
            video_bitrate = max(120_000, int(target_bytes * 8 / output_duration - audio_bitrate))
            command = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(output), "-c:v", "libx264", "-preset", "veryfast",
                "-b:v", str(video_bitrate), "-maxrate", str(video_bitrate),
                "-bufsize", str(video_bitrate * 2),
            ]
            if info.get("has_audio"):
                command += ["-c:a", "aac", "-b:a", "64k"]
            else:
                command += ["-an"]
            command += ["-movflags", "+faststart", str(compressed)]
            await asyncio.to_thread(run_cmd, command, 1200)
            if compressed.exists():
                output = compressed

        if format_bytes(output) > MAX_OUTPUT_MB * 1024 * 1024:
            raise ValueError(
                f"Tayyor video {MAX_OUTPUT_MB} MB limitidan katta. "
                "Qisqaroq video yuboring yoki /quality 480p qilib qayta urinib ko‘ring."
            )

        await send_text(chat_id, "✅ Montaj tayyor! Videoni yuboryapman...")
        sent_video = await send_video(
            chat_id, output,
            f"🎬 AI VIDEO STUDIO\nUslub: {prefs['style']}\nFormat: {prefs['format']}\nSifat: {prefs['quality']}"
        )
        sent_file_id = ((sent_video.get("video") or {}).get("file_id")) if isinstance(sent_video, dict) else None
        VIDEO_HISTORY.setdefault(chat_id, []).insert(0, {"file_id": sent_file_id or "", "style": prefs["style"], "format": prefs["format"], "quality": prefs["quality"], "time": time.strftime("%Y-%m-%d %H:%M")})
        VIDEO_HISTORY[chat_id] = VIDEO_HISTORY[chat_id][:10]
        social_copy = await asyncio.to_thread(generate_social_copy, prompt, prefs["style"])
        if social_copy:
            await send_text(chat_id, "📊 Sarlavha va hashtag taklifi:\n\n" + social_copy)
        try:
            cover = workdir / "cover.jpg"
            await asyncio.to_thread(create_thumbnail, output, cover, prompt[:48])
            await send_photo(chat_id, cover, "🖼 Video uchun avtomatik muqova")
        except Exception as cover_exc:
            log.warning("Thumbnail generation failed: %s", cover_exc)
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

    payment = message.get("successful_payment")
    if payment:
        prefs["premium"] = True
        await send_text(chat_id, "🎉 Premium to‘lov qabul qilindi! Premium holati faollashtirildi.", reply_markup=main_keyboard())
        return

    if text.startswith("/start"):
        await send_text(
            chat_id,
            "🎬 AI VIDEO STUDIO\n\n"
            "Professional video montaj uchun bo‘limni tanlang. Videoni yuborsangiz, tanlangan sozlamalar asosida ishlov beraman.",
            reply_markup=main_keyboard(),
        )
        return

    if text.startswith("/help"):
        await send_text(
            chat_id,
            "📖 QISQA YO‘RIQNOMA\n\n"
            "1. Tugmalar orqali uslub, format va sifatni tanlang.\n"
            "2. Videoni Telegram chatga yuboring.\n"
            "3. Xohlasangiz video captioniga kerakli montajni yozing.\n"
            "4. Bot tayyor videoni qaytaradi.\n\n"
            "Video hajmi hozircha 19 MB gacha, davomiyligi 15 daqiqagacha.",
            reply_markup=main_keyboard(),
        )
        return

    if text.startswith("/styles"):
        await send_text(chat_id, "🎨 Montaj uslubini tanlang:", reply_markup=styles_keyboard())
        return

    if text.startswith("/settings"):
        await send_text(
            chat_id,
            "⚙️ JORIY SOZLAMALAR\n\n"
            f"🎨 Uslub: {prefs['style']}\n"
            f"📐 Format: {prefs['format']}\n"
            f"✨ Sifat: {prefs['quality']}\n"
            f"💬 Subtitr: {'yoqilgan' if prefs['subs'] else 'o‘chirilgan'}\n"
            f"📝 Topshiriq: {prefs.get('prompt') or 'standart montaj'}",
            reply_markup=main_keyboard(),
        )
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

    if text.startswith("/voice"):
        _, voice_text = parse_command(text)
        if not ELEVENLABS_API_KEY:
            await send_text(chat_id, "🎙 AI ovoz uchun Render Environment ga ELEVENLABS_API_KEY qo‘shing.")
        elif not voice_text:
            await send_text(chat_id, "Matn yuboring: /voice Assalomu alaykum, kanalimizga xush kelibsiz!")
        else:
            try:
                voice_id = os.getenv("ELEVENLABS_VOICE_ID", "EXAVITQu4vr4xnSDxMaL")
                async with httpx.AsyncClient(timeout=120.0) as client:
                    response = await client.post(
                        f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}",
                        headers={"xi-api-key": ELEVENLABS_API_KEY, "Accept": "audio/mpeg", "Content-Type": "application/json"},
                        json={"text": voice_text[:2500], "model_id": "eleven_multilingual_v2"},
                    )
                    response.raise_for_status()
                    audio_path = Path(tempfile.mkstemp(suffix=".mp3")[1])
                    audio_path.write_bytes(response.content)
                    try:
                        await send_audio(chat_id, audio_path, "🎙 AI ovoz")
                    finally:
                        audio_path.unlink(missing_ok=True)
            except Exception as exc:
                await send_text(chat_id, f"❌ AI ovoz xizmati xatosi: {str(exc)[:400]}")
        return

    if text.startswith("/cancel"):
        task = ACTIVE_JOBS.get(chat_id)
        if task and not task.done():
            task.cancel()
            await send_text(chat_id, "🛑 Montajni bekor qilish so‘rovi yuborildi.")
        else:
            await send_text(chat_id, "Hozir faol montaj yo‘q.")
        return

    audio_obj = message.get("audio") or message.get("voice")
    if not audio_obj and message.get("document") and str(message["document"].get("mime_type", "")).startswith("audio/"):
        audio_obj = message["document"]
    if audio_obj:
        try:
            info = await tg("getFile", {"file_id": audio_obj["file_id"]})
            file_url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{info['file_path']}"
            async with httpx.AsyncClient(timeout=120.0) as client:
                response = await client.get(file_url)
                response.raise_for_status()
                if len(response.content) > 10 * 1024 * 1024:
                    raise ValueError("Musiqa 10 MB dan kichik bo‘lishi kerak.")
                USER_MUSIC[chat_id] = response.content
            await send_text(chat_id, "🎵 Fon musiqasi saqlandi. Endi video yuboring — musiqa past ovozda qo‘shiladi.", reply_markup=main_keyboard())
        except Exception as exc:
            await send_text(chat_id, f"❌ Audio yuklashda xatolik: {str(exc)[:300]}")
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

async def handle_callback(callback: dict):
    data = callback.get("data", "")
    message = callback.get("message") or {}
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    callback_id = callback.get("id")
    if not chat_id:
        return

    try:
        await tg("answerCallbackQuery", {"callback_query_id": callback_id})
    except Exception:
        log.warning("Could not acknowledge callback query")

    prefs = settings_for(chat_id)

    if data == "menu:home":
        await send_text(chat_id, "🎬 Bosh menyu — kerakli bo‘limni tanlang:", reply_markup=main_keyboard())
    elif data == "menu:styles":
        await send_text(chat_id, "🎨 Qaysi montaj uslubini tanlaysiz?", reply_markup=styles_keyboard())
    elif data == "menu:format":
        await send_text(
            chat_id, "📐 Video formatini tanlang:",
            reply_markup=options_keyboard("format", [("📱 TikTok / Reels (9:16)", "9:16"), ("🖥 YouTube (16:9)", "16:9"), ("⬜ Kvadrat (1:1)", "1:1")], prefs["format"])
        )
    elif data == "menu:quality":
        await send_text(
            chat_id, "✨ Video sifatini tanlang:",
            reply_markup=options_keyboard("quality", [("Full HD — 1080p", "1080p"), ("HD — 720p", "720p"), ("Tejamkor — 480p", "480p")], prefs["quality"])
        )
    elif data == "menu:subs":
        await send_text(
            chat_id, "💬 Avtomatik subtitrni tanlang:",
            reply_markup=options_keyboard("subs", [("✅ Yoqish", "on"), ("❌ O‘chirish", "off")], "on" if prefs["subs"] else "off")
        )
    elif data == "menu:prompt":
        await send_text(
            chat_id,
            "📝 Montaj topshirig‘ini oddiy xabar qilib yuboring. Masalan:\n"
            "Videoni 30 soniyaga qisqartir, boshiga kuchli hook qo‘y, tez va dinamik montaj qil.\n\n"
            "Keyingi yuborgan videongizga shu topshiriq qo‘llanadi.",
            reply_markup={"inline_keyboard": [[button("⬅️ Bosh menyu", "menu:home")]]},
        )
    elif data == "menu:settings":
        await send_text(
            chat_id,
            "⚙️ JORIY SOZLAMALAR\n\n"
            f"🎨 Uslub: {prefs['style']}\n"
            f"📐 Format: {prefs['format']}\n"
            f"✨ Sifat: {prefs['quality']}\n"
            f"💬 Subtitr: {'yoqilgan' if prefs['subs'] else 'o‘chirilgan'}\n"
            f"📝 Topshiriq: {prefs.get('prompt') or 'standart montaj'}",
            reply_markup=main_keyboard(),
        )
    elif data.startswith("history:"):
        try:
            index = int(data.split(":", 1)[1])
            item = VIDEO_HISTORY.get(chat_id, [])[index]
            if item.get("file_id"):
                await tg("sendVideo", {"chat_id": chat_id, "video": item["file_id"], "caption": "📁 Avvalgi montaj"})
            else:
                await send_text(chat_id, "Bu video qayta yuborish uchun mavjud emas.")
        except Exception:
            await send_text(chat_id, "Tarixdagi video topilmadi.")
    elif data == "menu:shorts":
        prefs["short_mode"] = not prefs.get("short_mode", False)
        await send_text(chat_id, f"✂️ 60 soniyalik Shorts rejimi: {'YOQILDI' if prefs['short_mode'] else 'O‘CHIRILDI'}", reply_markup=main_keyboard())
    elif data == "menu:translate":
        await send_text(chat_id, "🌍 Subtitr tilini tanlang:", reply_markup=options_keyboard("language", [("🇺🇿 O‘zbekcha", "uz"), ("🇷🇺 Русский", "ru"), ("🇬🇧 English", "en"), ("Asl til", "original")], prefs.get("language", "uz")))
    elif data == "menu:audio":
        prefs["audio_enhance"] = not prefs.get("audio_enhance", True)
        await send_text(chat_id, f"🎵 Ovoz yaxshilash: {'YOQILDI' if prefs['audio_enhance'] else 'O‘CHIRILDI'}", reply_markup=main_keyboard())
    elif data == "action:cover":
        await send_text(chat_id, "🖼 Muqova video montaj tugagach avtomatik tayyorlanadi. Video yuboring.", reply_markup=main_keyboard())
    elif data == "menu:history":
        rows = VIDEO_HISTORY.get(chat_id, [])
        if not rows:
            msg = "📁 Hozircha tayyorlangan videolar tarixi yo‘q."
        else:
            msg = "📁 SO‘NGGI MONTAJLAR\n\n" + "\n".join(f"{i+1}. {x['time']} · {x['style']} · {x['format']} · {x['quality']}" for i, x in enumerate(rows))
        history_buttons = [[button(f"⬇️ Videoni qayta yuborish #{i+1}", f"history:{i}")] for i, x in enumerate(rows) if x.get("file_id")]
        history_buttons.append([button("⬅️ Bosh menyu", "menu:home")])
        await send_text(chat_id, msg, reply_markup={"inline_keyboard": history_buttons})
    elif data == "menu:voice":
        if not ELEVENLABS_API_KEY:
            await send_text(chat_id, "🎙 AI ovoz uchun Render Environment ga ELEVENLABS_API_KEY qo‘shing. So‘ng /voice matn buyrug‘i bilan ovoz yarating.", reply_markup=main_keyboard())
        else:
            await send_text(chat_id, "🎙 AI ovoz tayyor. Matn yuborish: /voice Sizning matningiz", reply_markup=main_keyboard())
    elif data == "menu:premium":
        await send_text(chat_id, f"👑 PREMIUM\n\nBir martalik Premium to‘lov: {PREMIUM_PRICE_STARS} ⭐\nTo‘lov Premium holatini faollashtiradi.")
        await send_premium_invoice(chat_id)
    elif data == "menu:help":
        await send_text(
            chat_id,
            "📖 ISHLATISH TARTIBI\n\n"
            "1️⃣ Tugmalardan sozlamalarni tanlang.\n"
            "2️⃣ Videoni shu chatga yuboring.\n"
            "3️⃣ Istasangiz captionga montaj talabini yozing.\n"
            "4️⃣ Tayyor videoni kuting.\n\n"
            "📦 Limit: 19 MB. ⏱ Davomiylik: 15 daqiqagacha.",
            reply_markup=main_keyboard(),
        )
    elif data.startswith("style:"):
        value = data.split(":", 1)[1]
        if value in STYLES:
            prefs["style"] = value
            await send_text(chat_id, f"✅ Montaj uslubi tanlandi: {value.title()}", reply_markup=main_keyboard())
    elif data.startswith("set:"):
        _, kind, value = data.split(":", 2)
        if kind == "format" and value in ("9:16", "16:9", "1:1"):
            prefs["format"] = value
            label = f"Video formati: {value}"
        elif kind == "quality" and value in ("1080p", "720p", "480p"):
            prefs["quality"] = value
            label = f"Video sifati: {value}"
        elif kind == "subs" and value in ("on", "off"):
            prefs["subs"] = value == "on"
            label = f"Avtomatik subtitr: {'yoqildi' if prefs['subs'] else 'o‘chirildi'}"
        elif kind == "language" and value in ("uz", "ru", "en", "original"):
            prefs["language"] = value
            label = f"Subtitr tili: {value}"
        else:
            return
        await send_text(chat_id, f"✅ {label}", reply_markup=main_keyboard())


async def handle_update(update: dict):
    try:
        pre = update.get("pre_checkout_query")
        if pre:
            await tg("answerPreCheckoutQuery", {"pre_checkout_query_id": pre["id"], "ok": "true"})
            return
        callback = update.get("callback_query")
        if callback:
            await handle_callback(callback)
            return
        message = update.get("message") or update.get("edited_message")
        if message:
            await handle_message(message)
    except Exception:
        log.exception("Telegram update handling failed")

@app.get("/")
@app.head("/")
async def health():
    return {"ok": True, "service": "AI VIDEO EDITOR PRO"}

@app.post("/webhook")
async def telegram_webhook(request: Request):
    if WEBHOOK_SECRET and request.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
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
        webhook = f"{WEBHOOK_URL}/webhook"
        await tg("setWebhook", {"url": webhook, "secret_token": WEBHOOK_SECRET, "drop_pending_updates": "true", "allowed_updates": json.dumps(["message", "callback_query", "pre_checkout_query"])})
        log.info("Telegram webhook configured: %s", webhook)
    else:
        log.warning("WEBHOOK_URL is empty. Set it to your Render service URL.")

@app.on_event("shutdown")
async def shutdown():
    for task in list(ACTIVE_JOBS.values()):
        task.cancel()
